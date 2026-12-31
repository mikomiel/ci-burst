"""What every forge adapter shares: the observation types, the bounded HTTP transport and the observer seam.

A refusal code starts with the adapter's ``reason_prefix``, so each forge has
its own codes. The default is ``FORGEJO``.
"""

import http.client
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol

from .errors import ObservationRefusal


@dataclass(frozen=True)
class Attempt:
    """One observed job attempt, identified by its contract handle."""

    handle: str
    job_id: int
    attempt: int
    status: str
    labels: tuple
    needs: tuple
    #: Epoch seconds at which the forge queued the job; ``None`` when the forge does not say.
    queued_at: float | None = None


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


class QueueObserver(Protocol):
    """What the controller asks of a forge. Neither call mutates the forge."""

    def observe(self) -> Observation: ...

    def runners(self) -> Runners: ...


def observer_for(config) -> QueueObserver:
    """The observer of the configured forge. The set of forges is closed; today it holds Forgejo."""
    from .forgejo import ForgejoObserver  # local: forgejo imports this module

    return ForgejoObserver(config)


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

    def __init__(self, timeout_seconds, max_response_bytes, reason_prefix="FORGEJO"):
        self._prefix = reason_prefix
        self._timeout = timeout_seconds
        self._limit = max_response_bytes

    def get(self, url, headers):
        """Return the body alone; the bound and the refusals are ``get_with_headers``'s."""
        return self.get_with_headers(url, headers)[0]

    def get_with_headers(self, url, headers):
        """Return ``(body, headers)`` of a 200 response of at most ``max_response_bytes``.

        The header names are lower case. Of a repeated header, the last value is kept.

        The codes start with ``reason_prefix``; the default is named here.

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
        request = _request(
            urllib.request.Request, url, headers=headers, method=method, reason_prefix=self._prefix
        )
        try:
            with self._open(request) as response:
                status = response.status
                framing = _Framing(response, self._prefix)
                body = response.read(self._limit + 1)
                # A test double may carry no headers.
                received = getattr(response, "headers", None) or {}
                response_headers = {name.lower(): value for name, value in received.items()}
        except _CUT_OFF as error:
            raise _transport_refusal(error, self._prefix) from None
        if len(body) > self._limit:
            raise ObservationRefusal(f"{self._prefix}_RESPONSE_TOO_LARGE", f"limit {self._limit} bytes")
        if status != accepted:
            raise ObservationRefusal(f"{self._prefix}_UNEXPECTED_STATUS", f"HTTP {status}")
        framing.require_complete(len(body), f"{self._prefix}_RESPONSE_TRUNCATED")
        return body, response_headers

    def _open(self, request):
        """Open one request; tests replace this boundary with a fake response."""
        return urllib.request.build_opener(_RefuseRedirects(self._prefix)).open(request, timeout=self._timeout)


def _request(factory, *arguments, reason_prefix="FORGEJO", **keywords):
    """Build a request; a URL that urllib rejects is a transport refusal, not a raw error."""
    try:
        return factory(*arguments, **keywords)
    except ValueError as error:
        raise _transport_refusal(error, reason_prefix) from None


def _transport_refusal(error, reason_prefix="FORGEJO"):
    if isinstance(error, urllib.error.HTTPError):
        return ObservationRefusal(f"{reason_prefix}_UNEXPECTED_STATUS", f"HTTP {error.code}")
    return ObservationRefusal(f"{reason_prefix}_UNAVAILABLE", type(error).__name__)


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, reason_prefix="FORGEJO"):
        self._prefix = reason_prefix

    def redirect_request(self, request, file_pointer, code, message, headers, new_url):  # noqa: ARG002
        raise ObservationRefusal(f"{self._prefix}_REDIRECT_REFUSED", f"HTTP {code}")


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

    def __init__(self, response, reason_prefix="FORGEJO"):
        self._prefix = reason_prefix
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
            raise _transport_refusal(http.client.IncompleteRead(b""), self._prefix)


#: Printable ASCII without space. A token outside this set is refused before it
#: reaches a header: http.client would quote the rejected value in its error.
_TOKEN_SHAPE = re.compile(r"[\x21-\x7e]+")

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
