"""The bounded controller: observe, admit, launch, reconcile and expire.

The controller is a capacity decision, not a scheduler. It never assigns jobs,
retries jobs or records a CI result. Forgejo remains the authority for work and
results; AWS remains the authority for instances. Every mutating path requires
an explicit apply call and a writable ledger.

Placement is an ordered list of availability-zone candidates. Admission prices
every candidate and selects the first eligible one; a candidate above the price
ceiling is skipped rather than fatal. Demand drives a bounded fleet: each
admitted worker gets its own operation, reservation and client token, and the
batch is capped by the configured limit and the remaining allowance. Only a
definite, capacity-related provider rejection may advance the same operation to
the next candidate, in order, because that rejection proves no instance was
created.

A launch intent is durable before the cloud request. While an intent has no
confirmed instance, apply resumes that same frozen request and client token
instead of allocating a replacement; EC2 idempotency makes the retry safe and
the 24-hour client-token validity bounds how long that is attempted. An intent
more than fifteen minutes old is refused instead of sent: its frozen expiry tag
counts from the admission of its batch, so a late worker could outlive the tag
and be reaped mid-job. The bound caps the intent's age since its row was
written, not the lifetime that the tag loses.
"""

import hashlib
import json
import math
import os
import time
import uuid
from dataclasses import dataclass, replace

from .aws import (
    DEPLOYMENT_TAG,
    EXPIRES_TAG,
    MANAGED_TAG,
    MAX_REQUEST_IDS,
    OPERATION_TAG,
    Aws,
    SpotQuote,
    Template,
    is_capacity_failure,
)
from .config import QUEUE_SEEN_FILE, ZoneCandidate
from .cost import CostModel
from .credit import evidence as credit_evidence
from .errors import ConfigRefusal, DeadlineRefusal, PASS_DEADLINE_EXCEEDED, ProviderRefusal, Refusal, StateRefusal
from .export import _read_event_file, _refuse_constant, _refuse_repeated_member, _write_atomic, default_record_path
from .forge import observer_for
from .launch_evidence import read_launch_evidence
from .ledger import Ledger, current_window
from .money import format_money
from .pause import read_pause

WRITER_TOPOLOGY = "one deployment, one controller host, one durable ledger, one writer"

#: Ordered phases of one apply pass. A pass deadline that reaches a phase
#: defers that phase because it did not complete, and every phase after it.
PHASE_INVENTORY = "inventory"
PHASE_RECONCILE = "reconcile"
PHASE_RESUME = "resume"
PHASE_EXPIRE = "expire"
PHASE_OBSERVE = "observe"
PHASE_ADMISSION = "admission"
PHASE_LAUNCH = "launch"
PASS_PHASES = (
    PHASE_INVENTORY,
    PHASE_RECONCILE,
    PHASE_RESUME,
    PHASE_EXPIRE,
    PHASE_OBSERVE,
    PHASE_ADMISSION,
    PHASE_LAUNCH,
)

#: Stable refusal reason for durable state that belongs to another scope.
SCOPE_CHANGED = "SCOPE_CHANGED"

#: EC2 documents a client token as valid for 24 hours. Beyond that a retry is
#: no longer idempotent, so the unresolved intent blocks and needs an operator.
CLIENT_TOKEN_MAX_AGE_SECONDS = 24 * 60 * 60

#: The expiry tag is computed once, when a batch is admitted, and every row of
#: the batch freezes it, but the worker arms its own lifetime when it boots. A
#: send long after the row was written leaves a tag that ends before the
#: worker's own deadline, so the reaper could terminate the worker mid-job
#: (#222). The tag cannot be recomputed under the same client token, so an older
#: unresolved intent blocks and needs an operator. The limit caps the intent's
#: age, counted from the row's ``created_at``. It does not cap the lifetime that
#: the tag loses: that is the age, plus the time from the batch's expiry basis to
#: the row's write, plus the worker's boot time.
MAX_RESUME_AGE_SECONDS = 900

#: EC2 retains a terminated instance record for roughly an hour. Absence from a
#: by-id read inside that window is not proof of termination; the operation
#: stays outstanding until the record could have disappeared.
INSTANCE_RETENTION_SECONDS = 60 * 60

#: No send can start once an intent's own lifetime has elapsed. This much later the
#: last send has also timed out and the AWS inventory shows what it created. It is
#: also more than the host's clock can differ from the one that stamps a Spot
#: request, because AWS rejects a signature that is further off.
CLOSE_WAIT_SECONDS = 15 * 60

#: Only a worker that is booting or running can still claim a waiting job. An
#: operation in any other state covers none, although it can still hold a slot.
COVERING_STATES = ("starting", "running")

#: When the controller first saw each waiting job, beside the ledger: the record of the
#: ``controller.min_queue_wait_seconds`` hold (``Controller._queue_wait``).
QUEUE_SEEN_VERSION = 1
MAX_QUEUE_SEEN_BYTES = 16 * 1024 * 1024

COST_SCOPE_NOTE = (
    "Tracked cost estimates compute at the Spot price taken when the launch was accepted, plus the "
    "hourly incidental rate recorded when the operation was admitted; the forward commitment prices "
    "unlived time at the highest of the configured maximum Spot price, the admitted request's frozen "
    "MaxPrice and the accepted price, and bills the provider's 60-second minimum once. The estimate "
    "does not bound EBS, data transfer, log delivery, surplus CPU credits, billing increments beyond "
    "the 60-second minimum, failed cleanup or price movement, and it is not a guaranteed cap on the "
    "AWS bill."
)


def _sha256(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _frozen_deployment(operation):
    """The deployment recorded in an operation's frozen launch request.

    The frozen request is the immutable record, so a deployment rename is
    detected without another ledger column. ``None`` means the row carries no
    readable deployment tag: ``_request`` never writes one, so the row is
    unbound rather than evidence of another deployment.
    """
    try:
        tags = operation.request()["TagSpecifications"][0]["Tags"]
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    if not isinstance(tags, list):
        return None
    for tag in tags:
        if isinstance(tag, dict) and tag.get("Key") == DEPLOYMENT_TAG:
            value = tag.get("Value")
            if isinstance(value, str) and value:
                return value
    return None


def _read_queue_seen(path):
    """The stored first-seen times, or ``None`` when the file is missing, unreadable or invalid.

    One bad entry makes the whole file invalid: the caller then treats every job as just seen, which
    can only delay a launch.
    """
    try:
        content = _read_event_file(path, MAX_QUEUE_SEEN_BYTES)
        if content is None:
            return None
        record = json.loads(
            content,
            parse_constant=_refuse_constant,
            object_pairs_hook=_refuse_repeated_member,
        )
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] != QUEUE_SEEN_VERSION:
        return None
    seen = record.get("seen")
    if not isinstance(seen, dict) or any(type(value) is not int or value < 0 for value in seen.values()):
        return None
    return seen


@dataclass(frozen=True)
class CandidatePlan:
    """One ordered placement pool and the evidence gathered for it.

    A pool is one configured zone and one configured instance type. When no type
    list is configured the pool is the launch template's own type, so the
    original single-type form keeps one plan per candidate.
    """

    candidate: ZoneCandidate
    instance_type: str
    template: Template
    quote: SpotQuote | None
    reason: str | None
    #: The provider's answer when the price read of this pool failed.
    refusal: dict | None = None

    @property
    def eligible(self):
        return self.reason is None

    @property
    def label(self):
        """The pool identity used in attempt records and fallback detail."""
        return f"{self.candidate.availability_zone}/{self.instance_type}"

    def as_dict(self):
        data = {
            "zone": self.candidate.availability_zone,
            "instance_type": self.instance_type,
            "subnet_id": self.candidate.subnet_id,
            "launch_template_version": self.candidate.launch_template_version,
            "status": "eligible" if self.eligible else "skipped",
            "price": self.quote.as_dict() if self.quote is not None else None,
            # CPU-credit evidence only: the launch request never sets a credit
            # mode, because the operator's launch template owns that choice.
            "credit": credit_evidence(self.instance_type, self.template.credit_specification),
        }
        if self.reason is not None:
            data["reason"] = self.reason
        if self.refusal is not None:
            data["refusal"] = self.refusal
        return data


