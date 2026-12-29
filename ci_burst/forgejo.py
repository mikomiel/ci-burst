"""Qualified observation of one Forgejo repository: read-only, except one registration delete.

The adapter knows two interfaces: a JSON array of ``ActionRunJob`` records from
the repository runner-jobs endpoint, from which demand is derived, and a JSON
array of runner registrations from the repository runners endpoint, from which
the fleet snapshot is derived. Both are read-only: the observer performs no
mutation, sets no job fields, and never treats an unreadable or unexpected
response as an empty queue. ``ForgejoRegistrations`` is the one writer: it deletes
one registration. Live provisioning additionally requires the operator
to declare ``live-verified`` in configuration; the bundled contracts are
validated against synthetic fixtures.
"""

import http.client
import json
import os
import re
import stat
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from .errors import ObservationRefusal

CONTRACT = "forgejo-17.0.1-runners-jobs"

#: The registration list is a second interface with its own qualified shape.
#: The endpoint is owner-scoped in Forgejo 17.0.1, the same requirement the
#: runner-jobs endpoint carries, so the controller's existing token serves both.
RUNNERS_CONTRACT = "forgejo-17.0.1-runners"

#: The three statuses Forgejo 17.0.1 gives a registration (``models/actions/runner.go``):
#: ``offline`` has not been seen for one minute, ``idle`` is connected with no task
#: activity for ten seconds, and ``active`` is connected with recent task activity.
#: A connected runner is ``active`` or ``idle``, so both count as an active
#: registration. Any other value makes the whole snapshot unreadable.
RUNNER_CONNECTED_STATUSES = frozenset({"active", "idle"})
RUNNER_STATUSES = RUNNER_CONNECTED_STATUSES | {"offline"}

#: Statuses the qualified contract understands. A record with any other value
#: makes runnable semantics unproven for the whole observation, so demand is
#: reported unavailable rather than guessed.
#:
#: ``waiting`` is the only runnable status, and it means "awaiting a runner":
#: the server reports a job that way while its dependencies are already done.
#: ``blocked`` is the server's dependency signal, so dependency-blocked work is
#: counted and never launched. ``needs`` is static workflow metadata -- it stays
#: populated after the dependency has succeeded -- so it never decides
#: eligibility. Measured on ``forgejo 17.0.1+gitea-1.22.0``: a ``waiting`` job
#: still lists the dependency that already succeeded, and a dependent job
#: reports ``blocked`` until it does.
RUNNABLE_STATUS = "waiting"
BLOCKED_STATUS = "blocked"
ASSIGNED_OR_TERMINAL_STATUSES = frozenset({"running", "success", "failure", "cancelled", "skipped"})


@dataclass(frozen=True)
class Attempt:
    """One observed job attempt, identified by its contract handle."""

    handle: str
    job_id: int
    attempt: int
    status: str
    labels: tuple
    needs: tuple


