"""Plain-language reading of a ``plan`` result, and the owner of the meaning of each reason code in it.

The reasons of ``close-intent`` alone are not repeated here: docs/troubleshooting.md
"Close an unresolved launch" owns those. ``tests/test_explain.py`` compares both
tables with the codes in the source.
"""

from .pause import utc

#: Plan decision to (what the controller would do now, next step).
DECISIONS = {
    "would_launch": (
        "apply would launch workers now.",
        "Run apply or leave it to the schedule. apply reconciles first and also needs "
        'forgejo.qualification = "live-verified" and the supported worker lifetime.',
    ),
    "wait": ("apply would admit no new worker now.", "Nothing to do unless a listed reason asks for it."),
    "refused": ("The controller refuses to launch.", "Clear the listed causes, then run explain again."),
}

#: Replaces the decision's pair while the ledger holds a launch with no instance: apply resumes it before admission.
UNRESOLVED_LAUNCH = (
    "apply handles an unresolved launch first: unless it finds that instance, it sends the launch again, which can "
    "start a worker, or refuses, and admits no new worker. It refuses before that if the configuration is not qualified.",
    'Run status; for an operation in state intent or uncertain, see "Close an unresolved launch" in docs/troubleshooting.md.',
)

#: Replace every other pair while the operator pause is in force: no launch request goes out, whatever else is true.
PAUSED = (
    "The operator paused launches until {until}: {reason}. Until then apply sends no launch request, not for an "
    "unresolved launch either. Workers that run keep running.",
    "Wait for the end, or run ci-burst-pause resume on the host.",
)
PAUSE_UNREADABLE = (
    "The pause state cannot be read, so apply sends no launch request, not for an unresolved launch either. "
    "This has no end time.",
    "Run ci-burst-pause resume on the host to remove the state, or pause again to replace it.",
)