class Controller:
    def __init__(self, config, *, observer=None, aws=None, ledger=None, clock=time.time):
        self.config = config
        self.clock = clock
        self.observer = observer or observer_for(config)
        self.aws = aws or Aws(config, clock=clock)
        self.ledger = ledger or Ledger(config.state.database, clock=clock)
        self.cost = CostModel.from_config(config)

    # -- operation ------------------------------------------------------
    def plan(self):
        """Report the decision that an apply would take, without mutating."""
        try:
            return self._plan()
        finally:
            self.ledger.close()

    def _plan(self):
        self._require_record_apart_from_ledger()
        result = self._base("plan")
        result["inventory_note"] = (
            "apply reconciles the cloud inventory; plan reads no instance inventory and does not resume or reconcile"
        )
        pause = self._pause(result)
        state = self._read_state()
        result["state"] = state
        if state.get("invalid"):
            result["refusal"] = {"reason": state["invalid"]}
            result["decision"] = "refused"
            return result
        slot = self._slot_from_state(state)
        operations = self.ledger.nonterminal_operations() if self.ledger.available else ()
        if any(
            operation.region != self.config.aws.region
            or self._deployment_changed(operation) is not None
            for operation in operations
        ):
            result["refusal"] = {"reason": SCOPE_CHANGED}
            result["decision"] = "refused"
            return result
        result["slot"] = slot
        observation = self._observe_or_refuse(result)
        if observation is None:
            result["decision"] = "refused"
            return result
        result["observation"] = observation.as_dict()
        aged_at = self.clock() if self.config.controller.min_queue_wait_seconds else None  # see ``apply``
        held = self._queue_wait(observation, result, aged_at, record=False)
        decision, _ = self._decide(observation, slot, None, aged_at, held=held, pause=pause)
        result.update(decision)
        if result["decision"] == "launch_ready":
            result["decision"] = "would_launch"
        return result

    def apply(self):
        """Take one bounded admission and launch decision."""
        result = self._base("apply")
        self.config.require_live_contract()
        # Before the writer lock and the ledger: an intent recorded or resent under another lifetime would carry an
        # expiry that the worker's own timers do not keep (#138).
        self.config.require_worker_lifetime()
        self._require_record_apart_from_ledger()
        deadline = self.clock() + self.config.controller.pass_deadline_seconds
        # The writer lock precedes the connect: an earlier-schema file is copied
        # and upgraded by that connect, and that mutation may not race a second
        # writer.
        self.ledger.acquire_writer()
        try:
            self.ledger.connect(create=True, backfill=self._backfill())
            result = self._apply_pass(result, deadline)
            self._record_apply_pass(result)
            return result
        finally:
            self.ledger.close()

    def _apply_pass(self, result, deadline):
        """Run one pass on the open ledger and return ``result`` with its outcome."""
        pause = self._pause(result)
        if self._deadline_reached(deadline):
            return self._deferred(result, PHASE_INVENTORY)
        account = self.aws.account_id()
        try:
            instances = self.aws.owned_instances(self.config.deployment, deadline=deadline)
        except DeadlineRefusal:
            return self._deferred(result, PHASE_INVENTORY)
        if self._deadline_reached(deadline):
            return self._deferred(result, PHASE_RECONCILE)
        try:
            with self.ledger.transaction():
                slot, discrepancies = self._reconcile(instances, account, deadline=deadline)
        except DeadlineRefusal:
            return self._deferred(result, PHASE_RECONCILE)
        if discrepancies:
            slot["discrepancies"] = discrepancies
        result["slot"] = slot
        if discrepancies and self._deadline_reached(deadline):
            # The reconciliation produced evidence, but the pass has no
            # budget left to act on it. Report both: the pass was cut short
            # and the evidence it did establish stays in the slot.
            self._deferred(result, PHASE_RECONCILE)
            result["reasons"].append("owned_state_discrepancy")
            return result
        if discrepancies:
            result["decision"] = "refused"
            result.setdefault("reasons", []).append("owned_state_discrepancy")
            return result
        if self._deadline_reached(deadline):
            return self._deferred(result, PHASE_RESUME)
        # A resume ends the pass, so while paused it would only keep expiry from running.
        if pause is None and self._resume(slot, result):
            return result
        if self._deadline_reached(deadline):
            return self._deferred(result, PHASE_EXPIRE)
        try:
            if self._expire(slot, instances, result, deadline=deadline):
                return result
        except DeadlineRefusal:
            return self._deferred(result, PHASE_EXPIRE)
        if self._deadline_reached(deadline):
            return self._deferred(result, PHASE_OBSERVE)
        observation = self._observe_or_refuse(result)
        if observation is None:
            if self._deadline_reached(deadline):
                # The refusal arrived after the budget was spent: keep the
                # observation refusal as evidence and report the deadline.
                return self._deferred(result, PHASE_OBSERVE)
            return result
        result["observation"] = observation.as_dict()
        # Before the decision, whatever it ends in: a job first seen while the slot is busy
        # still starts its wait.
        # One reading ages the wait and the claim grace, so the write cannot move the grace boundary.
        # With the wait off there is no write and no reading here: ``_recent_launches`` reads the clock itself.
        aged_at = self.clock() if self.config.controller.min_queue_wait_seconds else None
        held = self._queue_wait(observation, result, aged_at, record=True)
        # A pause that this pass has seen holds until the pass ends: it skipped the resume, so an
        # admission after the end of the pause could replace an unresolved intent.
        pause = pause or self._pause(result)
        try:
            decision, plans = self._decide(
                observation, slot, account, aged_at, deadline=deadline, held=held, pause=pause
            )
        except DeadlineRefusal:
            return self._deferred(result, PHASE_ADMISSION)
        # Every earlier mutating phase returns on its own action and the
        # launch is still ahead, so no provider mutation has run in this
        # pass. A refusal decided by evidence read after the deadline
        # therefore reports the deadline instead of a decision the pass
        # had no budget left to complete.
        if decision["decision"] != "launch_ready":
            if self._deadline_reached(deadline):
                return self._deferred(result, PHASE_ADMISSION)
            result.update(decision)
            result["decision"] = decision["decision"]
            self._fleet_evidence(observation, result, deadline=deadline)
            return result
        result.update(decision)
        launched = self._launch(result, decision, plans, account, deadline)
        self._fleet_evidence(observation, launched, deadline=deadline)
        return launched

    def _record_apply_pass(self, result):
        """Keep the outcome of a finished pass for ``export``; a failed write changes no decision."""
        reasons = result.get("reasons")
        reason = reasons[0] if reasons else result.get("refusal", {}).get("reason")
        unmet = None  # no admission decision in this pass
        if "demand" in result:
            launched = sum(launch["decision"] == "launched" for launch in result.get("launches", ()))
            unmet = max(0, result["demand"] - result["recent_launches"] - launched)
        try:
            self.ledger.record_apply_pass(
                finished_at=self.clock(), decision=result["decision"], reason=reason, unmet_demand=unmet
            )
        except StateRefusal as refusal:
            result["pass_record_refusal"] = refusal.as_dict()

    def status(self):
        """Report known state and every evidence gap without mutating anything."""
        try:
            return self._status()
        finally:
            self.ledger.close()

    def _status(self):
        result = self._base("status")
        state = self._read_state()
        result["state"] = state
        result["slot"] = self._slot_from_state(state)
        result["fleet"] = self._latest_fleet()
        window_start = current_window(self.clock(), self.config.budget.window_seconds)
        totals = (
            self.ledger.window_totals(window_start, self.cost, self.clock(), self.config.budget.window_seconds)
            if self.ledger.available
            else {"spend": 0, "committed": 0}
        )
        launches = (
            self.ledger.window_launches(window_start, self.config.budget.window_seconds)
            if self.ledger.available
            else 0
        )
        result["controller"] = {"max_instances": self.config.controller.max_instances}
        result["budget"] = {
            "window_start": window_start,
            "window_seconds": self.config.budget.window_seconds,
            "allowance": format_money(self.config.budget.allowance),
            "spend": format_money(totals["spend"]),
            "committed": format_money(totals["committed"]),
            "remaining": format_money(self.config.budget.allowance - totals["committed"]),
            "launches": launches,
            "busy_instances": result["slot"]["instances"],
            "hourly_ceiling": format_money(self.config.hourly_ceiling),
        }
        if "invalid" in state:
            # An unreadable ledger proves no usage: null, never zero.
            result["budget"].update(dict.fromkeys(("spend", "committed", "remaining", "launches", "busy_instances")))
            result["slot"].update(busy=None, instances=None)
        try:
            instances = self.aws.owned_instances(self.config.deployment)
        except Refusal as refusal:
            result["cloud"] = {"available": False, "refusal": refusal.as_dict()}
        else:
            result["cloud"] = {
                "available": True,
                "instances": [instance.as_dict() for instance in instances],
            }
            discrepancies, ignored = self._discrepancies(state.get("operations", []), instances)
            result["slot"]["discrepancies"] = discrepancies
            if ignored:
                result["slot"]["ignored_discrepancies"] = ignored
            result["runner_readiness"] = {
                "known": False,
                "detail": "an EC2 running state is not proof of runner registration or readiness",
            }
        result["decision"] = "reported"
        return result

    def reap(self, apply=False):
        """Select expired owned instances without Forgejo or the scaling ledger.

        ``planned`` is a dry run. With ``apply``, ``termination_requested`` is a
        clean pass that sent a request, ``nothing_to_terminate`` a clean pass
        that had none to send -- including a verified empty inventory --
        ``cleanup_degraded`` when at least one owned resource was refused, and
        ``cleanup_failed`` when the provider refused the termination call. A refusal never
        authorises termination; only an expired, well-formed ownership record
        does, and a mixed inventory still terminates the proven targets.

        The top-level ``cleanup`` block is built from the same single
        ``owned_instances`` read as the rest of the result: ``inventory_verified``
        (true only when that read completed), ``attempted_at``/``completed_at``
        (Unix epoch seconds from this host's clock), ``observed``, ``skipped``
        (already shutting-down or terminated), ``terminated``, ``terminating``,
        ``expired``, ``requested``, ``refused``, ``denied`` and ``unresolved``.
        ``requested`` counts the identifiers sent to the provider and
        ``terminated`` only a terminal state read back from this same inventory,
        so a requested instance is never counted as a confirmed removal. A
        ``cleanup`` block with ``inventory_verified: true`` and zero counts
        proves only that one complete inventory read returned no owned records;
        it is not a zero AWS bill and not proof that an earlier request reached
        termination. An absent or stale heartbeat proves nothing at all:
        journald rotation, a down host and a timer that was never installed all
        look the same.
        """
        result = self._base("reap")
        result["apply"] = bool(apply)
        attempted_at = now = self.clock()
        instances = self.aws.owned_instances(self.config.deployment)
        expired, refused = [], []
        terminating = terminated = 0
        for instance in instances:
            if instance.state in ("shutting-down", "terminated"):
                if instance.state == "terminated":
                    terminated += 1
                else:
                    terminating += 1
                continue
            operation = instance.tags.get(OPERATION_TAG)
            if not isinstance(operation, str) or not operation or operation == "pending":
                refused.append({"instance_id": instance.instance_id, "reason": "OPERATION_TAG_INVALID"})
                continue
            expiry = _expiry(instance)
            if expiry is None:
                refused.append({"instance_id": instance.instance_id, "reason": "EXPIRY_TAG_INVALID"})
                continue
            if expiry <= now:
                expired.append(instance.as_dict())
        result["expired"] = expired
        result["refused_resources"] = refused
        cleanup = {
            "inventory_verified": True,
            "attempted_at": attempted_at,
            "completed_at": None,
            "observed": len(instances),
            "skipped": terminating + terminated,
            "terminated": terminated,
            "terminating": terminating,
            "expired": len(expired),
            "requested": 0,
            "refused": len(refused),
            "denied": 0,
            "unresolved": len(expired) + len(refused) + terminating,
        }
        result["cleanup"] = cleanup
        if not apply:
            result["decision"] = "planned"
            result["termination_requested"] = []
            cleanup["completed_at"] = self.clock()
            return result
        # One request for each run, so its answer covers all of it; the next run takes the rest.
        identifiers = [item["instance_id"] for item in expired[:MAX_REQUEST_IDS]]
        result["termination_requested"] = identifiers
        cleanup["requested"] = len(identifiers)
        if identifiers:
            try:
                self.aws.terminate(identifiers)
            except ProviderRefusal as refusal:
                cleanup["denied"] = len(identifiers)
                cleanup["completed_at"] = self.clock()
                result["decision"] = "cleanup_failed"
                result["refusal"] = refusal.as_dict()
                return result
        cleanup["completed_at"] = self.clock()
        if refused:
            result["decision"] = "cleanup_degraded"
        else:
            result["decision"] = "termination_requested" if identifiers else "nothing_to_terminate"
        if identifiers:
            result["confirmation"] = (
                "a termination request is not confirmed removal; re-run status or reap to observe terminal state"
            )
        return result

    def close_intent(self, operation_id, apply=False):
        """Close one unresolved launch once the provider shows that it left nothing.

        The row stays as the record: an instance that carries its tag later is still
        found, blocks launches and is terminated on its expiry tag. Without ``apply``
        this is a dry run.
        """
        result = self._base("close-intent")
        result["operation"] = operation_id
        result["apply"] = bool(apply)
        try:
            if apply:
                # Before the reads: no other writer may send this intent after them.
                self.ledger.acquire_writer()
            self.ledger.connect(create=False, read_only=not apply, backfill=self._backfill())
            operation = self.ledger.operation(operation_id)
            reason = self._close_refusal(operation, result)
            if reason is not None:
                result["decision"] = "refused"
                result["reasons"] = [reason]
                return result
            if apply:
                with self.ledger.transaction():
                    self._settle_unretained(operation)
                    self.ledger.set_state(operation_id, "terminal", detail="closed_no_instance")
            result["decision"] = "closed" if apply else "would_close"
            return result
        finally:
            self.ledger.close()

    def _close_refusal(self, operation, result):
        """The reason that the evidence does not allow a close, or ``None``."""
        if operation is None:
            return "operation_not_found"
        if operation.state not in ("intent", "uncertain") or operation.instance_id is not None:
            return "operation_not_unresolved"
        if (
            operation.region != self.config.aws.region
            or operation.account != self.aws.account_id()
            or self._deployment_changed(operation) is not None
        ):
            return SCOPE_CHANGED
        result["closable_at"] = operation.expires_at + CLOSE_WAIT_SECONDS
        if self.clock() < result["closable_at"]:
            return "close_too_early"
        # Before the instance reads: a request that is fulfilled in between then
        # shows as an instance instead of falling between the two.
        requests = self.aws.open_spot_requests(operation.created_at - CLOSE_WAIT_SECONDS)
        if requests:
            result["open_spot_requests"] = requests
            return "spot_request_open"
        instances = self.aws.instances_by_token(operation.client_token)
        instances += [
            instance
            for instance in self.aws.owned_instances(self.config.deployment)
            if instance.tags.get(OPERATION_TAG) == operation.id
        ]
        if instances:
            result["instances"] = sorted({instance.instance_id for instance in instances})
            return "instance_found"
        return None

    # -- internals ------------------------------------------------------
    def _backfill(self):
        """The configured cost inputs that an upgrade of an earlier ledger records."""
        return (
            self.config.aws.max_spot_price,
            self.config.budget.incidental_per_hour,
            self.config.budget.non_compute_allowance,
        )

    def _base(self, command):
        return {
            "command": command,
            "deployment": self.config.deployment,
            "region": self.config.aws.region,
            "writer_topology": WRITER_TOPOLOGY,
            "cost_scope": COST_SCOPE_NOTE,
        }

    def _pause(self, result):
        """Read the operator pause, and report the one in force in ``result``."""
        pause = read_pause(self.clock)
        if pause is not None:
            result["pause"] = pause.as_dict()
        return pause

    def _deadline_reached(self, deadline):
        return deadline is not None and self.clock() >= deadline

    def _check_deadline(self, deadline, phase):
        if self._deadline_reached(deadline):
            raise DeadlineRefusal(phase)

    def _deferred(self, result, phase):
        """Report an incomplete pass from ``phase`` onward, without mutating."""
        result["decision"] = "refused"
        result["reasons"] = [PASS_DEADLINE_EXCEEDED]
        result["phases_deferred"] = list(PASS_PHASES[PASS_PHASES.index(phase):])
        return result

    def _read_state(self):
        """The whole ledger, for the report of ``plan`` and ``status``; a timed pass never calls it."""
        if not self.config.state.database.exists():
            return {"available": False, "absent": True}
        try:
            self.ledger.connect(create=False, read_only=True)
        except StateRefusal as refusal:
            return {"available": False, "invalid": refusal.reason}
        if not self.ledger.available:
            return {"available": False, "operations": []}
        return {
            "available": True,
            "path": str(self.config.state.database),
            "operations": [operation.as_dict() for operation in self.ledger.operations()],
        }

    def _slot_from_state(self, state):
        operations = state.get("operations", [])
        busy = [operation for operation in operations if operation["state"] not in ("terminal", "failed")]
        return {
            "busy": bool(busy),
            "instances": len(busy),
            "limit": self.config.controller.max_instances,
            "operations": busy,
            "discrepancies": [],
        }

    def _deployment_changed(self, operation):
        """The recorded deployment when it conflicts with the configured one."""
        recorded = _frozen_deployment(operation)
        if recorded is None or recorded == self.config.deployment:
            return None
        return recorded

    def _recorded_operations(self, operation_ids, account=None):
        """Map each named ledger operation of this scope to its instance identifier, or ``None``.

        The launch evidence reader counts a worker only when this map holds its
        operation. A row whose frozen request names another deployment is the
        history that a rename leaves behind: its workers are no evidence for the
        deployment that replaced it, so the map leaves it out. A row with no
        readable deployment tag is not evidence of another deployment
        (``_deployment_changed``), so it stays. A row of another Region, or of an
        account other than ``account``, is the history that a move leaves behind
        and is left out as well. ``apply`` passes the account that its pass resolved.
        It holds the writer lock, and nothing between its reconciliation and its
        decision changes a row. ``plan`` knows no account and compares the Region
        only.
        """
        if not self.ledger.available:
            return {}
        recorded = {}
        for operation in filter(None, map(self.ledger.operation, operation_ids)):
            if operation.region != self.config.aws.region or account not in (None, operation.account):
                continue
            try:
                changed = self._deployment_changed(operation)
            except RecursionError:
                # No other step decodes every terminal row. A request nested past the
                # decoder's limit is unbound here, as one with no readable tag is.
                changed = None
            if changed is None:
                recorded[operation.id] = operation.instance_id
        return recorded

    def _observe_or_refuse(self, result):
        try:
            return self.observer.observe()
        except Refusal as refusal:
            result["refusal"] = refusal.as_dict()
            result["decision"] = "refused"
            return None

    def _fleet_evidence(self, observation, result, *, deadline=None):
        """Record one bounded registration snapshot as auxiliary evidence.

        The snapshot answers "how many ephemeral runners are registered against
        how many running attempts" and nothing else: it does not link a runner
        to a job, does not claim an assignment and never changes admission. It
        runs after the decision and, when the pass launches, after the launch,
        so a slow or refused read cannot consume the admission budget. A read or
        a write failure is reported in the result and does not refuse the pass.
        """
        if deadline is not None and deadline - self.clock() < self.config.forge_timeout_seconds:
            result["fleet"] = {"available": False, "refusal": {"reason": PASS_DEADLINE_EXCEEDED}}
            return
        try:
            runners = self.observer.runners()
        except Refusal as refusal:
            result["fleet"] = {"available": False, "refusal": refusal.as_dict()}
            return
        running = observation.running
        data = {
            "available": True,
            "contract": runners.contract,
            "running_attempts": running,
            "active_registrations": runners.ephemeral_active,
            "offline_registrations": runners.ephemeral_offline,
            "idle_registrations": max(0, runners.ephemeral_active - running),
        }
        if runners.ephemeral_active < running:
            data["note"] = "more running attempts than active registrations; the two reads are not atomic"
        result["fleet"] = data
        try:
            self.ledger.record_fleet_observation(
                observed_at=self.clock(),
                contract=runners.contract,
                running_attempts=running,
                active_registrations=runners.ephemeral_active,
                offline_registrations=runners.ephemeral_offline,
            )
        except StateRefusal as refusal:
            data["persisted"] = False
            data["persist_refusal"] = refusal.as_dict()
        else:
            data["persisted"] = True

    def _latest_fleet(self):
        if not self.ledger.available:
            return {"available": False}
        try:
            latest = self.ledger.latest_fleet_observation()
        except StateRefusal as refusal:
            return {"available": False, "refusal": refusal.as_dict()}
        if latest is None:
            return {"available": False}
        return {"available": True, **latest}

    def _templates(self, decision, *, deadline=None):
        """Read each distinct configured template version once."""
        templates = {}
        for candidate in self.config.aws.zones:
            version = candidate.launch_template_version
            if version in templates:
                continue
            self._check_deadline(deadline, PHASE_ADMISSION)
            try:
                templates[version] = self.aws.template(self.config.aws.launch_template_name, version)
            except DeadlineRefusal:
                raise
            except Refusal as refusal:
                decision["template_error"] = refusal.as_dict()
                return None
        return templates

    def _candidate_plans(self, templates, *, deadline=None):
        """Price every pool in order, before any time-sensitive check.

        The order is type-major: every configured type keeps its configured
        priority, and within one type the configured zone order is the fallback
        order. A candidate's own template prerequisites are evaluated once and
        repeated for each type, so a pool is reported with the reason it cannot
        be used instead of being silently dropped.
        """
        candidates = []
        for candidate in self.config.aws.zones:
            template = templates[candidate.launch_template_version]
            reason = None
            if not template.has_user_data:
                reason = "template_bootstrap_missing"
            elif template.placement_zone is not None and template.placement_zone != candidate.availability_zone:
                reason = "template_placement_mismatch"
            candidates.append((candidate, template, reason))
        plans = []
        for configured_type in self.config.aws.instance_types or (None,):
            for candidate, template, reason in candidates:
                instance_type = configured_type or template.instance_type
                if reason is not None:
                    plans.append(CandidatePlan(candidate, instance_type, template, None, reason))
                    continue
                self._check_deadline(deadline, PHASE_ADMISSION)
                quote = refusal = None
                try:
                    quote = self.aws.spot_quote(instance_type, candidate.availability_zone, deadline=deadline)
                except DeadlineRefusal:
                    raise
                except Refusal as error:
                    # An unclear answer (expired credentials, throttling, a
                    # timeout) can also lose a launch response, whatever the pool.
                    if error.uncertain:
                        raise
                    refusal = error.as_dict()
                reason = "spot_price_unavailable" if quote is None else None
                plans.append(CandidatePlan(candidate, instance_type, template, quote, reason, refusal))
        return plans

    def _prefer_cheaper(self, plans, decision):
        """Move the pools of a clearly cheaper listed type to the front.

        The price of a type is the lowest one among its eligible pools, and the
        reference is the first listed type that has one. A move is named in
        ``decision``; every other pool keeps its place.
        """
        percent = self.config.aws.prefer_cheaper_by_percent
        if not percent:
            return plans
        lowest = {}
        for name in self.config.aws.instance_types:
            prices = [plan.quote.price_micros for plan in plans if plan.eligible and plan.instance_type == name]
            if prices:
                lowest[name] = min(prices)
        priced = list(lowest)
        cheaper = [name for name in priced[1:] if lowest[name] * 100 <= lowest[priced[0]] * (100 - percent)]
        if not cheaper:
            return plans
        moved = min(cheaper, key=lowest.get)
        decision["price_preference"] = {
            "instance_type": moved,
            "price": format_money(lowest[moved]),
            "reference_instance_type": priced[0],
            "reference_price": format_money(lowest[priced[0]]),
        }
        return sorted(plans, key=lambda plan: plan.instance_type != moved)

    def _recent_launches(self, slot, aged_at):
        """Count the launches that each still cover one waiting job.

        A launch is recent while its operation is booting or running and was
        created less than the claim grace ago. The age is the ledger's own
        creation time against the controller clock (``aged_at``, the pass's one
        reading, when the wait is set), so a restart neither
        forgets a launch nor extends its grace.
        """
        now = self.clock() if aged_at is None else aged_at
        grace = self.config.controller.claim_grace_seconds
        return sum(
            1
            for operation in slot["operations"]
            if operation["state"] in COVERING_STATES and now - operation["created_at"] < grace
        )

    def _require_record_apart_from_ledger(self):
        """Refuse a ledger that is the queue-wait record (``load`` refuses its name) before anything opens."""
        ledger = self.config.state.database
        path = ledger.parent / QUEUE_SEEN_FILE
        if self.config.controller.min_queue_wait_seconds and (
            path.resolve() == ledger.resolve()
            or (os.path.exists(path) and os.path.exists(ledger) and os.path.samefile(path, ledger))  # a hard link
        ):
            raise ConfigRefusal("CONFIG_INVALID", f"state.database: resolves to the queue-wait file {QUEUE_SEEN_FILE}")

    def _queue_wait(self, observation, result, aged_at, *, record):
        """Count the waiting jobs that have not yet waited ``min_queue_wait_seconds``.

        Forgejo gives a job no queued-at time, so the controller keeps the time of the pass that first
        saw each eligible waiting job, in ``queue-seen.json`` beside the ledger:
        ``{"version": 1, "seen": {"<job id>:<attempt>": <epoch seconds>}}``. Only ``apply`` writes it
        (``record``), under the ledger's writer lock. It keeps the jobs that still wait, starts a new
        job at the current time and drops the rest, and writes only when that changes the file.
        ``plan`` reads the file and never writes it, so a job that it has not met is just seen. A
        missing, unreadable or invalid file counts as empty and the result reports
        ``queue_seen_reset``; that can only delay a launch. A stored time after the clock (the clock
        stepped back) counts as now, so a hold never outlasts the setting. A file that cannot be
        written refuses the pass, because the next pass would otherwise see every job as new and
        never launch. With the setting at zero the file is neither read nor written.
        """
        wait = self.config.controller.min_queue_wait_seconds
        if wait == 0:
            return 0
        # A new first sight is stored rounded up and aged rounded down, so no job waits less than ``wait``.
        now = math.ceil(aged_at)
        path = self.config.state.database.parent / QUEUE_SEEN_FILE
        stored = _read_queue_seen(path)
        if stored is None:
            result["queue_seen_reset"] = True
        previous = stored or {}
        keys = [f"{attempt.job_id}:{attempt.attempt}" for attempt in observation.attempts]
        seen = {key: min(previous.get(key, now), now) for key in keys}
        if record and (stored is None or seen != previous):
            try:
                _write_atomic(path, json.dumps({"version": QUEUE_SEEN_VERSION, "seen": seen}, sort_keys=True) + "\n")
            except OSError as error:
                raise StateRefusal("QUEUE_SEEN_UNWRITABLE", type(error).__name__) from None
        return sum(1 for key in keys if math.floor(aged_at) - seen[key] < wait)

    def _decide(self, observation, slot, account, aged_at, *, deadline=None, held=0, pause=None):
        """Return the decision block and the ordered candidate plans behind it.

        ``account`` is the resolved account, or ``None`` when the command knows
        none; it scopes the launch evidence (``_recorded_operations``).
        ``held`` is how many of the waiting jobs the queue-wait hold keeps back
        (``_queue_wait``); ``demand`` counts the rest.
        ``aged_at`` is the one clock reading that the hold and the claim grace age by; with the wait off it is
        ``None`` and ``_recent_launches`` reads the clock.
        ``pause`` is the operator pause that the pass has read, or ``None``.
        """
        self._check_deadline(deadline, PHASE_ADMISSION)
        reasons, notes = [], []
        limit = slot["limit"]
        instances = slot["instances"]
        free = limit - instances
        recent = self._recent_launches(slot, aged_at)
        demand = observation.demand - held
        decision = {
            "reasons": reasons,
            "notes": notes,
            "demand": demand,
            "recent_launches": recent,
            "free_instances": free,
            "launch_count": 0,
        }
        wait = self.config.controller.min_queue_wait_seconds
        if wait:
            decision["queue_wait_seconds"] = wait
            decision["queue_wait_held"] = held
        if instances > limit:
            # Lowering the limit never evicts a worker. It only stops admission
            # until enough workers terminate on their own lifetime.
            notes.append("above_configured_limit")
        if slot.get("discrepancies"):
            decision["decision"] = "refused"
            reasons.append("owned_state_discrepancy")
            return decision, ()
        if pause is not None:
            decision["decision"] = "wait"
            reasons.append(pause.reason)
            return decision, ()
        if free <= 0:
            decision["decision"] = "wait"
            reasons.append("slot_busy")
            return decision, ()
        if demand == 0:
            decision["decision"] = "wait"
            reasons.append("queue_wait_not_reached" if held else "no_runnable_demand")
            return decision, ()
        # Each recent launch covers one waiting job, so only the rest is
        # requested. The slot limit, the allowance and the price checks below
        # still bound that rest.
        uncovered = max(0, demand - recent)
        if uncovered == 0:
            decision["decision"] = "wait"
            reasons.append("awaiting_claim")
            return decision, ()
        requested = min(uncovered, free)
        # A one-way brake: the record that ``export`` writes can only withhold a
        # launch. Missing, unreadable, stale or malformed evidence keeps the gate
        # open, and every check below still applies to a launch it lets through.
        # A worker counts only when the ledger holds its operation under this
        # scope (``_recorded_operations``): reconciliation ignores a terminated
        # instance that no operation names, and so does the brake.
        # The reader reads the clock itself, after it has taken the file's
        # status, so a heartbeat that ``export`` refreshes in between is not
        # judged against an older time.
        evidence = read_launch_evidence(
            default_record_path(self.config.state.database),
            self.clock,
            lambda operation_ids: self._recorded_operations(operation_ids, account),
        )
        decision["launch_evidence"] = evidence.as_dict()
        if evidence.holds:
            decision["decision"] = "refused"
            reasons.append("recent_launches_futile")
            return decision, ()
        templates = self._templates(decision, deadline=deadline)
        if templates is None:
            decision["decision"] = "refused"
            reasons.append("template_unusable")
            return decision, ()
        try:
            plans = self._candidate_plans(templates, deadline=deadline)
        except DeadlineRefusal:
            raise
        except Refusal as refusal:
            decision["decision"] = "refused"
            decision["refusal"] = refusal.as_dict()
            reasons.append("spot_price_unavailable")
            return decision, ()
        # Every quote read is synchronous and can be slow. Freshness, scope,
        # the cap, admission and the lifetime are evaluated against the clock
        # after the last read, so a slow provider cannot keep stale evidence
        # fresh or commit an already expired intent.
        now = self.clock()
        judged = []
        for plan in plans:
            if plan.reason is not None:
                judged.append(plan)
            elif now - plan.quote.observed_at > self.config.aws.price_max_age_seconds:
                judged.append(replace(plan, reason="spot_price_stale"))
            elif (
                plan.quote.availability_zone != plan.candidate.availability_zone
                or plan.quote.instance_type != plan.instance_type
            ):
                judged.append(replace(plan, reason="spot_price_wrong_scope"))
            elif plan.quote.price_micros > self.config.aws.max_spot_price:
                judged.append(replace(plan, reason="spot_price_above_cap"))
            else:
                judged.append(plan)
        plans = self._prefer_cheaper(judged, decision)
        decision["candidates"] = [plan.as_dict() for plan in plans]
        eligible = [plan for plan in plans if plan.eligible]
        if not eligible:
            decision["decision"] = "refused"
            for plan in plans:
                if plan.reason is not None and plan.reason not in reasons:
                    reasons.append(plan.reason)
            reasons.append("no_eligible_candidate")
            refusal = next((plan.refusal for plan in plans if plan.refusal is not None), None)
            if refusal is not None:
                decision["refusal"] = refusal
            return decision, plans
        window_start = current_window(now, self.config.budget.window_seconds)
        per_launch = self.cost.per_launch_micros()
        totals = (
            self.ledger.window_totals(window_start, self.cost, now, self.config.budget.window_seconds)
            if self.ledger.available
            else {"spend": 0, "committed": 0}
        )
        committed = totals["committed"]
        # A commitment above the allowance permits no launch; the count of
        # affordable worst-case workers is never negative.
        affordable = max(0, (self.config.budget.allowance - committed) // per_launch)
        launch_count = min(requested, min(affordable, free))
        decision["launch_count"] = launch_count
        decision["budget"] = {
            "window_start": window_start,
            "window_seconds": self.config.budget.window_seconds,
            "allowance": format_money(self.config.budget.allowance),
            "spend": format_money(totals["spend"]),
            "committed": format_money(committed),
            "remaining": format_money(self.config.budget.allowance - committed),
            # Kept for consumers that predate the fleet: the worst case one
            # worker costs. ``per_launch_reservation`` is the clearer name.
            "required_reservation": format_money(per_launch),
            "per_launch_reservation": format_money(per_launch),
            "launch_count": launch_count,
            "remaining_after": format_money(
                self.config.budget.allowance - committed - launch_count * per_launch
            ),
        }
        if affordable < requested:
            notes.append("budget_capped_batch")
        if launch_count == 0:
            decision["decision"] = "refused"
            reasons.append("budget_allowance_exhausted")
            return decision, plans
        selected = eligible[0]
        decision["price"] = selected.quote.as_dict() | {"cap": format_money(self.config.aws.max_spot_price)}
        decision["selected"] = selected.as_dict()
        decision["template"] = selected.template.as_dict()
        decision["decision"] = "launch_ready"
        decision["reservation_micros"] = per_launch
        decision["window_start"] = window_start
        decision["expires_at"] = now + self.config.aws.max_lifetime_seconds
        return decision, plans

    def _request(self, plan, expires_at, operation_id):
        """Build the one launch request for a pool."""
        request = {
            "LaunchTemplate": {
                "LaunchTemplateId": plan.template.template_id,
                "Version": str(plan.template.version),
            },
            # The pool's type is sent explicitly even when it equals the
            # template's own value: one code path, and the frozen request says
            # exactly which pool was requested.
            "InstanceType": plan.instance_type,
            "Placement": {"AvailabilityZone": plan.candidate.availability_zone},
            "InstanceMarketOptions": {
                "MarketType": "spot",
                "SpotOptions": {
                    "MaxPrice": format_money(self.config.aws.max_spot_price),
                    "SpotInstanceType": "one-time",
                    "InstanceInterruptionBehavior": "terminate",
                },
            },
            "MinCount": 1,
            "MaxCount": 1,
            "InstanceInitiatedShutdownBehavior": "terminate",
            "ClientToken": "ci-burst-" + uuid.uuid4().hex,
            "TagSpecifications": [
                {
                    "ResourceType": "instance",
                    "Tags": [
                        {"Key": MANAGED_TAG, "Value": "true"},
                        {"Key": DEPLOYMENT_TAG, "Value": self.config.deployment},
                        {"Key": OPERATION_TAG, "Value": operation_id},
                        {"Key": EXPIRES_TAG, "Value": str(int(expires_at))},
                        {"Key": "Name", "Value": f"{self.config.deployment}-spot"},
                    ],
                }
            ],
        }
        # RunInstances takes the subnet as a top-level parameter; Placement has
        # no SubnetId member. The legacy single-zone form sends none and keeps
        # the network choice in the launch template.
        if plan.candidate.subnet_id is not None:
            request["SubnetId"] = plan.candidate.subnet_id
        return request

    def _launch(self, result, decision, plans, account, deadline):
        """Launch the admitted workers, one operation and token per worker.

        The pool order is rotated cyclically by the worker index within the
        first eligible type's block, and each worker starts at the first pool
        whose quote is still fresh; earlier pools in that rotation are recorded
        as skipped. Rotating inside the preferred type keeps the batch spread
        across zones, while a later type is reached only by a definite capacity
        rejection, so the order stays the preference. A pool rejected for
        capacity leaves the list for the rest of this pass, so later workers
        rotate over the remaining pools. A worker is committed only
        before the pass deadline, which ends long before the shared expiry. The
        send itself never takes the deadline: once a request may have been
        accepted, the uncertain reconciliation path owns the outcome. A launch
        that does not end accepted stops the rest of the batch; the workers
        already launched stay in place.
        """
        eligible = [plan for plan in plans if plan.eligible]
        launches = []
        result["launches"] = launches
        for index in range(decision["launch_count"]):
            if self._deadline_reached(deadline):
                self._deferred(result, PHASE_LAUNCH)
                if launches:
                    result["decision"] = "launched"
                return result
            preferred = eligible[0].instance_type
            block = 0
            while block < len(eligible) and eligible[block].instance_type == preferred:
                block += 1
            # A configured type list makes the first block the preferred type, so
            # rotation stays inside it and the later blocks remain fallbacks.
            # Without a list each candidate's type comes from its own template
            # version, which is not a preference order: rotate the whole list.
            width = block if self.config.aws.instance_types else len(eligible)
            start = index % width
            rotated = eligible[start:width] + eligible[:start] + eligible[width:]
            # With a configured list only the preferred block may supply the
            # starting pool: a worker must never begin on a fallback type
            # without a capacity rejection. The later blocks stay in ``order``
            # so such a rejection can still reach them.
            search = rotated[:width] if self.config.aws.instance_types else rotated
            position, skipped = self._first_fresh(search)
            if position is None:
                # No remaining worker can start on fresh evidence, and nothing
                # was committed for this one.
                result["decision"] = "launched" if launches else "refused"
                result.setdefault("reasons", []).append("spot_price_stale")
                result["attempts"] = skipped
                return result
            order = rotated[position:]
            selected = order[0]
            operation_id = uuid.uuid4().hex
            request = self._request(selected, decision["expires_at"], operation_id)
            request_sha256 = _sha256(request)
            with self.ledger.transaction():
                operation = self.ledger.new_operation(
                    operation_id=operation_id,
                    client_token=request["ClientToken"],
                    request=request,
                    request_sha256=request_sha256,
                    expires_at=decision["expires_at"],
                    reservation_micros=decision["reservation_micros"],
                    window_start=decision["window_start"],
                    region=self.config.aws.region,
                    account=account,
                    detail=request_sha256,
                    price_micros=selected.quote.price_micros,
                    admitted_incidental_per_hour_micros=self.cost.incidental_per_hour_micros,
                    admitted_buffer_micros=self.cost.buffer_micros,
                    admitted_lifetime_seconds=self.config.aws.max_lifetime_seconds,
                )
            # Intent is committed before the request, so a lost response is
            # recoverable and never a reason to allocate a second operation for
            # the same worker slot.
            attempt = {}
            self._send_candidates(operation, order, attempt, decision, deadline)
            attempts = skipped + attempt.get("attempts", [])
            accepted_zone, accepted_type = self._accepted_pool(attempts, operation)
            launches.append(
                {
                    "operation": operation.id,
                    "instance_id": attempt.get("instance_id"),
                    "zone": accepted_zone,
                    "instance_type": accepted_type,
                    "reservation": attempt.get(
                        "reservation", format_money(operation.reservation_micros)
                    ),
                    "decision": attempt.get("decision"),
                    "attempts": attempts,
                }
            )
            if index == 0:
                # Existing consumers read the first launch at the top level.
                for key in ("operation", "instance_id", "expires_at", "reservation"):
                    if key in attempt:
                        result[key] = attempt[key]
                result["attempts"] = attempts
            if attempt.get("decision") != "launched":
                decision = attempt.get("decision", "launch_failed")
                if decision == "refused" and len(launches) > 1:
                    # A refusal means nothing was mutated. This batch already
                    # launched at least one worker, so report the stop as a
                    # launch failure instead, unless only the pass deadline
                    # stopped it.
                    decision = "launched" if "phases_deferred" in attempt else "launch_failed"
                elif "pause" in attempt and len(launches) > 1:
                    decision = "launched"
                result["decision"] = decision
                for key in ("reasons", "refusal", "phases_deferred", "pause"):
                    if key in attempt:
                        result[key] = attempt[key]
                result["attempts"] = attempts
                return result
            # This worker was accepted, so at least its own pool remains.
            exhausted = {
                (item["zone"], item["instance_type"])
                for item in attempts
                if item["outcome"] == "capacity_rejected"
            }
            eligible = [
                plan
                for plan in eligible
                if (plan.candidate.availability_zone, plan.instance_type) not in exhausted
            ]
        result["decision"] = "launched"
        return result

    def _first_fresh(self, plans):
        """Return the first fresh pool's position and the skipped ones."""
        now = self.clock()
        skipped = []
        for position, plan in enumerate(plans):
            if now - plan.quote.observed_at > self.config.aws.price_max_age_seconds:
                skipped.append(
                    {
                        "zone": plan.candidate.availability_zone,
                        "instance_type": plan.instance_type,
                        "outcome": "skipped",
                        "reason": "spot_price_stale",
                    }
                )
                continue
            return position, skipped
        return None, skipped

    def _accepted_pool(self, attempts, operation):
        """The pool that accepted this worker, else its final frozen request."""
        for attempt in attempts:
            if attempt.get("outcome") == "accepted":
                return attempt["zone"], attempt["instance_type"]
        final = self.ledger.operation(operation.id) or operation
        request = final.request()
        return request["Placement"]["AvailabilityZone"], request.get("InstanceType", "")

    def _send_candidates(self, operation, plans, result, decision, deadline):
        """Attempt the ordered pools within one admission.

        Only a definite capacity rejection, which proves that no instance was
        created, advances to the next pool. The operation identity, reservation,
        expiry and admission window stay; the frozen request, its hash and its
        own idempotency token advance with the placement, so the same demand is
        never admitted twice.
        """
        attempts = []
        # The pool the previous request actually went to. A plan skipped for
        # stale evidence was never attempted, so it must not be reported as the
        # pool the fallback left.
        attempted = None
        for index, plan in enumerate(plans):
            if index:
                if self._deadline_reached(deadline):
                    # Nothing was created, so the slot is released.
                    self.ledger.fail_without_reservation(operation.id, detail=PASS_DEADLINE_EXCEEDED)
                    self._deferred(result, PHASE_LAUNCH)
                    result["operation"] = operation.id
                    result["attempts"] = attempts
                    return
                if self.clock() - plan.quote.observed_at > self.config.aws.price_max_age_seconds:
                    # The quote that made this candidate eligible in _decide
                    # has aged out while the previous attempt was running. It
                    # must not be frozen or sent; a later candidate may still
                    # carry fresh evidence.
                    attempts.append(
                        {
                            "zone": plan.candidate.availability_zone,
                            "instance_type": plan.instance_type,
                            "outcome": "skipped",
                            "reason": "spot_price_stale",
                        }
                    )
                    continue
                request = self._request(plan, decision["expires_at"], operation.id)
                with self.ledger.transaction():
                    self.ledger.advance_operation(
                        operation.id,
                        request=request,
                        request_sha256=_sha256(request),
                        client_token=request["ClientToken"],
                        detail="capacity_fallback:" + attempted.label,
                        price_micros=plan.quote.price_micros,
                    )
                operation = self.ledger.operation(operation.id)
            else:
                request = operation.request()
            attempted = plan
            outcome, refusal = self._send(operation, request, result, "launched", defer_capacity=True)
            if outcome == "accepted":
                attempts.append(
                    {
                        "zone": plan.candidate.availability_zone,
                        "instance_type": plan.instance_type,
                        "outcome": "accepted",
                    }
                )
                result["attempts"] = attempts
                return
            if outcome == "paused":
                # No request went to this pool, so it gets no attempt record.
                result["attempts"] = attempts
                return
            attempt = {
                "zone": plan.candidate.availability_zone,
                "instance_type": plan.instance_type,
                "outcome": {"capacity": "capacity_rejected", "refused": "rejected"}.get(outcome, outcome),
            }
            attempt.update(refusal.as_dict())
            attempts.append(attempt)
            if outcome != "capacity":
                result["attempts"] = attempts
                return
            if index + 1 == len(plans):
                self.ledger.fail_without_reservation(operation.id, detail=refusal.reason)
                result["decision"] = "launch_failed"
                result["refusal"] = refusal.as_dict()
                result["operation"] = operation.id
                result["attempts"] = attempts
                result.setdefault("reasons", []).append("capacity_exhausted")
                return
        # Nothing was sent after the last definite rejection: every remaining
        # candidate was skipped because its price evidence expired during the
        # earlier attempt. Nothing was created, so release the slot instead of
        # leaving an intent that can only be sent on stale evidence.
        self.ledger.fail_without_reservation(operation.id, detail="spot_price_stale")
        result["decision"] = "refused"
        result.setdefault("reasons", []).append("spot_price_stale")
        result["operation"] = operation.id
        result["attempts"] = attempts

    def _resume(self, slot, result):
        """Retry every unresolved launch intent instead of replacing it.

        Each intent is sent into its own mapping so a later failure can never
        inherit an earlier success's instance identity. The top-level result
        describes the intent that decided the outcome; ``resumes`` keeps one
        entry per attempted intent in creation order.
        """
        pending = [operation for operation in slot["operations"] if not operation.get("instance_id")]
        if not pending:
            return False
        resumes = []
        result["resumes"] = resumes
        for entry in pending:
            operation = self.ledger.operation(entry["operation"])
            # Every outcome carries the durable operation's own expiry and
            # reservation; only the instance identity depends on a confirmed
            # send, and the candidate walk stays empty for a resume.
            attempt = {
                "operation": operation.id,
                "expires_at": operation.expires_at,
                "reservation": format_money(operation.reservation_micros),
                "attempts": [],
            }
            now = self.clock()
            if now - operation.created_at > CLIENT_TOKEN_MAX_AGE_SECONDS:
                attempt["decision"] = "refused"
                attempt["reasons"] = ["unresolved_intent_expired"]
            elif operation.expires_at <= now:
                # Sending an intent whose lifetime already elapsed would create
                # an instance that is expired before it boots. Keep the
                # unresolved ownership and block admission instead.
                attempt["decision"] = "refused"
                attempt["reasons"] = ["unresolved_intent_lifetime_elapsed"]
            elif operation.admitted_lifetime_seconds != self.config.aws.max_lifetime_seconds:
                # Admitted under another aws.max_lifetime_seconds, or under none
                # on record (a row from before schema 5): its frozen expiry tag
                # would not match the worker's own timers (#138). Fail closed:
                # keep the unresolved ownership and block admission instead.
                attempt["decision"] = "refused"
                attempt["reasons"] = ["unresolved_intent_lifetime_mismatch"]
            elif now - operation.created_at > MAX_RESUME_AGE_SECONDS:
                # The frozen expiry tag counts from the batch's admission and the
                # worker arms its own lifetime at boot, so a late send could be
                # reaped mid-job (#222). The tag cannot change under the same
                # client token. Fail closed: keep the unresolved ownership and
                # block admission instead.
                attempt["decision"] = "refused"
                attempt["reasons"] = ["unresolved_intent_lifetime_short"]
            elif not operation.request_intact():
                # The stored request or its hash changed after the freeze, so its
                # MaxPrice may be above what admission reserved, and EC2 would
                # accept it under a token that it has not seen. If it has seen the
                # token, an instance may exist. Fail closed: keep the unresolved
                # ownership and block admission instead.
                attempt["decision"] = "refused"
                attempt["reasons"] = ["unresolved_intent_request_damaged"]
            else:
                self._send(operation, operation.request(), attempt, "resumed", first_attempt=False)
            record = {
                "operation": operation.id,
                "decision": attempt["decision"],
                "reasons": attempt.get("reasons", []),
                "instance_id": attempt.get("instance_id"),
                "expires_at": attempt["expires_at"],
                "reservation": attempt["reservation"],
                "attempts": attempt["attempts"],
            }
            if "refusal" in attempt:
                record["refusal"] = attempt["refusal"]
            resumes.append(record)
            if record["decision"] != "resumed":
                self._report_resume(result, attempt, operation.id)
                return True
        self._report_resume(result, attempt, operation.id)
        return True

    def _report_resume(self, result, attempt, operation_id):
        """Report one resumed intent at the top level without stale fields."""
        for key in ("operation", "instance_id", "expires_at", "reservation", "attempts", "refusal"):
            result.pop(key, None)
        result["operation"] = operation_id
        result["decision"] = attempt["decision"]
        result["expires_at"] = attempt["expires_at"]
        result["reservation"] = attempt["reservation"]
        if attempt.get("instance_id") is not None:
            result["instance_id"] = attempt["instance_id"]
        if attempt.get("reasons"):
            result["reasons"] = attempt["reasons"]
        else:
            result.pop("reasons", None)
        if "pause" in attempt:
            result["pause"] = attempt["pause"]
        if "refusal" in attempt:
            result["refusal"] = attempt["refusal"]

    def _send(self, operation, request, result, success_decision, first_attempt=True, *, defer_capacity=False):
        """Send one frozen request and report what it proved.

        Returns an outcome string and, for a deferred capacity rejection, the
        refusal the caller may still act on. Every other outcome is already
        final in ``result``. The pause is read here, directly before the request, because every
        launch path ends here: while paused nothing is sent and the outcome is ``paused``.
        """
        pause = self._pause(result)
        if pause is not None:
            if first_attempt:
                # Only a definite capacity rejection can come before this, so nothing was created.
                self.ledger.fail_without_reservation(operation.id, detail=pause.reason)
            result["decision"] = "wait"
            result["reasons"] = [pause.reason]
            result["operation"] = operation.id
            return "paused", None
        try:
            instance_ids = self.aws.run_spot(request)
        except ProviderRefusal as refusal:
            # A rejected retry does not prove the original request created
            # nothing, so it keeps unresolved ownership. Only a definite
            # rejection of the first attempt may release the slot.
            if refusal.uncertain or not first_attempt:
                self.ledger.set_state(operation.id, "uncertain", detail=refusal.reason)
                result["decision"] = "uncertain"
                outcome = "uncertain"
            elif defer_capacity and is_capacity_failure(refusal):
                return "capacity", refusal
            else:
                self.ledger.fail_without_reservation(operation.id, detail=refusal.reason)
                result["decision"] = "launch_failed"
                outcome = "refused"
            result["refusal"] = refusal.as_dict()
            result["operation"] = operation.id
            return outcome, refusal
        self.ledger.set_state(operation.id, "starting", instance_id=instance_ids[0])
        result["decision"] = success_decision
        result["operation"] = operation.id
        result["instance_id"] = instance_ids[0]
        result["expires_at"] = operation.expires_at
        result["reservation"] = format_money(operation.reservation_micros)
        return "accepted", None

    def _expire(self, slot, instances, result, *, deadline=None):
        """Terminate only an expired instance whose current ownership is verified."""
        # The deadline stops this phase before selection; once selected, the
        # termination request and its ledger write complete as one mutation.
        self._check_deadline(deadline, PHASE_EXPIRE)
        now = self.clock()
        expired = [operation for operation in slot["operations"] if operation["expires_at"] <= now]
        if not expired:
            return False
        inventory = {instance.tags.get(OPERATION_TAG): instance for instance in instances}
        targets, refused = [], []
        for operation in expired:
            instance = inventory.get(operation["operation"])
            if instance is not None and instance.state in ("shutting-down", "terminated"):
                continue  # it already ends
            expiry = _expiry(instance) if instance is not None else None
            if instance is None or expiry is None or expiry > now:
                refused.append({"operation": operation["operation"], "reason": "EXPIRY_EVIDENCE_INVALID"})
                continue
            targets.append(instance.instance_id)
        if refused:
            result["expiry_refusals"] = refused
        if not targets:
            return False
        del targets[MAX_REQUEST_IDS:]  # one request for each pass; the next pass takes the rest
        try:
            self.aws.terminate(targets)
        except ProviderRefusal as refusal:
            result["decision"] = "cleanup_failed"
            result["refusal"] = refusal.as_dict()
            return True
        with self.ledger.transaction():
            for operation in expired:
                if operation["instance_id"] in targets:
                    self.ledger.set_state(operation["operation"], "terminating", detail="expired")
        result["expiry_cleanup"] = targets
        result["decision"] = "wait"
        result.setdefault("reasons", []).append("expiry_cleanup_requested")
        return True

    def _reconcile(self, instances, account, *, deadline=None):
        """Reconcile durable operations with the complete owned inventory.

        Return the slot and the discrepancies, which the pass decides on.
        """
        self._check_deadline(deadline, PHASE_RECONCILE)
        # Each operation that the inventory names, a terminal one included: its instance may still live.
        named = {instance.tags.get(OPERATION_TAG) for instance in instances}
        operations = {operation.id: operation for operation in filter(None, map(self.ledger.operation, named))}
        nonterminal = {operation.id: operation for operation in self.ledger.nonterminal_operations()}
        grouped = {}
        discrepancies = []
        ignored = []
        for instance in instances:
            operation_id = instance.tags.get(OPERATION_TAG)
            if not operation_id or operation_id == "pending":
                discrepancies.append({"instance_id": instance.instance_id, "reason": "OWNED_INSTANCE_WITHOUT_OPERATION"})
                continue
            if operation_id not in operations:
                entry = {
                    "instance_id": instance.instance_id,
                    "operation": operation_id,
                    "reason": "UNRECORDED_OWNED_INSTANCE",
                }
                if instance.state == "terminated":
                    # Inventory noise: the record is gone from EC2's world
                    # except for its retained visibility, it holds no capacity
                    # and costs nothing. Report it, never let it stop launches.
                    ignored.append(entry)
                else:
                    discrepancies.append(entry)
                continue
            grouped.setdefault(operation_id, []).append(instance)
        by_operation = {}
        for operation_id, group in grouped.items():
            live = [instance for instance in group if instance.state != "terminated"]
            if len(live) > 1:
                discrepancies.append(
                    {
                        "instance_id": live[1].instance_id,
                        "operation": operation_id,
                        "reason": "DUPLICATE_OPERATION_INSTANCES",
                    }
                )
            chosen = (live or group)[0]
            operation = operations[operation_id]
            if operation_id in nonterminal and operation.instance_id and chosen.instance_id != operation.instance_id:
                # A different record carrying the operation tag cannot replace
                # a confirmed instance identity; the recorded instance may
                # still be running.
                discrepancies.append(
                    {
                        "instance_id": chosen.instance_id,
                        "operation": operation_id,
                        "reason": "INSTANCE_ID_CONFLICT",
                    }
                )
                continue
            by_operation[operation_id] = chosen
            if operation_id not in nonterminal and chosen.state != "terminated":
                discrepancies.append(
                    {
                        "instance_id": chosen.instance_id,
                        "operation": operation_id,
                        "reason": "TERMINAL_OPERATION_STILL_OWNS_INSTANCE",
                    }
                )
        now = self.clock()
        scoped = {}
        for operation in nonterminal.values():
            deployment = self._deployment_changed(operation)
            if (
                operation.region != self.config.aws.region
                or operation.account != account
                or deployment is not None
            ):
                entry = {
                    "operation": operation.id,
                    "reason": SCOPE_CHANGED,
                    "region": operation.region,
                    "account": operation.account,
                }
                if deployment is not None:
                    entry["deployment"] = deployment
                discrepancies.append(entry)
                continue
            scoped[operation.id] = operation
        missing = [operation for operation in scoped.values() if operation.id not in by_operation]
        identifiers = [operation.instance_id for operation in missing if operation.instance_id]
        by_id = {}
        if identifiers:
            by_id = {
                instance.instance_id: instance
                for instance in self.aws.instances(identifiers, deadline=deadline)
            }
        for operation in missing:
            instance = by_id.get(operation.instance_id) if operation.instance_id else None
            if operation.instance_id and instance is not None:
                self._reconcile_present(operation, instance)
                if instance.state != "terminated":
                    discrepancies.append(
                        {
                            "instance_id": instance.instance_id,
                            "operation": operation.id,
                            "reason": "OWNERSHIP_TAGS_MISSING",
                        }
                    )
            elif operation.instance_id:
                if now - operation.updated_at >= INSTANCE_RETENTION_SECONDS:
                    self._settle_unretained(operation)
                    self.ledger.set_state(operation.id, "terminal", detail="instance_not_retained")
                # Inside the retained-visibility window, absence is not yet
                # proof of termination: keep the slot occupied.
            # An operation without an instance id stays outstanding; apply
            # resumes its frozen request instead of creating a replacement.
        for operation in scoped.values():
            instance = by_operation.get(operation.id)
            if instance is not None:
                self._reconcile_present(operation, instance)
        slot = self._slot_from_state(
            {"operations": [operation.as_dict() for operation in self.ledger.unfinished_operations()]}
        )
        if ignored:
            slot["ignored_discrepancies"] = ignored
        return slot, discrepancies

    def _reconcile_present(self, operation, instance):
        # Attach the identity first: an uncertain launch whose first provider
        # observation is already terminal must be settled as the instance that
        # existed, not as an operation that never created one.
        if operation.instance_id is None:
            self.ledger.set_instance(operation.id, instance.instance_id)
            operation = self.ledger.operation(operation.id)
        # A provider launch time is a real timestamp; zero or absent means the
        # adapter could not read one, and creation time stays the substitute.
        if instance.launch_time and operation.launch_time is None:
            self.ledger.set_launch_time(operation.id, instance.launch_time)
            operation = self.ledger.operation(operation.id)
        state = instance.state
        if state == "terminated":
            self._settle(operation)
            self.ledger.set_state(operation.id, "terminal", instance_id=instance.instance_id, detail="instance_terminated")
        elif state in ("shutting-down", "stopping", "stopped"):
            self.ledger.set_state(operation.id, "terminating", instance_id=instance.instance_id)
        elif operation.state == "terminating":
            self.ledger.set_state(operation.id, "terminating", instance_id=instance.instance_id)
        elif state == "running":
            self.ledger.set_state(operation.id, "running", instance_id=instance.instance_id)
        else:
            self.ledger.set_state(operation.id, "starting", instance_id=instance.instance_id)

    def _settle(self, operation):
        """Write the final tracked cost for an operation whose instance ended."""
        if operation.settled_micros is not None:
            return
        now = self.clock()
        self.ledger.settle(operation.id, self.cost.accrued_micros(operation, now), now)

    def _settle_unretained(self, operation):
        """Charge a full lifetime when the provider record aged out unobserved.

        The worker was last seen non-terminal at least the retention window ago
        and its own lifetime is shorter than that, so the full configured
        lifetime is the only defensible estimate; it never under-counts.
        """
        if operation.settled_micros is not None:
            return
        # The accepted price is inside the commitment the operation carried while
        # it was unresolved; the cap would settle above what admission reserved.
        # The admitted basis, not the current configuration, prices the incidental
        # rate: a later settings change must not reprice a worker that ran.
        self.ledger.settle(
            operation.id,
            self.cost.full_lifetime_micros(
                self.cost.settlement_price_micros(operation),
                self.cost.lifetime_seconds(operation),
                self.cost.incidental_for(operation),
            ),
            self.clock(),
        )

    def _discrepancies(self, operations, instances):
        known = {
            operation["operation"]: (operation["state"], operation["region"]) for operation in operations
        }
        discrepancies = []
        ignored = []
        seen_live = set()
        for instance in instances:
            operation_id = instance.tags.get(OPERATION_TAG)
            if not operation_id or operation_id == "pending":
                discrepancies.append(
                    {"instance_id": instance.instance_id, "operation": operation_id, "reason": "OWNED_INSTANCE_WITHOUT_OPERATION"}
                )
                continue
            if operation_id not in known:
                entry = {
                    "instance_id": instance.instance_id,
                    "operation": operation_id,
                    "reason": "UNRECORDED_OWNED_INSTANCE",
                }
                # A terminated record is inventory noise: report it without
                # presenting it as a reason the deployment cannot launch.
                if instance.state == "terminated":
                    ignored.append(entry)
                else:
                    discrepancies.append(entry)
                continue
            if known[operation_id][1] != self.config.aws.region:
                discrepancies.append(
                    {"instance_id": instance.instance_id, "operation": operation_id, "reason": SCOPE_CHANGED}
                )
                continue
            if instance.state == "terminated":
                continue
            if operation_id in seen_live:
                discrepancies.append(
                    {"instance_id": instance.instance_id, "operation": operation_id, "reason": "DUPLICATE_OPERATION_INSTANCES"}
                )
                continue
            seen_live.add(operation_id)
            if known[operation_id][0] in ("terminal", "failed"):
                discrepancies.append(
                    {
                        "instance_id": instance.instance_id,
                        "operation": operation_id,
                        "reason": "TERMINAL_OPERATION_STILL_OWNS_INSTANCE",
                    }
                )
        return discrepancies, ignored


def _expiry(instance):
    raw = instance.tags.get(EXPIRES_TAG)
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value