@dataclass(frozen=True)
class Observation:
    contract: str
    attempts: tuple
    seen: int
    blocked: int
    assigned: int
    incompatible: int
    duplicates: int
    #: Running attempts whose complete label set the configured worker supports.
    #: This is fleet context, never demand: a running attempt is already
    #: assigned, and nothing here claims that this deployment's workers run it.
    running: int = 0
    notes: tuple = field(default=())

    @property
    def demand(self):
        return len(self.attempts)

    @property
    def status(self):
        return "demand" if self.attempts else "empty"

    def as_dict(self):
        return {
            "contract": self.contract,
            "status": self.status,
            "demand_attempts": [_safe_identifier(attempt.handle) for attempt in self.attempts],
            "jobs_seen": self.seen,
            "blocked": self.blocked,
            "assigned_or_finished": self.assigned,
            "running_attempts": self.running,
            "incompatible_labels": self.incompatible,
            "duplicate_records": self.duplicates,
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class Runners:
    """One bounded snapshot of a repository's runner registrations.

    Counts only: a registration is evidence that *some* worker registered, not
    that this deployment launched it, and no field here links a registration to
    a job attempt. The ephemeral counts are the fleet's own workers because the
    shipped bootstrap registers an ephemeral runner. ``active`` and
    ``ephemeral_active`` count every connected registration, whether Forgejo
    reports it ``active`` or ``idle``; ``offline`` and ``ephemeral_offline``
    count the rest.
    """

    contract: str
    total: int
    active: int
    offline: int
    ephemeral_total: int
    ephemeral_active: int
    ephemeral_offline: int


@dataclass(frozen=True)
class Registration:
    """One runner registration: ``id`` and ``uuid`` identify it, the reusable ``name`` does not."""

    id: int
    uuid: str
    name: str
    status: str
    ephemeral: bool


class UrllibTransport:
    """Bounded HTTPS GET and DELETE with redirects refused.

    Redirects are refused outright: the request carries an Authorization
    header, and following a cross-origin redirect would disclose it. TLS
    verification stays at the standard-library default and is never disabled.

    Every failure of the exchange is an ``ObservationRefusal``. A network error,
    a malformed or over-long status or header line, and a body that ends early
    refuse; none escapes as a raw ``OSError``, ``http.client`` or ``ValueError``
    exception. The refusal carries the exception class name and never its
    message, because the message can quote the status line or a request header.
    A body that ends short of its ``Content-Length``, or that ends before the
    closing blank line of a chunked body, is refused and never taken for a
    complete one. A body that carries neither ``Content-Length`` nor chunking
    ends when the server closes the connection, and nothing distinguishes that
    end from a cut-off, so that body is not checked.
    """

    def __init__(self, timeout_seconds, max_response_bytes):
        self._timeout = timeout_seconds
        self._limit = max_response_bytes

    def get(self, url, headers):
        """Return the body of a 200 response of at most ``max_response_bytes``.

        The refusals, in the order they are judged:

        * the exchange failed: ``FORGEJO_UNAVAILABLE``, or
          ``FORGEJO_UNEXPECTED_STATUS`` when the server answered with an HTTP
          error status;
        * the body is over the bound: ``FORGEJO_RESPONSE_TOO_LARGE``;
        * the status is not 200: ``FORGEJO_UNEXPECTED_STATUS``;
        * the body ended before the response said it would:
          ``FORGEJO_RESPONSE_TRUNCATED`` for fewer bytes than ``Content-Length``
          promised, ``FORGEJO_UNAVAILABLE`` for an incomplete chunked body.
        """
        return self._exchange("GET", url, headers, 200)

    def delete(self, url, headers):
        """Send one DELETE; only a 204 succeeds. The refusals are ``get``'s, so a 404 is the caller's to judge."""
        self._exchange("DELETE", url, headers, 204)

    def _exchange(self, method, url, headers, accepted):
        request = _request(urllib.request.Request, url, headers=headers, method=method)
        try:
            with self._open(request) as response:
                status = response.status
                framing = _Framing(response)
                body = response.read(self._limit + 1)
        except _CUT_OFF as error:
            raise _transport_refusal(error) from None
        if len(body) > self._limit:
            raise ObservationRefusal("FORGEJO_RESPONSE_TOO_LARGE", f"limit {self._limit} bytes")
        if status != accepted:
            raise ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", f"HTTP {status}")
        framing.require_complete(len(body), "FORGEJO_RESPONSE_TRUNCATED")
        return body

    def _open(self, request):
        """Open one request; tests replace this boundary with a fake response."""
        return urllib.request.build_opener(_RefuseRedirects()).open(request, timeout=self._timeout)


def _request(factory, *arguments, **keywords):
    """Build a request; a URL that urllib rejects is a transport refusal, not a raw error."""
    try:
        return factory(*arguments, **keywords)
    except ValueError as error:
        raise _transport_refusal(error) from None


def _transport_refusal(error):
    if isinstance(error, urllib.error.HTTPError):
        return ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", f"HTTP {error.code}")
    return ObservationRefusal("FORGEJO_UNAVAILABLE", type(error).__name__)


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):  # noqa: ARG002
        raise ObservationRefusal("FORGEJO_REDIRECT_REFUSED", f"HTTP {code}")


