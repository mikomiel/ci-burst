"""Delete the Forgejo registration that an ended worker leaves behind.

Forgejo 17.0.1 removes an ephemeral runner only after it ran a job, so a worker
that ends its claim window without one leaves an offline registration for good.
This step removes a registration only when the controller *knows* its worker
ended: the registration's name equals the runner name that the ledger recorded,
from the provider read, for an operation whose instance the provider reported
``terminated``. It never matches by age, by status alone or by a name prefix.

``decide`` is the selection, shared by ``plan`` and ``apply``, so a plan lists the
registrations that an apply would try. ``run`` is the apply step: it re-reads
each one by identifier and deletes it only when the re-read still shows the same
identifier, the same name, an ephemeral runner and the ``offline`` status.

The result is a ``report``: counts and reason codes, never a token, a name or a
response body. No failure in this step is a refusal of the pass; the caller keeps
the report and the decision stays what it was.
"""

import re
from collections import Counter

from .aws import RUNNER_NAME_PREFIX
from .errors import DeadlineRefusal, ObservationRefusal
from .ledger import INSTANCE_TERMINATED, NONTERMINAL

#: Refusals of a re-read that skip the registration instead of failing it: the
#: response cannot be judged, or the cleanup token cannot be used at all.
_SKIPPED = {
    "FORGEJO_TOKEN_MISSING": "token_missing",
    "FORGEJO_TOKEN_INVALID": "token_invalid",
    "FORGEJO_RUNNERS_INVALID_JSON": "unparseable",
    "FORGEJO_RUNNERS_UNEXPECTED_SHAPE": "unparseable",
    "FORGEJO_RUNNERS_UNKNOWN_STATUS": "unparseable",
}

#: A skip that holds for every registration still waiting, so the step stops.
_STOPS = ("deferred", "token_missing", "token_invalid")

_HTTP_STATUS = re.compile(r"HTTP [1-5][0-9]{2}")


def new_report(cap):
    """The apply result of the step: counts, and how many of each reason they carry."""
    return {"enabled": True, "cap": cap, "deleted": 0, "skipped": 0, "failed": 0, "reasons": {}}


def plan_report(report, wanted):
    """The plan's view of ``report``: the identifiers it would delete, and no count of a mutation."""
    return {
        "enabled": True,
        "cap": report["cap"],
        "candidates": [registration.id for registration in wanted],
        "skipped": report["skipped"],
        "reasons": report["reasons"],
    }


def defer(report):
    """Note that the pass budget cut the step short; no request was sent for what it left."""
    report["deferred"] = True


def fail(report, error):
    """Count an unexpected exception of the step as one failure, keeping only its class name."""
    _count(report, "failed", "step_error")
    report["error"] = type(error).__name__


