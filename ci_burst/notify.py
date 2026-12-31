"""Optional messages about a change of the state of a deployment.

Only ``export`` sends, after it has published its files. ``docs/notifications.md``
is the operator page. An address can hold a key or a topic name that works like a
password, so every address comes from a file, and a failure is reported as the
channel name and a reason code only: never an address or a response.
"""

import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request

from .errors import ObservationRefusal
from .forgejo import _read_token_file

#: Each event, with the sentence for its start and the sentence for its end.
EVENTS = {
    "budget_used_up": ("The launch budget is used up.", "The launch budget allows a launch again."),
    "router_down": ("The router is not running.", "The router is running again."),
    "cheaper_type": (
        "A watched instance type is cheaper than every listed type by the set percentage: {types}.",
        "No watched instance type is cheaper than every listed type by the set percentage now.",
    ),
}

#: The longest wait for one request, name resolution included. A run makes at most
#: one for each channel; the start timeout of the shipped unit covers them all.
TIMEOUT_SECONDS = 3

PUSHOVER_URL = "https://api.pushover.net/1/messages.json"

#: A value from a file is one word of printable ASCII, as a Forgejo token is.
_WORD = re.compile(r"[\x21-\x7e]+")


class _Failed(Exception):
    """One message was not delivered. The argument is the reason code."""


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the request to another address."""

    def redirect_request(self, *arguments):  # noqa: ARG002
        return None


def parse_record(content):
    """Return the delivered events of each channel. Damaged content counts as empty."""
    try:
        record = json.loads(content or b"{}")
        if all(isinstance(events, list) and set(events) <= set(EVENTS) for events in record.values()):
            return record
    except (ValueError, TypeError, AttributeError, RecursionError):
        pass
    return {}


def deliver(deployment, channels, states, delivered, types=""):
    """Send each channel its changes in one message, and return ``(failures, delivered)``.

    ``states`` maps an event to ``True`` (active), ``False`` or ``None``. An
    unknown state is no change. ``delivered`` holds, for each channel, the events
    whose start that channel got and whose end it did not get yet. A failed
    message changes nothing there, so the next run compares again. ``types`` names
    the cheaper instance types in the start sentence of ``cheaper_type``.
    """
    failures, kept = [], {}
    for channel, files in channels.items():
        told = set(delivered.get(channel, ()))
        changed = {event for event, active in states.items() if active is not None and active != (event in told)}
        if changed:
            sentences = " ".join(EVENTS[event][0 if states[event] else 1] for event in states if event in changed)
            sentences = sentences.replace("{types}", types)
            started = any(states[event] for event in changed)
            try:
                _send(channel, files, f"ci-burst {deployment}", f"{deployment}: {sentences}", started)
            except _Failed as failure:
                failures.append({"channel": channel, "reason": str(failure)})
            else:
                told ^= changed
        if told:
            kept[channel] = sorted(told)
    return failures, kept


def _word(path):
    """Return the one word that a file holds, under the checks of a Forgejo token file."""
    try:
        value = _read_token_file(path)
    except ObservationRefusal as refusal:
        missing = refusal.reason == "FORGEJO_TOKEN_MISSING"
        raise _Failed("NOTIFY_FILE_MISSING" if missing else "NOTIFY_FILE_INVALID") from None
    if not _WORD.fullmatch(value):
        raise _Failed("NOTIFY_FILE_INVALID")
    return value


def _address(path):
    """Return the address in a file: ``https``, with a host and without user information."""
    url = _word(path)
    try:
        parts = urllib.parse.urlsplit(url)
        # Reading ``port`` refuses one that is not a number.
        if parts.scheme == "https" and parts.hostname and "@" not in parts.netloc and parts.port != 0:
            return url
    except ValueError:
        pass
    raise _Failed("NOTIFY_URL_REFUSED")


def _apprise(files, title, message, started):
    body = {"title": title, "body": message, "type": "warning" if started else "success"}
    return _address(files["url_file"]), json.dumps(body).encode(), {"Content-Type": "application/json"}


def _ntfy(files, title, message, started):  # noqa: ARG001
    headers = {"Title": title, "Content-Type": "text/plain; charset=utf-8"}
    if "token_file" in files:
        headers["Authorization"] = f"Bearer {_word(files['token_file'])}"
    return _address(files["url_file"]), message.encode(), headers


def _pushover(files, title, message, started):  # noqa: ARG001
    form = {"token": _word(files["token_file"]), "user": _word(files["user_file"]), "title": title, "message": message}
    return PUSHOVER_URL, urllib.parse.urlencode(form).encode(), {"Content-Type": "application/x-www-form-urlencoded"}


_CHANNELS = {"apprise": _apprise, "ntfy": _ntfy, "pushover": _pushover}


def _send(channel, files, title, message, started):
    """Make one request, or raise ``_Failed``. Any 2xx status is a delivery."""
    url, body, headers = _CHANNELS[channel](files, title, message, started)
    outcome = []

    def post():
        try:
            request = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.build_opener(_RefuseRedirects).open(request, timeout=TIMEOUT_SECONDS):
                outcome.append(None)
        except urllib.error.HTTPError as error:
            error.close()
            outcome.append("NOTIFY_REDIRECT_REFUSED" if 300 <= error.code < 400 else "NOTIFY_STATUS")
        except Exception as error:  # noqa: BLE001 - the message of an error can quote the address
            timed_out = isinstance(getattr(error, "reason", error), TimeoutError)
            outcome.append("NOTIFY_TIMEOUT" if timed_out else "NOTIFY_UNAVAILABLE")

    # The socket timeout bounds each operation only, so a daemon thread bounds the wait.
    sender = threading.Thread(target=post, name="ci-burst-notify", daemon=True)
    sender.start()
    sender.join(TIMEOUT_SECONDS)
    if not outcome:
        raise _Failed("NOTIFY_TIMEOUT")
    if outcome[0] is not None:
        raise _Failed(outcome[0])
