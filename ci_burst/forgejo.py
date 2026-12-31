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

import os
import stat
import time
import urllib.parse

from .errors import ObservationRefusal
from .forge import (
    _TOKEN_SHAPE,
    Attempt,
    Observation,
    Registration,
    Runners,
    UrllibTransport,
    _decode_json,
    _RefuseRedirects,  # noqa: F401 - imported from here by the tests
)

CONTRACT = "forgejo-17.0.1-runners-jobs"

#: The codes that ``forge.UrllibTransport`` raises with the ``FORGEJO`` prefix. It
#: builds them from the prefix, so they are written out here for the check in
#: ``tests/test_explain.py`` that every emitted code has an explanation.
TRANSPORT_REFUSALS = (
    "FORGEJO_UNAVAILABLE",
    "FORGEJO_UNEXPECTED_STATUS",
    "FORGEJO_REDIRECT_REFUSED",
    "FORGEJO_RESPONSE_TOO_LARGE",
    "FORGEJO_RESPONSE_TRUNCATED",
)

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
        return _reduce_runners(self._runner_records())

    def registrations(self):
        """The ``runners`` list with identities; a record without a usable id or uuid, or a repeated id, refuses it."""
        return _parse_registrations(self._runner_records())

    def _runner_records(self):
        """Every page of the list, ordered by the server by the last contact of each runner.

        A runner can therefore move between pages during the read. An id that an earlier page
        held is skipped, and while the list is shorter than the server's total, the pages are
        read again. A list that takes longer than one request may take is refused, so a part
        of it is never taken for all of it.
        """
        headers, started = self._headers(self._token()), time.monotonic()
        records, identifiers, page = [], set(), 1
        while True:
            query = urllib.parse.urlencode({"page": page, "limit": RUNNERS_PER_PAGE})
            body, answer = self._transport.get_with_headers(f"{self.runners_endpoint()}?{query}", headers)
            rows = _parse_runners(body)
            if time.monotonic() - started >= self._config.forgejo.timeout_seconds:
                raise ObservationRefusal("FORGEJO_UNAVAILABLE", "the runner list took too long")
            new = [row for row in rows if _identifier(row) not in identifiers]
            records += new
            identifiers.update(identifier for identifier in map(_identifier, new) if identifier is not None)
            total = answer.get("x-total-count", "")
            if len(records) >= int(total) if total.isdecimal() else not rows:
                return records
            page = page + 1 if rows else 1

    def _worker_label_names(self):
        names = set()
        for label in self._config.worker.labels:
            names.add(label)
            names.add(label.split(":", 1)[0])
        return frozenset(names)


#: The details of an unexpected status that say the token may not do this.
_FORBIDDEN_DETAILS = frozenset({"HTTP 401", "HTTP 403"})

#: The entries that one request for the runner list asks for. The server can answer with fewer.
RUNNERS_PER_PAGE = 50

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


def _identifier(record):
    """The usable id of a list entry, or ``None``; ``_registration`` judges the entry itself."""
    value = record.get("id") if isinstance(record, dict) else None
    return value if type(value) is int else None


def _parse_registrations(records):
    registrations = tuple(_registration(record, index) for index, record in enumerate(records))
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