def select(registrations, operations, instances=()):
    """Split the registrations that match an ended worker's name into candidates and skips.

    ``operations`` are the ledger rows of this deployment's scope. ``instances``
    are the provider's owned instances when the caller has just read them;
    ``plan`` has none, so it judges a name in use from the ledger alone. A
    registration whose name no ended worker recorded is not judged at all: it is
    neither a candidate nor a skip, whatever its age or prefix. A recorded name
    that is not ``burst-`` plus a label is never matched, so a foreign name stays
    safe even if a defect recorded it.

    Return ``(candidates, skips)``: the registrations that may be re-read, in
    ascending identifier order, and a ``(reason, registration)`` pair for each
    matching registration that stays. Several ended workers may have recorded one
    name, because private addresses are reused; that is no doubt, since each of
    them ended, and a name that a live worker holds is ``name_in_use`` whatever
    else recorded it. A worker has ended when its operation is
    terminal because the provider reported the instance ``terminated``; a worker
    that merely aged out of the provider's listing has not. A listed instance that
    is not terminated and derives no name may have reused an ended worker's
    address and registered under its name, so while one exists no registration
    that would be a candidate is: each is skipped as ``identity_unknown``.
    """
    ended = set()
    in_use = set()
    for operation in operations:
        name = operation.runner_name
        if name is None:
            continue
        if operation.state == "terminal" and operation.detail == INSTANCE_TERMINATED:
            # Only a name of the form this controller derives is matched, even if a defect recorded another.
            if name.startswith(RUNNER_NAME_PREFIX) and len(name) > len(RUNNER_NAME_PREFIX):
                ended.add(name)
        elif operation.state in NONTERMINAL:
            in_use.add(name)
    in_use.update(
        instance.runner_name
        for instance in instances
        if instance.state != "terminated" and instance.runner_name is not None
    )
    # A live worker with no usable name may have reused an ended worker's address and registered under its name.
    unnamed_live = any(instance.state != "terminated" and instance.runner_name is None for instance in instances)
    listed = Counter(registration.name for registration in registrations)
    candidates, skips = [], []
    for registration in registrations:
        name = registration.name
        if name not in ended:
            continue
        if registration.id is None:
            reason = "unparseable"
        elif not registration.ephemeral:
            reason = "not_ephemeral"
        elif listed[name] > 1:
            # Two registrations carry the name: nothing proves which one is whose.
            reason = "ambiguous_name"
        elif name in in_use:
            reason = "name_in_use"
        elif registration.status != "offline":
            reason = "not_offline"
        elif unnamed_live:
            reason = "identity_unknown"
        else:
            candidates.append(registration)
            continue
        skips.append((reason, registration))
    candidates.sort(key=lambda registration: registration.id)
    return candidates, skips


def decide(report, registrations, operations, instances=()):
    """Count the skips in ``report`` and return the candidates to try, at most ``report["cap"]``."""
    candidates, skips = select(registrations, operations, instances)
    for reason, _ in skips:
        _count(report, "skipped", reason)
    wanted = candidates[: report["cap"]]
    _count(report, "skipped", "cap_reached", len(candidates) - len(wanted))
    return wanted


def run(client, wanted, report, has_time, deadline=None):
    """Re-read and delete each wanted registration, counting the outcome of every one.

    ``has_time`` is asked before each request; once it answers no, this
    registration and every one after it are skipped as ``deferred``; so is the
    registration whose request the wall clock ``deadline`` cut off. A token that
    is missing or malformed stops the step the same way, because it fails every
    registration alike. Nothing is retried within the pass.
    """
    for index, registration in enumerate(wanted):
        kind, reason = _attempt(client, registration, has_time, deadline)
        _count(report, kind, reason)
        if reason in _STOPS:
            _count(report, "skipped", reason, len(wanted) - index - 1)
            if reason == "deferred":
                defer(report)
            return


def _attempt(client, registration, has_time, deadline):
    if not has_time():
        return "skipped", "deferred"
    try:
        current = client.read(registration.id, deadline=deadline)
    except DeadlineRefusal:
        return "skipped", "deferred"
    except ObservationRefusal as refusal:
        return _refused(refusal)
    if current is None:
        # 404: the registration is already gone.
        return "deleted", None
    if (current.id, current.name, current.ephemeral) != (registration.id, registration.name, True):
        return "skipped", "changed"
    if current.status != "offline":
        return "skipped", "not_offline"
    if not has_time():
        return "skipped", "deferred"
    try:
        client.delete(registration.id, deadline=deadline)
    except DeadlineRefusal:
        return "skipped", "deferred"
    except ObservationRefusal as refusal:
        return _refused(refusal)
    return "deleted", None


def _refused(refusal):
    """Classify a refused request from its stable code and status only, never from its text."""
    reason = refusal.reason
    if reason in _SKIPPED:
        return "skipped", _SKIPPED[reason]
    if reason == "FORGEJO_UNEXPECTED_STATUS" and _HTTP_STATUS.fullmatch(refusal.detail or ""):
        return "failed", "http_" + refusal.detail[len("HTTP "):]
    return "failed", reason.lower()


def _count(report, kind, reason=None, times=1):
    if not times:
        return
    report[kind] += times
    if reason is not None:
        report["reasons"][reason] = report["reasons"].get(reason, 0) + times