#: Reason code to (meaning, next step).
REASONS = {
    "paused": ("The operator paused launches.", "Wait for the end of the pause, or run ci-burst-pause resume on the host."),
    "pause_unreadable": ("The pause state exists but is not valid or cannot be read, so it counts as a pause.", "Run ci-burst-pause resume on the host, or pause again."),
    "slot_busy": (
        "Every configured worker slot is in use.",
        "Run status and wait for a worker to end; for an operation in state intent or uncertain, see "
        '"Close an unresolved launch" in docs/troubleshooting.md.',
    ),
    "no_runnable_demand": ("No waiting job matches the worker labels.", "None. If a job waits, compare its runs-on with worker.labels."),
    "queue_wait_not_reached": ("Waiting jobs are younger than controller.min_queue_wait_seconds.", "Wait for a later apply pass."),
    "awaiting_claim": ("Recently launched workers already cover the waiting jobs.", "Wait up to controller.claim_grace_seconds."),
    "recent_launches_futile": ("Recent workers ended without registering, so launches are held.", "Read the export events and fix the worker bootstrap; see Futile launch hold in docs/troubleshooting.md."),
    "template_unusable": ("A configured launch template version cannot be used.", "Fix the version that the template code below names."),
    "template_bootstrap_missing": ("The pool's launch template has no user data.", "Publish a new template version with the bootstrap, then pin it."),
    "template_placement_mismatch": ("The launch template pins another availability zone.", "Make the template zone and the configured zone agree."),
    "spot_price_unavailable": ("No Spot price could be read for a pool.", "Check that the zone offers the type; if an AWS code is listed too, follow that one."),
    "spot_price_stale": ("The Spot price is older than aws.price_max_age_seconds.", "Run again; if it repeats, check provider latency and the host clock."),
    "spot_price_wrong_scope": ("The Spot price answer is for another zone or type.", "Run again; report it if it repeats."),
    "spot_price_above_cap": ("The Spot price is above aws.max_spot_price.", "Wait, add pools, or let the operator raise the cap."),
    "no_eligible_candidate": ("No configured pool can be used now.", "Clear the pool reasons listed with it."),
    "budget_allowance_exhausted": ("The remaining allowance does not cover one worker.", "Wait for the next budget window, or let the operator raise budget.allowance."),
    "budget_capped_batch": ("The allowance covers fewer workers than the queue needs.", "None now; the operator owns budget.allowance."),
    "above_configured_limit": ("More workers are live than controller.max_instances.", "None; they end on their own lifetime."),
    "job_without_labels": ("A waiting job names no label, so it is not counted.", "Set runs-on in that workflow."),
    "owned_state_discrepancy": ("The cloud inventory and the ledger disagree.", "Run status and read slot.discrepancies; do not edit the ledger."),
    "pass_deadline_exceeded": ("The apply pass used up its time budget.", "The next pass continues; if it repeats, check provider latency."),
    "expiry_cleanup_requested": ("apply asked to terminate an expired worker.", "None; a later pass observes the terminal state."),
    "capacity_exhausted": ("AWS had no Spot capacity in any eligible pool.", "Try later, or add zones or instance types."),
    "unresolved_intent_expired": ("An unconfirmed launch is older than its client token.", "Close it with close-intent, dry run first."),
    "unresolved_intent_lifetime_elapsed": ("An unconfirmed launch has passed its expiry.", "Close it with close-intent, dry run first."),
    "unresolved_intent_lifetime_mismatch": ("An unconfirmed launch was admitted under another worker lifetime.", "Close it with close-intent, dry run first."),
    "unresolved_intent_lifetime_short": ("An unconfirmed launch is too old to send again.", "Close it with close-intent, dry run first."),
    "unresolved_intent_request_damaged": ("The stored request of an unconfirmed launch does not have its stored hash.", "Do not edit the ledger; close it with close-intent, dry run first."),
    "SCOPE_CHANGED": ("The ledger holds a live operation of another Region, account or deployment.", "Use the configuration it was launched under until it ends."),
    "OPERATION_TAG_INVALID": ("An owned instance has no usable operation tag, so reap leaves it.", "Inspect it and terminate it by hand if it belongs to this deployment."),
    "EXPIRY_TAG_INVALID": ("An owned instance has no usable expiry tag, so reap leaves it.", "Inspect it and terminate it by hand if it belongs to this deployment."),
    "EXPIRY_EVIDENCE_INVALID": ("An operation is past expiry but no instance tag proves it.", "Run status and a reap dry run."),
    "OWNED_INSTANCE_WITHOUT_OPERATION": ("An owned instance names no operation.", "Inspect it and terminate it by hand; reap refuses it too."),
    "UNRECORDED_OWNED_INSTANCE": ("An owned instance is not in the ledger.", "Check for a second controller or a lost ledger; reap ends it at expiry."),
    "DUPLICATE_OPERATION_INSTANCES": ("One operation has two live instances.", "Inspect both and keep reap running."),
    "INSTANCE_ID_CONFLICT": ("An instance carries the tag of an operation that recorded another one.", "Inspect both instances before you terminate one."),
    "TERMINAL_OPERATION_STILL_OWNS_INSTANCE": ("A closed operation still has a live instance.", "Run reap --apply after its expiry."),
    "OWNERSHIP_TAGS_MISSING": ("A recorded instance lost its ownership tags.", "Restore the tags or terminate that instance by hand."),
    "CONFIG_MISSING": ("The configuration file does not exist.", "Pass the right path to --config."),
    "CONFIG_UNREADABLE": ("The configuration file cannot be read.", "Fix its permissions or encoding."),
    "CONFIG_INVALID": ("A configuration value is not accepted.", "Fix the field that the detail names."),
    "ZONE_CANDIDATES_INVALID": ("The availability-zone list is malformed.", "Fix the field that the detail names."),
    "INSTANCE_TYPES_INVALID": ("The instance-type list is malformed.", "Fix the field that the detail names."),
    "WORKER_LIFETIME_MISMATCH": ("aws.max_lifetime_seconds differs from the bootstrap's lifetime.", "Set it to 3600."),
    "FORGEJO_CONTRACT_UNQUALIFIED": ("The queue contract is not qualified on a live server.", "Qualify it, see Qualifying live support in docs/contracts.md."),
    "FORGEJO_TOKEN_MISSING": ("The configured token variable or token file is missing or empty.", "Set the source that the detail names."),
    "FORGEJO_TOKEN_INVALID": ("The token holds characters that a header cannot carry, or its token file is unsafe.", "Replace the token or fix the file named by the detail."),
    "FORGEJO_UNAVAILABLE": ("Forgejo could not be reached.", "Check forgejo.base_url, the network and TLS."),
    "FORGEJO_UNEXPECTED_STATUS": ("Forgejo answered with an error status.", "401 or 403: check the token's owner scope. 404: check forgejo.repository."),
    "FORGEJO_REDIRECT_REFUSED": ("Forgejo redirected, which is never followed.", "Set forgejo.base_url to the final address."),
    "FORGEJO_RESPONSE_TOO_LARGE": ("The answer exceeds forgejo.max_response_bytes.", "Check the server, then the limit."),
    "FORGEJO_RESPONSE_TRUNCATED": ("The answer arrived incomplete.", "Run again; check proxies if it repeats."),
    "FORGEJO_INVALID_JSON": ("The queue answer is not JSON.", "Check that base_url reaches the Forgejo API."),
    "FORGEJO_UNEXPECTED_SHAPE": ("The queue answer does not match the contract.", "Check the Forgejo version; a new shape needs a new contract."),
    "FORGEJO_UNKNOWN_STATUS": ("A job has a status the contract does not know.", "Check the Forgejo version; a new shape needs a new contract."),
    "FORGEJO_INCONSISTENT_ATTEMPT": ("The queue answer contradicts itself on one job.", "Run again; report it if it repeats."),
    "FORGEJO_RUNNERS_INVALID_JSON": ("The runner list is not JSON.", "Check that base_url reaches the Forgejo API."),
    "FORGEJO_RUNNERS_UNEXPECTED_SHAPE": ("The runner list does not match the contract.", "Check the Forgejo version."),
    "FORGEJO_RUNNERS_UNKNOWN_STATUS": ("A runner has an unknown status.", "Check the Forgejo version."),
    "STATE_UNREADABLE": (
        "The ledger file could not be opened or read: locked, no permission or damaged.",
        "Run again and check the file's owner and permissions; restore a verified copy only if an integrity check shows damage.",
    ),
    "STATE_UNAVAILABLE": ("The ledger is not open or does not exist.", "Check state.database."),
    "STATE_UNINITIALIZED": ("The ledger file has no schema.", "Check state.database; apply initialises an empty ledger."),
    "STATE_VERSION_UNSUPPORTED": ("This version cannot read the ledger schema.", "Run the ci-burst version that wrote it, or a newer one."),
    "STATE_MIGRATION_PARAMETERS_REQUIRED": ("The ledger upgrade lacks the configured cost inputs.", "Run apply with the deployment configuration."),
    "STATE_MIGRATION_FAILED": ("The ledger upgrade failed.", "Keep the backup copy and check disk space and permissions."),
    "STATE_BACKUP_FAILED": ("The copy taken before an upgrade failed.", "Check disk space and permissions beside the ledger."),
    "STATE_WRITE_FAILED": ("The ledger could not be written.", "Check disk space and permissions."),
    "WRITER_LOCKED": ("Another ci-burst process holds the writer lock.", "Wait for it to finish."),
    "QUEUE_SEEN_UNWRITABLE": ("The queue-wait record cannot be written.", "Check permissions and space beside the ledger."),
    "TEMPLATE_NOT_FOUND": ("The configured launch template version does not exist.", "Fix the template name or version."),
    "TEMPLATE_IMAGE_NOT_LITERAL": ("The template does not name a literal image id.", "Publish a new version with an ami- id, then pin it."),
    "TEMPLATE_INSTANCE_TYPE_MISSING": ("The template names no instance type.", "Publish a new version with an instance type, then pin it."),
    "TEMPLATE_SHUTDOWN_NOT_TERMINATE": ("The template does not terminate on shutdown.", "Publish a new version that terminates on shutdown, then pin it."),
    "AWS_SDK_UNAVAILABLE": ("boto3 is not installed.", "Install the runtime dependency."),
    "AWS_CREDENTIALS_UNAVAILABLE": ("No usable AWS credential was found.", "Check aws.profile and the machine identity."),
    "AWS_SETUP_FAILED": ("The AWS client could not be built.", "Check the profile and Region settings."),
    "AWS_ACCOUNT_UNKNOWN": ("AWS returned no account id.", "Check the credential route."),
    "AWS_REFUSED": ("AWS definitely refused the request; the detail is its error code.", "Check the IAM policy and the named resource."),
    "AWS_UNCERTAIN": ("AWS gave no definite answer, for example throttling or a timeout.", "Check credentials and connectivity, then run again."),
    "AWS_INVENTORY_INCOMPLETE": ("An AWS inventory read was incomplete.", "Run again."),
}