#: What a failed exchange can raise: OSError (URLError and TimeoutError are
#: OSErrors); the http.client view of a malformed or truncated message
#: (BadStatusLine, LineTooLong, IncompleteRead and the rest of HTTPException);
#: and ValueError, from a read on a closed file or TLS socket or from a request
#: header that http.client rejects.
_CUT_OFF = (OSError, http.client.HTTPException, ValueError)


class _LastLine:
    """The socket file of a chunked response, remembering the last line read.

    ``http.client`` reads each chunk-size line and the trailer through
    ``readline``, so the last line read shows how the body ended: a body that
    was sent whole ends with the blank line that closes the trailer section.
    Every other attribute is the socket file's own.
    """

    def __init__(self, fp):
        self._fp = fp
        self.last = None

    def readline(self, *arguments):
        self.last = self._fp.readline(*arguments)
        return self.last

    def __getattr__(self, name):
        return getattr(self._fp, name)


class _Framing:
    """What a response promised about its body, taken before the first read.

    ``http.client`` reports two kinds of cut-off body as a clean end of stream:

    * a body shorter than its ``Content-Length``: ``read`` returns what arrived
      and raises nothing;
    * a chunked body cut off inside the final ``0`` line or before the blank
      line that closes the trailer section: the parser accepts the missing
      terminator as complete.

    A chunked body cut off anywhere earlier raises ``IncompleteRead``, which the
    callers refuse like any other failure. Both kinds above are judged here, at
    the end of the body. ``length`` is the parser's own reading of
    ``Content-Length``: it is ``None`` for a chunked response, where the header
    is ignored, and for a value the parser could not read, so the raw header is
    never compared. A response object without these attributes, such as a test
    double, promises nothing and always passes.
    """

    def __init__(self, response):
        self._declared = getattr(response, "length", None)
        self._lines = None
        fp = getattr(response, "fp", None)
        if fp is not None and getattr(response, "chunked", False):
            self._lines = _LastLine(fp)
            response.fp = self._lines

    def require_complete(self, received, reason):
        """Refuse a body that ended cleanly but short; call it once, at the end of the body."""
        if self._declared is not None and received != self._declared:
            raise ObservationRefusal(reason, f"received {received} of {self._declared} bytes")
        if self._lines is not None and self._lines.last not in (b"\r\n", b"\n"):
            # The refusal that a cut-off the parser itself noticed gets.
            raise _transport_refusal(http.client.IncompleteRead(b""))


