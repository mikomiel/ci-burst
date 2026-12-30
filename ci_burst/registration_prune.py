"""Delete the runner registrations that ended ephemeral workers leave offline.

Forgejo removes an ephemeral registration only after its runner ran a job, so a
worker that ends without one leaves an ``offline`` registration for ever. The
runner name is never an identity: a worker on a reused address registers under
its predecessor's name. A registration is its id and uuid, and its age is the
time this job first saw that id.

Why a registration that is offline ``WORKER_LIFETIME_SECONDS`` plus the margin
after first sight belongs to a dead worker: a worker alive at first sight dies
within the lifetime (the bootstrap arms a hard stop, and the controller reaps
expired instances); a reused name registers a new id with a new clock; an id
that returns with another uuid starts a new clock too, and the id and uuid are
read again before every delete; losing the state file only restarts the clocks.
Without ``apply`` nothing is deleted.
"""

import json
import os
import time
from pathlib import Path

from .config import REGISTRATION_STATE_FILE as STATE_FILE, WORKER_LIFETIME_SECONDS
from .errors import ConfigRefusal, ObservationRefusal
from .export import _read_event_file, _refuse_constant, _refuse_repeated_member, _write_atomic
from .forgejo import _FORBIDDEN_DETAILS, _configured_token, ForgejoObserver, ForgejoRegistrations

#: ``deploy/runner/bootstrap.sh`` registers ``burst-<hostname>``; no other name is this fleet's.
NAME_PREFIX = "burst-"
MAX_STATE_BYTES = 16 * 1024 * 1024
#: With a 401 or a 403, the refusals that every later request of the run would meet too.
_RUN_ENDING = ("FORGEJO_TOKEN_MISSING", "FORGEJO_TOKEN_INVALID", "FORGEJO_UNAVAILABLE")


def prune(config, *, apply=False, clock=time.time, observer=None, client=None):
    """Run once and return the report. ``observer`` and ``client`` are the test seams."""
    settings = config.registration_cleanup
    if settings is None:
        return {"decision": "disabled"}
    ledger = Path(config.state.database)
    path = ledger.parent / STATE_FILE
    # Both refusals come before any request, read or write.
    if path.resolve() == ledger.resolve() or (
        os.path.exists(path) and os.path.exists(ledger) and os.path.samefile(path, ledger)  # a hard link
    ):
        raise ConfigRefusal(
            "CONFIG_INVALID", f"state.database: the prune's state file {STATE_FILE} resolves to the ledger"
        )
    if apply and _holds_the_queue_token(config, settings):
        source = "registration_cleanup.token_file" if settings.token_file is not None else "registration_cleanup.token_env"
        raise ConfigRefusal(
            "CONFIG_INVALID", f"{source}: must hold a different token than the forgejo token"
        )
    # A refusal of the list escapes here, before the state file is read or written.
    listed = (observer or ForgejoObserver(config)).registrations()
    now = int(clock())  # after the list: a first sight is never earlier than the answer that shows the registration
    stored, state_reset = _read_state(path)
    ours = [registration for registration in listed if _ours(registration)]
    tracked = {registration.id: _first_seen(registration, stored, now) for registration in ours}
    threshold = WORKER_LIFETIME_SECONDS + settings.margin_seconds
    due = sorted(
        (r for r in ours if r.status == "offline" and now - tracked[r.id][1] >= threshold),
        key=lambda r: (tracked[r.id][1], r.id),
    )
    chosen = due[: settings.cap]
    report = {
        "apply": apply,
        "listed": len(listed),
        "candidates": len(due),
        "would_delete": [] if apply else [registration.id for registration in chosen],
        "deleted": [],
        "skipped": {},
        "failed": {},
        "state_reset": state_reset,
    }
    if apply and chosen:
        client = client or ForgejoRegistrations(
            config.forgejo.base_url,
            config.forgejo.repository,
            settings.token_env,
            timeout_seconds=config.forgejo.timeout_seconds,
            max_response_bytes=config.forgejo.max_response_bytes,
            token_file=settings.token_file,
        )
        _delete(chosen, client, tracked, report)
    _write_state(path, tracked)
    report["tracked"] = len(tracked)
    report["decision"] = "prune_failed" if report["failed"] else ("pruned" if apply else "planned")
    return report