UNKNOWN = ("No explanation is recorded for this code.", "Search docs/ for it and report the gap.")


def explain(result):
    """Turn a ``plan`` result into the decision and one entry per reason code in it."""
    decision = result["decision"]
    summary, next_step = DECISIONS.get(decision, UNKNOWN)
    if any(not operation.get("instance_id") for operation in result.get("slot", {}).get("operations", [])):
        summary, next_step = UNRESOLVED_LAUNCH
    pause = result.get("pause")
    if pause is not None:
        summary, next_step = PAUSE_UNREADABLE if "unreadable" in pause else PAUSED
        if "until" in pause:
            summary = summary.format(until=utc(pause["until"]), reason=pause["reason"])
    found = {}
    for code, detail in _codes(result):
        details = found.setdefault(code, [])
        if detail and detail not in details:
            details.append(detail)
    report = {"command": "explain", "decision": decision, "summary": summary, "next_step": next_step}
    report["reasons"] = [
        {"code": code, "details": details, **dict(zip(("meaning", "next_step"), REASONS.get(code, UNKNOWN)))}
        for code, details in found.items()
    ]
    for key in ("deployment", "demand", "launch_count", "pause", "inventory_note"):
        if key in result:
            report[key] = result[key]
    if "selected" in result:
        report["first_pool"] = f"{result['selected']['zone']}/{result['selected']['instance_type']}"
    if "price_preference" in result:
        move = result["price_preference"]
        report["price_preference"] = (
            f"{move['instance_type']} goes first: {move['price']} against {move['reference_price']} "
            f"for {move['reference_instance_type']}"
        )
    return report


