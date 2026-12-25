"""The operator pause: a bounded, read-only look at one root-owned file on the host.

While a pause is in force the controller sends no launch request. Only an absent file or a
valid pause that has ended means "not paused". Every other state that cannot be read or is
not valid counts as a pause without an end, so a fault never starts a worker.

This module imports no provider module and never writes, repairs or removes the file.
"""

import json
import os
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

#: The path is fixed. ``read_pause`` looks it up at each call, so a test can replace it.
PAUSE_FILE = Path("/var/lib/ci-burst-pause/pause.json")

STATE_VERSION = 1
MAX_STATE_BYTES = 4096
MAX_PAUSE_SECONDS = 7 * 24 * 60 * 60
MAX_REASON_LENGTH = 200


@dataclass(frozen=True)
class Pause:
    """A pause in force. ``until`` and ``text`` are ``None`` when the state is unreadable."""

    #: The reason code: ``paused`` or ``pause_unreadable``.
    reason: str
    until: int | None = None
    #: The operator's own words.
    text: str | None = None

    def as_dict(self):
        if self.until is None:
            return {"unreadable": True}
        return {"until": self.until, "reason": self.text}


def read_pause(clock, path=None):
    """Return the pause in force, or ``None``. ``clock`` is called only for a valid file."""
    try:
        raw = _read(PAUSE_FILE if path is None else path)
        if raw is None:
            return None
        until, text = _parse(raw)
    except Exception:  # noqa: BLE001 - whatever the fault is, it must not permit a launch
        return Pause(reason="pause_unreadable")
    return Pause(reason="paused", until=until, text=text) if clock() < until else None


def utc(until):
    """Return whole epoch seconds as UTC text."""
    return datetime.fromtimestamp(until, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read(path):
    """Return the bytes of the regular file at ``path``, or ``None`` when there is none."""
    try:
        # A link is refused, and a FIFO without a writer cannot block the pass.
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("not a regular file")
        # One byte past the bound shows a file that is too large.
        raw = os.read(descriptor, MAX_STATE_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(raw) > MAX_STATE_BYTES:
        raise ValueError("too large")
    return raw


def _members(pairs):
    members = dict(pairs)
    if len(members) != len(pairs):
        raise ValueError("a member is named twice")
    return members


def _parse(raw):
    """Return ``(until, reason text)`` of a valid state; raise for any other content."""
    state = json.loads(raw.decode("utf-8"), object_pairs_hook=_members)
    if not isinstance(state, dict) or set(state) != {"version", "since", "until", "reason"}:
        raise ValueError("wrong members")
    since, until, text = state["since"], state["until"], state["reason"]
    # ``type`` and not ``isinstance``: a JSON boolean is no number.
    if any(type(value) is not int for value in (state["version"], since, until)) or type(text) is not str:
        raise ValueError("wrong type")
    if state["version"] != STATE_VERSION or not 0 < until - since <= MAX_PAUSE_SECONDS:
        raise ValueError("wrong version or length")
    if not 1 <= len(text) <= MAX_REASON_LENGTH or not text.isprintable():
        raise ValueError("wrong reason text")
    utc(until)  # An end that no calendar date can show is not valid.
    return until, text