class ForgejoObserver:
    """Read demand without mutating Forgejo."""

    def __init__(self, config, transport=None, environ=None):
        self._config = config
        self._transport = transport or UrllibTransport(
            config.forgejo.timeout_seconds, config.forgejo.max_response_bytes
        )
        self._environ = environ if environ is not None else os.environ

    def endpoint(self):
        query = urllib.parse.urlencode({"labels": self._label_filter()})
        return self._repository_api("/actions/runners/jobs?" + query)

    def runners_endpoint(self):
        return self._repository_api("/actions/runners")

    def _repository_api(self, suffix):
        owner, repository = self._config.forgejo.repository.split("/", 1)
        return f"{self._config.forgejo.base_url}/api/v1/repos/{owner}/{repository}{suffix}"

    def _label_filter(self):
        """The bare label names the worker advertises, as the server expects.

        An absent ``labels`` parameter is not a narrowing filter: the endpoint
        then admits every waiting or running job in the repository, so the
        parameter is mandatory rather than an optimisation. It is only a
        prefilter: the complete ``runs_on`` comparison in ``_reduce`` still
        decides eligibility, so a job selected by one shared label remains
        incompatible when it also requires a label the worker does not advertise.
        """
        return ",".join(sorted({label.split(":", 1)[0] for label in self._config.worker.labels}))

    def _token(self):
        return _configured_token(
            self._config.forgejo.token_env, self._config.forgejo.token_file, self._environ
        )

    def _headers(self, token):
        return {
            "Authorization": f"token {token}",
            "Accept": "application/json",
            "User-Agent": "ci-burst/0.1",
        }

    def observe(self):
        body = self._transport.get(self.endpoint(), self._headers(self._token()))
        records = _parse_records(body)
        return _reduce(records, self._worker_label_names())

    def runners(self):
        """Read the registration list, a contract separate from the queue.

        The caller must treat a refusal as unavailable fleet evidence, not as
        an admission refusal: the queue remains the only gate on launching.
        """
        body = self._transport.get(self.runners_endpoint(), self._headers(self._token()))
        records = _parse_runners(body)
        return _reduce_runners(records)

    def registrations(self):
        """The ``runners`` list with identities; a record without a usable id or uuid, or a repeated id, refuses it."""
        body = self._transport.get(self.runners_endpoint(), self._headers(self._token()))
        return _parse_registrations(body)

    def _worker_label_names(self):
        names = set()
        for label in self._config.worker.labels:
            names.add(label)
            names.add(label.split(":", 1)[0])
        return frozenset(names)


#: The details of an unexpected status that say the token may not do this.
_FORBIDDEN_DETAILS = frozenset({"HTTP 401", "HTTP 403"})

#: Printable ASCII without space. A token outside this set is refused before it
#: reaches a header: http.client would quote the rejected value in its error.
_TOKEN_SHAPE = re.compile(r"[\x21-\x7e]+")

#: A token file is read whole; anything above this bound is refused before its content.
MAX_TOKEN_FILE_BYTES = 4096