def _codes(result):
    """Every (reason code, detail) pair that a plan result carries, the decision's own first."""
    for code in result.get("reasons", []):
        yield code, None
    for refusal in (result.get("refusal"), result.get("template_error")):
        if refusal:
            yield refusal["reason"], refusal.get("detail")
    for pool in result.get("candidates", []):
        name = f"{pool['zone']}/{pool['instance_type']}"
        if "reason" in pool:
            yield pool["reason"], name
        if "refusal" in pool:
            yield pool["refusal"]["reason"], pool["refusal"].get("detail")
    for code in result.get("notes", []) + result.get("observation", {}).get("notes", []):
        yield code, None


def render(report):
    lines = [f"decision: {report['decision']} - {report['summary']}"]
    for key in ("deployment", "demand", "launch_count", "first_pool", "price_preference"):
        if key in report:
            lines.append(f"{key}: {report[key]}")
    for reason in report["reasons"]:
        details = f" [{'; '.join(reason['details'])}]" if reason["details"] else ""
        lines += [f"reason: {reason['code']}{details} - {reason['meaning']}", f"  next: {reason['next_step']}"]
    lines.append(f"next: {report['next_step']}")
    if "inventory_note" in report:
        lines.append(f"note: {report['inventory_note']}")
    return "\n".join(lines)