def _holds_the_queue_token(config, settings):
    """True when both configured sources yield one non-empty token value: the prune would write with the queue token."""
    try:
        queue = _configured_token(config.forgejo.token_env, config.forgejo.token_file, os.environ)
        prune = _configured_token(settings.token_env, settings.token_file, os.environ)
    except ObservationRefusal:
        return False
    return bool(queue) and queue == prune


def _ours(registration):
    """The shape of this fleet's workers: ephemeral, and named by the bootstrap."""
    return registration.ephemeral and registration.name.startswith(NAME_PREFIX)


def _first_seen(registration, stored, now):
    """Keep the time of first sight while the uuid matches; any other uuid starts a new clock."""
    uuid, first_seen = stored.get(registration.id, (None, now))
    return (uuid, first_seen) if uuid == registration.uuid else (registration.uuid, now)


def _delete(chosen, client, tracked, report):
    """Read each registration again by id and delete it.

    A refusal about one registration does not stop the others: candidates go oldest first, so it would
    block every later deletion for ever. A refusal that every request would meet ends the loop.
    A delete that answers 404 did not delete it: the registration is ``skipped`` as ``gone``.
    """
    for registration in chosen:
        try:
            current = client.read(registration.id)
            reason = _skip_reason(registration, current)
            if reason is None and not client.delete(registration.id):
                reason = "gone"
        except ObservationRefusal as refusal:
            report["failed"][str(registration.id)] = refusal.as_dict()
            if refusal.reason in _RUN_ENDING or refusal.detail in _FORBIDDEN_DETAILS:
                return
            continue
        if reason is None:
            report["deleted"].append(registration.id)
        else:
            report["skipped"][str(registration.id)] = reason
        if reason in (None, "gone"):
            del tracked[registration.id]


def _skip_reason(listed, current):
    """Why the second read forbids the delete, or ``None``."""
    if current is None:
        return "gone"
    if current.id != listed.id:
        return "id_mismatch"
    if current.uuid != listed.uuid:
        return "uuid_changed"
    if not _ours(current) or current.status != "offline":
        return "not_eligible"
    return None


def _read_state(path):
    """Return ``({id: (uuid, first_seen)}, state_reset)``; a missing file is empty, an unusable one is reset."""
    try:
        content = _read_event_file(path, MAX_STATE_BYTES)
        if content is None:
            return {}, False
        document = json.loads(
            content.decode("utf-8"),
            parse_constant=_refuse_constant,
            object_pairs_hook=_refuse_repeated_member,
        )
        if type(document["version"]) is not int or document["version"] != 1:
            raise ValueError("version")
        stored = {}
        for key, entry in document["seen"].items():
            identifier = int(key)
            if str(identifier) != key or identifier < 1:
                raise ValueError("key")
            if not isinstance(entry["uuid"], str) or type(entry["first_seen"]) is not int:
                raise ValueError("entry")
            if entry["first_seen"] < 0:
                raise ValueError("first_seen")
            stored[identifier] = (entry["uuid"], entry["first_seen"])
        return stored, False
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return {}, True


def _write_state(path, tracked):
    """Write ``{"version": 1, "seen": {"<id>": {"uuid": ..., "first_seen": <epoch>}}}`` beside the ledger."""
    seen = {str(key): {"uuid": uuid, "first_seen": first_seen} for key, (uuid, first_seen) in tracked.items()}
    _write_atomic(path, json.dumps({"version": 1, "seen": seen}, sort_keys=True) + "\n")