def _read_token_file(path):
    """Return the token text from a safe regular file, or raise a refusal naming only the path."""
    detail = str(path)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ObservationRefusal("FORGEJO_TOKEN_MISSING", detail) from None
    except OSError:
        raise ObservationRefusal("FORGEJO_TOKEN_INVALID", detail) from None
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or (info.st_mode & 0o007) != 0
            or info.st_size > MAX_TOKEN_FILE_BYTES
        ):
            raise ObservationRefusal("FORGEJO_TOKEN_INVALID", detail)
        chunks = []
        remaining = MAX_TOKEN_FILE_BYTES + 1
        while remaining > 0:
            chunk = os.read(descriptor, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    except OSError:
        raise ObservationRefusal("FORGEJO_TOKEN_INVALID", detail) from None
    finally:
        os.close(descriptor)
    if len(data) > MAX_TOKEN_FILE_BYTES:
        raise ObservationRefusal("FORGEJO_TOKEN_INVALID", detail)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ObservationRefusal("FORGEJO_TOKEN_INVALID", detail) from None
    if text.endswith("\r\n"):
        return text[:-2]
    if text.endswith("\n"):
        return text[:-1]
    return text


def _configured_token(token_env, token_file, environ):
    """Return one configured token, refusing without echoing its value."""
    if token_file is not None:
        detail = str(token_file)
        token = _read_token_file(token_file)
    else:
        if token_env is None:
            raise ObservationRefusal("FORGEJO_TOKEN_MISSING", "token_env")
        detail = token_env
        token = environ.get(token_env)
    if not token:
        raise ObservationRefusal("FORGEJO_TOKEN_MISSING", detail)
    if not _TOKEN_SHAPE.fullmatch(token):
        raise ObservationRefusal("FORGEJO_TOKEN_INVALID", detail)
    return token


class ForgejoRegistrations:
    """Re-read and delete one runner registration by id; the only writer to Forgejo.

    Separate from ``ForgejoObserver`` on purpose: it takes its own configured
    token source, so the queue token never reaches a delete. Only the variable
    name or path appears in a refusal, never the token.
    """

    def __init__(
        self,
        base_url,
        repository,
        token_env=None,
        transport=None,
        environ=None,
        timeout_seconds=10,
        max_response_bytes=1_048_576,
        *,
        token_file=None,
    ):
        if (token_env is None) == (token_file is None):
            raise ValueError("exactly one of token_env or token_file is required")
        self._base_url = base_url
        self._owner, self._repository = repository.split("/", 1)
        self._token_env = token_env
        self._token_file = token_file
        self._transport = transport or UrllibTransport(timeout_seconds, max_response_bytes)
        self._environ = environ if environ is not None else os.environ

    def read(self, runner_id):
        """Return the registration that the server answers with, or ``None`` when it is gone (404).

        The answer keeps its own ``id``, so the caller can see an answer about another registration.
        """
        try:
            body = self._transport.get(self._api(runner_id), self._headers())
        except ObservationRefusal as refusal:
            if _not_found(refusal):
                return None
            raise
        return _registration(_decode_json(body, "FORGEJO_RUNNERS_INVALID_JSON"), runner_id)

    def delete(self, runner_id):
        """Return ``True`` when the server deleted the registration, ``False`` on a 404: it was already gone."""
        try:
            self._transport.delete(self._api(runner_id), self._headers())
        except ObservationRefusal as refusal:
            if not _not_found(refusal):
                raise
            return False
        return True

    def _api(self, runner_id):
        if type(runner_id) is not int or runner_id < 1:
            raise ObservationRefusal("FORGEJO_RUNNERS_UNEXPECTED_SHAPE", "runner id must be a positive integer")
        return f"{self._base_url}/api/v1/repos/{self._owner}/{self._repository}/actions/runners/{runner_id}"

    def _headers(self):
        token = _configured_token(self._token_env, self._token_file, self._environ)
        return {"Authorization": f"token {token}", "Accept": "application/json", "User-Agent": "ci-burst/0.1"}


def _not_found(refusal):
    return refusal.reason == "FORGEJO_UNEXPECTED_STATUS" and refusal.detail == "HTTP 404"


_IDENTIFIER = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _safe_identifier(value):
    """Echo an opaque provider identifier only when its shape is bounded."""
    return value if _IDENTIFIER.fullmatch(value) else "<redacted>"


def _refuse_constant(name):
    raise ValueError(name)


def _decode_json(body, reason):
    """Decode a response, or refuse it with ``reason``.

    ``ValueError`` covers text that is not UTF-8, text that is not JSON (the
    constants ``NaN`` and ``Infinity`` that Python reads are not JSON) and an
    integer longer than the interpreter converts. ``RecursionError`` is a nesting
    deeper than it follows.
    """
    try:
        return json.loads(body.decode("utf-8"), parse_constant=_refuse_constant)
    except (ValueError, RecursionError):
        raise ObservationRefusal(reason) from None


def _parse_records(body):
    payload = _decode_json(body, "FORGEJO_INVALID_JSON")
    if payload is None:
        # The server marshals its Go nil slice as JSON null when the label
        # filter matches nothing. That is a verified empty queue, not a shape
        # error: the request succeeded and the server answered.
        return []
    if not isinstance(payload, list):
        raise ObservationRefusal("FORGEJO_UNEXPECTED_SHAPE", "expected a JSON array of action run jobs")
    return payload


def _record(record, index):
    where = f"record {index}"
    if not isinstance(record, dict):
        raise ObservationRefusal("FORGEJO_UNEXPECTED_SHAPE", f"{where} is not an object")
    handle = record.get("handle")
    status = record.get("status")
    job_id = record.get("id")
    attempt = record.get("attempt")
    runs_on = record.get("runs_on")
    if not isinstance(handle, str) or not handle:
        raise ObservationRefusal("FORGEJO_UNEXPECTED_SHAPE", f"{where}.handle must be a non-empty string")
    if not isinstance(status, str) or not status:
        raise ObservationRefusal("FORGEJO_UNEXPECTED_SHAPE", f"{where}.status must be a non-empty string")
    if type(job_id) is not int:
        raise ObservationRefusal("FORGEJO_UNEXPECTED_SHAPE", f"{where}.id must be an integer")
    if type(attempt) is not int or attempt < 1:
        raise ObservationRefusal("FORGEJO_UNEXPECTED_SHAPE", f"{where}.attempt must be an integer of at least one")
    if not isinstance(runs_on, list) or any(not isinstance(label, str) or not label for label in runs_on):
        raise ObservationRefusal("FORGEJO_UNEXPECTED_SHAPE", f"{where}.runs_on must be an array of labels")
    if "needs" not in record:
        raise ObservationRefusal("FORGEJO_UNEXPECTED_SHAPE", f"{where}.needs is absent")
    needs = record["needs"]
    # Dependency metadata, carried but never used to decide eligibility: the
    # server populates it from the workflow and does not clear it when the
    # dependency finishes. A Go nil slice marshals as null and means "no
    # `needs:` key". An absent key is still a shape error, so the record is
    # refused rather than read as "no dependencies".
    if needs is not None and (
        not isinstance(needs, list) or any(not isinstance(need, str) for need in needs)
    ):
        raise ObservationRefusal("FORGEJO_UNEXPECTED_SHAPE", f"{where}.needs must be an array of strings")
    if status not in (RUNNABLE_STATUS, BLOCKED_STATUS) and status not in ASSIGNED_OR_TERMINAL_STATUSES:
        raise ObservationRefusal("FORGEJO_UNKNOWN_STATUS", "unrecognized job status")
    return handle, job_id, attempt, status, tuple(runs_on), tuple(needs or ())


def _parse_runners(body):
    payload = _decode_json(body, "FORGEJO_RUNNERS_INVALID_JSON")
    if payload is None:
        # A nil slice marshals as JSON null: a verified empty registration list.
        return []
    if not isinstance(payload, list):
        raise ObservationRefusal("FORGEJO_RUNNERS_UNEXPECTED_SHAPE", "expected a JSON array of runners")
    return payload


def _runner_record(record, index):
    where = f"runner {index}"
    if not isinstance(record, dict):
        raise ObservationRefusal("FORGEJO_RUNNERS_UNEXPECTED_SHAPE", f"{where} is not an object")
    name = record.get("name")
    if not isinstance(name, str) or not name:
        raise ObservationRefusal("FORGEJO_RUNNERS_UNEXPECTED_SHAPE", f"{where}.name must be a non-empty string")
    status = record.get("status")
    if not isinstance(status, str) or status not in RUNNER_STATUSES:
        # The value is never echoed: a response field can hold any text, a secret included.
        raise ObservationRefusal("FORGEJO_RUNNERS_UNKNOWN_STATUS", f"{where} status is not recognized")
    # A runner sends its labels after it registers, in a second call. Until then
    # the server holds a Go nil slice, which marshals as null. A runner that ends
    # between the two calls keeps it. An absent key is still a shape error.
    labels = record.get("labels", ...)
    if labels is not None and (
        not isinstance(labels, list) or any(not isinstance(label, str) or not label for label in labels)
    ):
        raise ObservationRefusal("FORGEJO_RUNNERS_UNEXPECTED_SHAPE", f"{where}.labels must be an array of labels")
    ephemeral = record.get("ephemeral")
    if type(ephemeral) is not bool:
        raise ObservationRefusal("FORGEJO_RUNNERS_UNEXPECTED_SHAPE", f"{where}.ephemeral must be a boolean")
    return status, ephemeral


def _registration(record, index):
    """One list entry or one by-id answer: ``_runner_record``'s checks, plus the id and the uuid."""
    status, ephemeral = _runner_record(record, index)
    where = f"runner {index}"
    runner_id, uuid = record.get("id"), record.get("uuid")
    if type(runner_id) is not int or runner_id < 1:
        raise ObservationRefusal("FORGEJO_RUNNERS_UNEXPECTED_SHAPE", f"{where}.id must be a positive integer")
    if not isinstance(uuid, str) or not uuid:
        raise ObservationRefusal("FORGEJO_RUNNERS_UNEXPECTED_SHAPE", f"{where}.uuid must be a non-empty string")
    return Registration(runner_id, uuid, record["name"], status, ephemeral)


def _parse_registrations(body):
    registrations = tuple(_registration(record, index) for index, record in enumerate(_parse_runners(body)))
    if len({registration.id for registration in registrations}) != len(registrations):
        raise ObservationRefusal("FORGEJO_RUNNERS_UNEXPECTED_SHAPE", "a registration id appears twice")
    return registrations


def _reduce_runners(records):
    """Count registrations by connection and by the ephemeral flag.

    A registration is connected when Forgejo reports it ``active`` or ``idle``,
    and counts once, as active. ``_runner_record`` has already refused every
    status outside ``active``, ``idle`` and ``offline``, so a registration that
    is not connected is offline.

    The shipped bootstrap registers an ephemeral runner, so only those counts
    describe this deployment's own workers; a persistent runner on the same
    repository is counted in the totals and left out of the fleet estimate.
    """
    total = active = offline = ephemeral_total = ephemeral_active = ephemeral_offline = 0
    for index, record in enumerate(records):
        status, ephemeral = _runner_record(record, index)
        connected = status in RUNNER_CONNECTED_STATUSES
        total += 1
        if connected:
            active += 1
        else:
            offline += 1
        if ephemeral:
            ephemeral_total += 1
            if connected:
                ephemeral_active += 1
            else:
                ephemeral_offline += 1
    return Runners(
        contract=RUNNERS_CONTRACT,
        total=total,
        active=active,
        offline=offline,
        ephemeral_total=ephemeral_total,
        ephemeral_active=ephemeral_active,
        ephemeral_offline=ephemeral_offline,
    )


def _reduce(records, worker_labels):
    """Deduplicate attempts and keep only runnable, label-compatible demand.

    A ``waiting`` record is demand whatever its ``needs`` says; a ``blocked``
    record is dependency-blocked work and is counted, never launched; anything
    already assigned or finished is counted as such. A ``running`` record whose
    labels the worker supports is also counted as fleet context, never demand.
    """
    attempts = []
    seen = {}
    blocked = assigned = incompatible = duplicates = running = 0
    notes = []
    for index, record in enumerate(records):
        handle, job_id, attempt, status, labels, needs = _record(record, index)
        signature = (job_id, attempt, status, labels, needs)
        if handle in seen:
            if seen[handle] != signature:
                raise ObservationRefusal("FORGEJO_INCONSISTENT_ATTEMPT", "conflicting duplicate attempt")
            duplicates += 1
            continue
        seen[handle] = signature
        if status == BLOCKED_STATUS:
            blocked += 1
            continue
        if status == "running" and labels and set(labels).issubset(worker_labels):
            running += 1
        if status != RUNNABLE_STATUS:
            assigned += 1
            continue
        if not labels:
            incompatible += 1
            notes.append("job_without_labels")
            continue
        if not set(labels).issubset(worker_labels):
            incompatible += 1
            continue
        attempts.append(Attempt(handle=handle, job_id=job_id, attempt=attempt, status=status, labels=labels, needs=needs))
    attempts.sort(key=lambda item: (item.job_id, item.attempt, item.handle))
    return Observation(
        contract=CONTRACT,
        attempts=tuple(attempts),
        seen=len(records),
        blocked=blocked,
        assigned=assigned,
        incompatible=incompatible,
        duplicates=duplicates,
        running=running,
        notes=tuple(notes),
    )
