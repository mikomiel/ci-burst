"""One automated warm-image build, from the source sha to an inert launch-template version.

``ImagePipeline`` orchestrates the building blocks of the image path and owns no
rule of its own: ``image`` decides what a build is made of and whether one may
start, ``image_console`` reads the builder's verdict, ``image_template`` creates
and checks the candidate version, ``image_deletion`` is the one deletion rule, and
``ImageAws``, ``ForgejoSource`` and ``ImageState`` are the only places that touch
the provider, the forge and the state file. This module decides the order of the
steps and what a pass writes down.

Three entry points make up the Python API (the command line is task 6.1):

* ``plan`` reads and writes nothing. It resolves the sha of the protected
  branch, hashes the basis files, reads the pin, the build template and the
  state file (never creating it), and says whether a build would start.
* ``run_pass(apply=True)`` runs ONE bounded pass of ``PASS_DEADLINE_SECONDS``.
  A build takes longer than a pass, so every pass resumes the build the state
  file names.
* ``run_until_done`` repeats passes with a fixed sleep until the build ends.

A pass holds the state file's writer lock and runs, in this order:

1. reconcile: terminate the active build's builder once its deadline has come;
   terminate every builder that is not the active build's; with no active build,
   delete stray archives (a sweep that starts no delete once
   the pass is ``STRAY_SWEEP_SECONDS`` old); adopt
   what a crash left behind; record every tagged image that has no row as an
   unverified candidate and follow it; remove the images of failed builds
2. observe the configured pin
3. with no active build, decide and, when a build is due, start it; with one,
   advance it (``building`` to ``imaging`` to ``candidate`` or ``failed``)
4. retention: the one deletion rule, then the telemetry files
5. the owed archive deletions, last: after the work above, on the time it leaves,
   also when the work ended on a refusal (``_Pass._owed_tail``)

The pass that first sees the marker calls ``CreateImage`` before it does any
other step that is not a read. The builder is terminated only after the image is
``available``, or when the build is past its deadline: reconcile then ends it
before any other step, and the build fails with the code of the deadline. The
call is never made at or after the deadline, and the pass reads the clock again
after its last read, right before the call. A marker first read at or after the
deadline fails the build ``IMAGE_BUILDER_GONE`` when reconcile ended the builder
and ``MARKER_TIMEOUT`` when the builder is still alive.

A call that ends with an unknown outcome can have made the image. Before the
deadline the row stays ``building``. Every call is preceded by a lookup of the
image by the build's id tag: an image that is listed is adopted and no second
call is made. The image's name is the build's id, so the provider refuses a
second image under it, and that refusal is an unknown outcome too. At the
deadline the build fails: with the refusal's code when the call outlived the
deadline, and with ``IMAGE_BUILDER_GONE`` when reconcile ended the builder
first and listed no image of the build. An image that the first pass after the
deadline lists is adopted, since it came from a call made before the deadline.
An image that is listed later is removed as the image of a failed build.

A start has two refusals that are no failed build: ``IMAGE_CREDENTIAL_SHORT`` and
``IMAGE_BUILD_ALREADY_ACTIVE``. Both are checked before the row and the upload,
and again before the launch, when either can have changed. The pass answers
``refused``, drops the archive and counts no failure. A pass that runs out of
time while it stages the archive does not fail the build either: the row stays
``building`` with no builder, and the next pass stages the archive again under
the key and the bucket that the row recorded before the first upload, whatever
the configuration says by then, and launches. The build deadline still ends such
a build. That pass first checks the inputs of the row (no file is read), the gate and
the template again (``_Pass._restage``): changed inputs, a missing gate or an unsafe
template end the row ``failed``, count no failure and launch nothing, and the pass
answers ``refused``.

One rule holds in a start, in a stage that is done again and in the launch: a deadline decides before the outcome of
any call that takes time (``_Pass._deadline_first``). Those calls are the read of the template, the lookup of the
credential, the upload, the presign and the listing of the builders, and in a stage done again the checks of the
inputs and the gate, which the pass reaches after reads that took time. When one of them has returned, with a result
or with a refusal, both deadlines are read again, before the pipeline inserts a row, uploads, launches or ends a row
on that refusal. The build deadline decides first: the build fails ``CONSOLE_BLIND``. At or after the pass deadline
the row is left ``building`` with no builder and no archive hash, for the next pass to stage again. Before a row
exists only the pass deadline applies, and the pass ends on it (``DeadlineRefusal``) with no row. The reads, the
upload and the presign of a stage hand the adapter the earlier of the two deadlines (``_Pass._cutoff``), so a call
that returns after the build deadline is followed by no other. Two outcomes are not read this way: the answer of the
launch call itself, because a builder that it started must be recorded, and a listing that shows a builder, which is
refused whenever it returns (issue #232).

The archive of a build is deleted when the build ends, from the bucket and the
key its row recorded, and the row records the time (``archive_deleted_at``), which
is when ``DeleteObject`` succeeded and not proof that the key stays empty: a
``CompleteMultipartUpload`` that S3 still processes can publish the object after it
(issue #224). A
deletion that fails stays owed: ``ImageState.archives_owed`` lists the finished
builds that name an archive and have no such time, and every pass retries them last
(``_Pass._owed_tail``), unless it leaves an active build whose builder it has not ended.
Such a pass starts none: a delete can take its 30 second timeout, and the next pass could
then read the marker only after the build deadline, or an overdue builder would still run.
A pass ends the builder of an overdue build in its first step (``_end_overdue``). No clock
decides it, and a build with no recorded builder holds the deletions back.
The end of a build deletes its own archive at once. A pass starts at most ``OWED_ARCHIVES_PER_PASS`` of them
after its own work, on the time that work leaves, and also when the pass ended on a
refusal: none starts once the pass deadline is less than ``OWED_DELETE_RESERVE_SECONDS``
away. The owner check of a delete can be the first use of the account of this session, a provider
call that takes time, so the clock is read again after the check, and once more by the adapter where the
delete starts (``ImageAws._check_deadline``): a delete that would start inside the reserve does not, and its row
stays owed. A backlog
of slow refused deletions cannot take the time that a stage, a decision
or a build needs. If passes never leave that time, the bucket lifecycle rule stays the
backstop. A refused
one takes the next place in ``archive_delete_seq`` (and records its time, for diagnosis) and goes behind the
rows not yet tried and the rows tried before it, so it cannot keep another row from its turn, whatever the
clock does. The row also records the account that owned its bucket when it was first staged (``archive_owner``).
Every S3 call about the archive names it, and no call is made about the archive of a row whose owner is not the
account of this session, or is unknown: a stage done again is refused (``IMAGE_STAGING_OWNER_CHANGED``) and a
delete counts as failed and stays owed. A stage done again that S3 refuses for the bucket is refused the same
way, with no failure counted: ``IMAGE_STAGING_BUCKET_DENIED``, or ``IMAGE_STAGING_BUCKET_MISSING`` when the
bucket that the row recorded no longer exists. Rows that the
bound left are noted ``archive:delete_deferred``.

The stray archives (older than an hour, named by no row) are swept in reconcile, before the work of the pass, and
a pass that starts with an active build makes none, because the listing and its owner lookup would delay or stop
the pass that has to settle that build. The sweep has a bound of its own: no delete starts once the pass is
``STRAY_SWEEP_SECONDS`` old. Two clocks measure that age, and the first to reach it stops the sweep: the wall
clock, and elapsed time on a monotonic clock, which a wall clock that is stepped back cannot stretch. The adapter evaluates both where the delete starts
(``ImageAws._check_deadline``, ``stop``), and the pass reads the monotonic clock before each delete too, as an early
stop that saves the call. The sweep then stops and the pass notes ``archive:sweep_deferred``. That is the one bound
that elapsed time measures: the pass deadline, the build deadline and the cutoff of the owed deletions are times on
the wall clock, as every persisted time is, and a wall clock that is stepped back stretches them. The bound is a
time, not a count, so it holds for many quick deletes and for a few slow ones. It bounds when a delete starts, not
when the last one ends: that one can run for the timeouts of the SDK client, and a credential refresh inside the SDK
can add to them. The work and the owed deletions run on the time that is left, and the last start of an owed
deletion is the pass deadline minus the reserve (200 seconds). Four limits remain. (1) The listing reads every page
before the first delete, and only the pass deadline bounds it; a listing that returns after the bound is followed by
no delete. (2) A pass whose reads before the sweep take the bound or longer sweeps nothing. (3) Slow stray deletes
can push the work of a pass past 200 seconds, and the pass then loses its owed turn, as one whose work ends after
200 seconds does with or without strays. (4) The sweep keeps no record of its attempts and the listing is in key
order, so a stray at the front whose delete times out in every pass can keep the strays behind it unswept. All four
cost storage only: the strays wait for a later pass, and the bucket lifecycle rule stays the backstop.

The gate requirement (``IMAGE_GATE_REQUIRED``: neither a gate command nor the
opt-out ``allow_no_gate``) guards a launch, not a build that has a row. ``plan``
and an applying pass are refused before any client is built, except an applying
pass whose state file holds a build in flight or an archive deletion that is
owed: it settles them, and refuses every launch it would make, a new build or a
stage that is done again, with the same code and no failure counted. A pass that
starts with no build in flight (it runs only because a deletion is owed) is a
cleanup pass: it runs the bounded owed deletions, and then answers ``refused`` with
the gate requirement. It reads nothing else, neither the pin, the builders, the
stray archives, the images and the retention of the provider nor any file of the
forge, so an unrelated refusal of those reads cannot hide its result. The pin
fields that it did not read are ``None``, ``retention`` is ``None`` and the result carries ``cleanup_only: true``,
so that the command line stamps no pin evidence.

The pass deadline bounds the reads of the forge too. The forge client puts no
deadline on a read of a basis file, so the clock is read before each request:
none starts at or after the deadline, in ``plan`` and in a decision.

Secrets. The presigned archive URL and the rendered user data live in local
variables of ``_Pass._launch`` and nowhere else: not in the state file, not in an
event, not in the metrics, not in an exception detail. Events pass through a
whitelist of fields and values (``write_event``, the one writer of the event
file: ``_Telemetry.event`` calls it, and the command line hands it to
``promote``), so a value that is not an id, a short digest, a count or a reason
code is refused instead of written, and no value holds ``://``. Only the
failed-build event carries console text, and only the framed, sanitized tail
that ``image_console.framed_tail`` returns, with every URL, every presigned
query string and the archive's object key shown as ``[archive-url]``.

Files written into the state directory besides ``image-state.sqlite``:
``image-events.ndjson`` (append-only; ``promote`` adds its ``image_promoted``
event), ``image-metrics.prom`` (replaced atomically) and
``image-telemetry.json`` (the counters that cannot be derived from the state
file, replaced atomically).
"""

import errno
import json
import math
import os
import re
import time
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import image, image_console, image_deletion
from .aws import (
    BASIS_DIGEST_TAG,
    BUILD_ID_TAG,
    BUILDER_STATES,
    DEPLOYMENT_TAG,
    IMAGE_BUILD_TAG,
    IMAGE_STAGING_BUCKET_DENIED,
    IMAGE_STAGING_BUCKET_MISSING,
    READ_TIMEOUT_SECONDS,
)
from .errors import DeadlineRefusal, ImageRefusal, ProviderRefusal, Refusal
from .export import _label, _write_atomic
from .forgejo import require_protected
from .image_state import ACTIVE_STATES, BUILD_STATES, Control, build_file_hashes
from .image_template import CLEAN, TEMPLATE_DRIFT, create_candidate_version

#: One pass is bounded to this many seconds, and the console and the image are
#: polled every ``CONSOLE_POLL_SECONDS`` inside it. ``CLEANUP_RESERVE_SECONDS``
#: before the end of the pass, polling stops so that retention still runs under
#: the same deadline. ``SUPERVISOR_SLEEP_SECONDS`` is the fixed sleep between the
#: passes of ``run_until_done``.
PASS_DEADLINE_SECONDS = 240
CONSOLE_POLL_SECONDS = 30
CLEANUP_RESERVE_SECONDS = 30
SUPERVISOR_SLEEP_SECONDS = 30

#: An object under the staging prefix that is not the active archive goes once it
#: is strictly older than this.
STRAY_ARCHIVE_AGE_SECONDS = 3600
#: The sweep of stray archives starts no delete once the pass is this old, by the wall clock or by elapsed time on a
#: monotonic clock, whichever reaches it first. The pass checks the monotonic clock before each delete, and the adapter
#: evaluates both where the delete starts. It runs before the work of the pass, so it takes an early share of the pass.
#: A deletion that is quick takes milliseconds, so the bound only matters when deletes are slow. It bounds the start
#: of the deletes and nothing else; the module docstring lists the limits.
STRAY_SWEEP_SECONDS = 30
#: One pass starts at most this many owed archive deletions, after its own work and on the time that work leaves. A
#: deletion starts only while the clock is before the pass deadline minus ``OWED_DELETE_RESERVE_SECONDS``: the read
#: timeout of the SDK client, which one delete can use up, and a margin. The clock is read again after the owner
#: check, which can ask the provider for the account first, and once more by the adapter where the delete starts. A
#: backlog of slow refused deletions cannot take the time that a stage, a decision or a build needs.
OWED_ARCHIVES_PER_PASS = 8
OWED_DELETE_RESERVE_SECONDS = READ_TIMEOUT_SECONDS + 10

#: EC2 can answer "no such instance" for a few seconds after ``RunInstances``. A
#: builder that is not listed within this long of being recorded is not treated
#: as gone yet.
BUILDER_VISIBILITY_GRACE_SECONDS = 60

#: The decisions of a result. ``building``, ``imaging``, ``candidate`` and
#: ``failed`` name the state a build is in after the pass; ``start`` and
#: ``digest_unchanged`` come from ``plan``; ``refused`` carries a ``reason``.
DISABLED = "disabled"
REFUSED = "refused"
IN_PROGRESS = ("building", "imaging")

#: Reason codes that this module adds. ``IMAGE_ORPHAN_RECORDED`` is the reason of
#: a row that records an image nobody built here; it is not a failure.
IMAGE_GATE_REQUIRED = "IMAGE_GATE_REQUIRED"
IMAGE_BUILD_TEMPLATE_UNSAFE = "IMAGE_BUILD_TEMPLATE_UNSAFE"
IMAGE_BUILDER_GONE = "IMAGE_BUILDER_GONE"
IMAGE_NOT_AVAILABLE = "IMAGE_NOT_AVAILABLE"
IMAGE_ORPHAN_RECORDED = "IMAGE_ORPHAN_RECORDED"
IMAGE_BUILD_ALREADY_ACTIVE = "IMAGE_BUILD_ALREADY_ACTIVE"
IMAGE_CREDENTIAL_SHORT = "IMAGE_CREDENTIAL_SHORT"
#: A pass ended a build that it would have staged again, because the inputs no longer give the digest of its row.
#: Nothing was launched, so it is no failure. ``_restage`` raises it as it raises ``IMAGE_BUILD_TEMPLATE_UNSAFE``, so
#: ``START_REFUSALS``, the filter of the checks of a start, does not hold it.
IMAGE_INPUTS_CHANGED = "IMAGE_INPUTS_CHANGED"
#: The row records the account that owned its bucket (``archive_owner``), and this pass runs in another one, or the
#: row records none. No S3 call is made about the archive of such a row. A stage done again is refused like
#: ``IMAGE_STAGING_BUCKET_DENIED``; a delete counts as failed and stays owed.
IMAGE_STAGING_OWNER_CHANGED = "IMAGE_STAGING_OWNER_CHANGED"

#: The refusals that end a start without a failed build. Both are checked before anything is staged and again
#: once the archive is up, because either can change in between. Neither counts toward the cooldown or the block.
#: ``IMAGE_GATE_REQUIRED`` refuses a launch too, and counts no failure either, but a pass never changes its own
#: configuration: ``_start_refusal`` returns it once, first, and this filter does not hold it.
START_REFUSALS = (IMAGE_CREDENTIAL_SHORT, IMAGE_BUILD_ALREADY_ACTIVE)

#: The refusals of the staging bucket that a row recorded, which end a stage done again as a refused start (``_stage``):
#: S3 refuses the bucket (``IMAGE_STAGING_BUCKET_DENIED``), it no longer exists (``IMAGE_STAGING_BUCKET_MISSING``), or
#: it was staged in another account than the one of this pass's role (``IMAGE_STAGING_OWNER_CHANGED``).
STAGING_BUCKET_REFUSALS = (IMAGE_STAGING_BUCKET_DENIED, IMAGE_STAGING_BUCKET_MISSING, IMAGE_STAGING_OWNER_CHANGED)

#: Tag keys that ``CreateImage`` adds to the ones the adapter sets. The build
#: policy (``deploy/iam/image-build-policy.json``) allows exactly these keys, and
#: a test pins the two together.
SOURCE_SHA_TAG = "ci-burst:source-sha"
SCRIPT_SHA_TAG = "ci-burst:script-sha"
BASE_IMAGE_TAG = "ci-burst:base-image"

EVENTS_FILE = "image-events.ndjson"
METRICS_FILE = "image-metrics.prom"
TELEMETRY_FILE = "image-telemetry.json"

#: The kinds of leaked resource that reconcile finds and removes.
LEAK_KINDS = ("builder", "archive", "image", "snapshot")

#: Image states that end a build. ``pending`` and ``transient`` keep it waiting,
#: and so does an image the provider does not list yet (a read right after
#: ``CreateImage`` may not see it).
_IMAGE_FAILED_STATES = frozenset({"failed", "error", "invalid", "deregistered", "disabled"})

DAY_SECONDS = 86_400

#: A real presigned URL of an assumed role carries a session token and is a few
#: thousand characters long. ``plan`` sizes the user data with a URL of this
#: length made of plain characters, so no secret-shaped literal exists here.
SYNTHETIC_URL_CHARS = 4096


# -- small helpers -------------------------------------------------------------


def _hex12(value):
    return value[:12] if isinstance(value, str) and value else None


def _safe_name(value):
    """The deployment name as an image name accepts it (no ``:``)."""
    return re.sub(r"[^A-Za-z0-9._-]", "-", value)


def _archive_prefix(prefix):
    """The storage prefix as a folder: exactly one ``/`` at the end, whether the configuration has none or several.

    Every archive key and the listing of strays use it, so a key is ``<prefix>/<build-id>.tar.gz`` and a listing
    never reaches a neighbour such as ``<prefix>-other/``.
    """
    return prefix.rstrip("/") + "/"


def _summary(build):
    """The part of a build row that a result may carry: ids, short digests and codes."""
    if build is None:
        return None
    return {
        "id": build.id,
        "state": build.state,
        "reason_code": build.reason_code or None,
        "basis_digest": _hex12(build.basis_digest),
        "source_sha": _hex12(build.source_sha),
        "builder_id": build.builder_id,
        "image_id": build.image_id,
        "template_version": build.template_version,
        "created_at": build.created_at,
        "deadline_at": build.deadline_at,
        "verified_at": build.verified_at,
    }


def _pin_summary(pin):
    return {"version": pin.version, "image_id": pin.image_id, "basis_digest": _hex12(pin.digest)}


def _control_summary(control):
    return {
        "consecutive_failures": control.consecutive_failures,
        "blocked": control.blocked,
        "cooldown_until": control.cooldown_until,
    }


@dataclass(frozen=True)
class _Pin:
    """What the configured pin names: its image and that image's basis-digest tag."""

    version: int
    image_id: str | None
    digest: str | None
    created_at: float | None


@dataclass
class _Facts:
    """Everything a decision reads from the state file."""

    control: Control
    last_build: object
    last_failed: object
    builds_last_day: int
    active: object
    candidate: object
    previous_pin: int | None
    promoted_pin: int | None
    latest_pins: tuple
    pending: list
    builds: list


def _read_facts(state, deployment, now):
    """The state file's answers, or the answers of a new file when there is none."""
    if not state.available:
        return _Facts(Control(0, None, False, None), None, None, 0, None, None, None, None, (), [], [])
    journal = state.journal_last_complete()
    unsettled = state.journal_since_complete()
    builds = state.builds(deployment)
    return _Facts(
        control=state.control_get(),
        last_build=state.last_build(deployment),
        # The newest build of ours that failed. An orphan image that was recorded and then failed is no build
        # of ours: counting it would let a stranger's digest clear a block.
        last_failed=next(
            (row for row in reversed(builds) if row.state == "failed" and row.reason_code != IMAGE_ORPHAN_RECORDED),
            None,
        ),
        builds_last_day=state.builds_started_since(deployment, now - DAY_SECONDS),
        active=state.active_build(deployment),
        # The newest candidate that was verified, not the newest candidate: an
        # orphan image is recorded as a candidate that nobody verified.
        candidate=state.verified_candidate(deployment),
        previous_pin=journal.old_pin if journal is not None else None,
        # The pin that the same row wrote to the file. The file names it too, unless this pass reads a stale file, and
        # then only the journal says which image was just promoted (or, after a rollback, restored).
        promoted_pin=journal.new_pin if journal is not None else None,
        # Both pins of every row newer than the newest complete one. A write that stopped before it completed its
        # row, and that a pass reading a stale file then resolved as aborted, is neither pending nor complete, yet
        # the file on disk can already pin its new version, and a later write that failed does not settle which.
        latest_pins=tuple(pin for row in unsettled for pin in (row.old_pin, row.new_pin)),
        pending=state.pending_journal(),
        builds=builds,
    )


def _template_problems(data, groups):
    """The names of the properties of a build template that are not safe. Names only, never values.

    ``groups`` are the security groups the template names, as ``ImageAws.security_groups`` read them.
    """
    problems = []
    if data.get("IamInstanceProfile"):
        problems.append("IamInstanceProfile")
    # The builder request sends no market option, so a template that carries one
    # would launch a spot builder, and a builder is on-demand only.
    if data.get("InstanceMarketOptions"):
        problems.append("InstanceMarketOptions")
    options = data.get("MetadataOptions")
    options = options if isinstance(options, Mapping) else {}
    if options.get("HttpTokens") != "required":
        problems.append("MetadataOptions.HttpTokens")
    hop_limit = options.get("HttpPutResponseHopLimit")
    if type(hop_limit) is not int or hop_limit != 1:
        problems.append("MetadataOptions.HttpPutResponseHopLimit")
    if data.get("InstanceInitiatedShutdownBehavior") != "terminate":
        problems.append("InstanceInitiatedShutdownBehavior")
    image_id = data.get("ImageId")
    if not isinstance(image_id, str) or not image_id.startswith("ami-"):
        problems.append("ImageId")
    devices = _ebs_devices(data)
    # With no EBS mapping the root volume comes from the base image, so neither
    # its type nor its deletion is established by the template: fail closed.
    if not devices:
        problems.append("BlockDeviceMappings")
    if any(device.get("VolumeType") != "gp3" for device in devices):
        problems.append("BlockDeviceMappings.Ebs.VolumeType")
    if any(device.get("DeleteOnTermination") is not True for device in devices):
        problems.append("BlockDeviceMappings.Ebs.DeleteOnTermination")
    ids, names, complete = _security_group_refs(data)
    if not complete or not (ids or names) or _admits_inbound(ids, names, groups):
        problems.append("security_groups")
    return problems


def _strings(value):
    """A list-valued template property as a list of strings, or ``None`` when it is anything else."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        return None
    return value


def _security_group_refs(data):
    """The security groups a build template version names: ``(ids, names, complete)``.

    Ids come from ``SecurityGroupIds`` and from the ``Groups`` of every network interface, names from
    ``SecurityGroups``. ``complete`` is False when a property is not a list of strings, or when a network
    interface names no group: a launch would then give that interface the default group of the VPC, which
    this check never reads.
    """
    ids, names, complete = [], [], True
    for key, found in (("SecurityGroupIds", ids), ("SecurityGroups", names)):
        listed = _strings(data.get(key))
        if listed is None:
            complete = False
        else:
            found.extend(listed)
    interfaces = data.get("NetworkInterfaces")
    if interfaces is None:
        interfaces = []
    elif not isinstance(interfaces, list):
        complete, interfaces = False, []
    for interface in interfaces:
        listed = _strings(interface.get("Groups")) if isinstance(interface, Mapping) else None
        if listed:
            ids.extend(listed)
        else:
            complete = False
    return sorted(set(ids)), sorted(set(names)), complete


def _admits_inbound(ids, names, groups):
    """Whether a named group is missing from what was read, or has an inbound rule.

    A name matches the group of that name in every VPC of the Region, and each match counts.
    """
    read_ids, read_names = {group.group_id for group in groups}, {group.name for group in groups}
    return not read_ids.issuperset(ids) or not read_names.issuperset(names) or any(g.ingress_rules for g in groups)


def _ebs_devices(data):
    mappings = data.get("BlockDeviceMappings")
    if not isinstance(mappings, list):
        return []
    return [item["Ebs"] for item in mappings if isinstance(item, Mapping) and isinstance(item.get("Ebs"), Mapping)]


def _volume_gib(data):
    """The size of the first EBS volume, reported and never refused on."""
    for device in _ebs_devices(data):
        size = device.get("VolumeSize")
        if type(size) is int:
            return size
    return None


def _deletion_counts(report, orphans=frozenset()):
    """Counts of a deletion report, and the leaked resources that it removed.

    A resource is leaked when the ``orphan`` path removed it, or when the failed or the pending path removed
    the image of a recorded orphan (``orphans`` holds those image ids) or one of that image's snapshots.
    Reconcile records every tagged image that has no row, so an image nobody built here reaches the failed
    or the pending path before the orphan path can see it.
    """
    counts = {"deregistered": 0, "snapshots_deleted": 0, "failed": 0, "skipped": 0, "planned": 0}
    leaked = {"image": 0, "snapshot": 0}
    for row in report:
        result = row["result"]
        leak = row["path"] == image_deletion.ORPHAN or (
            row["image_id"] in orphans and row["path"] in (image_deletion.FAILED, image_deletion.PENDING_TIMEOUT)
        )
        if result == image_deletion.DEREGISTERED:
            counts["deregistered"] += 1
            leaked["image"] += leak
        elif result == image_deletion.SNAPSHOT_DELETED:
            counts["snapshots_deleted"] += 1
            leaked["snapshot"] += leak
        elif result in (
            image_deletion.DEREGISTER_FAILED,
            image_deletion.DEREGISTER_UNCONFIRMED,
            image_deletion.SNAPSHOT_FAILED,
        ):
            counts["failed"] += 1
        elif result == image_deletion.SKIPPED:
            counts["skipped"] += 1
        elif result == image_deletion.PLANNED:
            counts["planned"] += 1
    return counts, leaked


# -- events, telemetry and metrics --------------------------------------------

#: The fields each event may carry besides ``ts``, ``deployment`` and ``event``.
#: A field outside its event's list is a programming error and is refused.
_EVENT_FIELDS = {
    "image_check": frozenset(
        {"decision", "reason", "forced", "build_id", "digest", "pin_digest", "pin_version", "source_sha"}
    ),
    "image_build_started": frozenset({"build_id", "builder_id", "digest", "source_sha", "forced", "deadline_at"}),
    "image_marker_seen": frozenset({"build_id", "builder_id", "latency_seconds"}),
    "image_created": frozenset({"build_id", "builder_id", "image_id"}),
    "image_candidate_ready": frozenset(
        {"build_id", "image_id", "template_version", "digest", "duration_seconds"}
    ),
    "image_build_failed": frozenset(
        {"build_id", "reason", "image_id", "digest", "duration_seconds", "drift_fields", "framed_tail"}
    ),
    "image_reconciled": frozenset(
        {
            "builders_terminated",
            "archives_deleted",
            "owed_archives_deleted",
            "owed_archive_delete_failed",
            "owed_archives_deferred",
            "images_recorded",
            "builder_adopted",
            "image_adopted",
            "build_id",
        }
    ),
    "image_pruned": frozenset({"deregistered", "snapshots_deleted", "failed", "skipped"}),
    "image_blocked": frozenset({"consecutive_failures", "build_id"}),
    # Written by ``promote`` (``image_promote``), not by a pass. ``file_digest`` is the short digest of the new file.
    "image_promoted": frozenset({"old_pin", "new_pin", "build_id", "image_id", "rollback", "file_digest"}),
}

#: An ordinary event value is an id, a digest, a code or a short list of names. The set holds ``:`` and ``/``,
#: so a URL without a query string fits it: ``_check_event_value`` refuses ``://`` on its own.
_PLAIN_VALUE = re.compile(r"[A-Za-z0-9._:,/ -]{0,200}")
_URL_SEPARATOR = "://"
_TAIL_FIELD = "framed_tail"
_TAIL_EVENT = "image_build_failed"

#: What stands in the tail of a failed build where the archive's URL, its query string or its object key was. The
#: builder script (``warm-cache.sh``) prints the same text for the URL and the query it knows.
ARCHIVE_URL_MASK = "[archive-url]"
#: A URL with its query string, from its scheme (if it has one) to the next space. The presigned URL is not kept
#: after the launch, so a pass cannot match it as text: it matches the shape. A URL that is not the archive's goes
#: with it, because the pass cannot tell them apart and no event value holds ``://``.
_URL = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]{0,31})?://\S*")
#: A presigned query string that stands on its own, from its first parameter to the next space.
_PRESIGN_QUERY = re.compile(r"[?&]?X-Amz-[A-Za-z0-9-]+=\S*", re.IGNORECASE)


def _mask_archive(tail, archive_key):
    """``tail`` with every URL, every presigned query string and the archive's object key shown as ``[archive-url]``.

    The result holds no ``://``, so the event allowlist takes it.
    """
    tail = _PRESIGN_QUERY.sub(ARCHIVE_URL_MASK, _URL.sub(ARCHIVE_URL_MASK, tail))
    return tail.replace(archive_key, ARCHIVE_URL_MASK) if archive_key else tail


def _count(value):
    return value if type(value) is int and value >= 0 else 0


def _number(value):
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


def _check_event_value(name, key, value):
    """Refuse a value that is not an id, a digest, a count or a code. No value of any field holds ``://``."""
    if value is None or isinstance(value, (bool, int, float)):
        return
    if isinstance(value, str) and _URL_SEPARATOR not in value:
        if key == _TAIL_FIELD and name == _TAIL_EVENT or _PLAIN_VALUE.fullmatch(value):
            return
    raise ValueError(f"event {name}: field {key} holds a value that is not an id, a digest, a count or a code")


def _append_line(path, line):
    """Append one line with one ``write`` on an ``O_APPEND`` descriptor, so a reader never sees half of it.

    The kernel puts a single write at the end of the file, whole, behind any other writer's line. A write that
    falls short is raised as ``OSError`` and is never continued: a second write could land behind another
    writer's line and tear both. The bytes of the short write stay in the file, because cutting them off could
    cut a line that someone else added in the meantime, so a reader may find one line without its newline
    after such an error.
    """
    data = line.encode("utf-8")
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        written = os.write(descriptor, data)
        if written != len(data):
            raise OSError(errno.EIO, f"short write of an event line: {written} of {len(data)} bytes", str(path))
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_event(directory, deployment, clock, name, **fields):
    """Append one event to ``image-events.ndjson`` in ``directory``.

    This is the one writer of the event file. A pass reaches it through ``_Telemetry.event``, and ``promote`` through
    the command line, which binds the directory, the deployment and the clock. ``ValueError`` means a field that the
    event does not have or a value that is not an id, a digest, a count or a code: it is raised before any byte is
    written. ``OSError`` is the file system's, a short write included (``_append_line`` says what that leaves in the
    file). Nothing is retried.
    """
    allowed = _EVENT_FIELDS[name]
    for key, value in fields.items():
        if key not in allowed:
            raise ValueError(f"event {name} has no field {key}")
        _check_event_value(name, key, value)
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock())),
        "deployment": deployment,
        "event": name,
        **fields,
    }
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    _append_line(directory / EVENTS_FILE, json.dumps(record, sort_keys=True) + "\n")


class _Telemetry:
    """The event file, the counters that survive between passes and the metrics textfile."""

    def __init__(self, directory, deployment, clock):
        self._directory = Path(directory)
        self._deployment = deployment
        self._clock = clock
        self.data = self._load()

    def _load(self):
        """The saved counters; a missing or damaged file starts them again and never stops a pass."""
        try:
            raw = json.loads((self._directory / TELEMETRY_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        raw = raw if isinstance(raw, dict) else {}
        leaked = raw.get("leaked") if isinstance(raw.get("leaked"), dict) else {}
        outcomes = raw.get("last_outcome_at") if isinstance(raw.get("last_outcome_at"), dict) else {}
        return {
            "leaked": {kind: _count(leaked.get(kind)) for kind in LEAK_KINDS},
            "last_outcome_at": {kind: _number(outcomes.get(kind)) for kind in ("candidate", "failed")},
            "build_duration_seconds": _number(raw.get("build_duration_seconds")),
            "console_latency_seconds": _number(raw.get("console_latency_seconds")),
            "pin_image_created_at": _number(raw.get("pin_image_created_at")),
        }

    def event(self, name, **fields):
        write_event(self._directory, self._deployment, self._clock, name, **fields)

    def leak(self, kind, count):
        if count:
            self.data["leaked"][kind] += count

    def outcome(self, kind, build, now):
        self.data["last_outcome_at"][kind] = float(now)
        self.data["build_duration_seconds"] = max(0.0, float(now - build.created_at))

    def save(self):
        _write_atomic(self._directory / TELEMETRY_FILE, json.dumps(self.data, sort_keys=True) + "\n")

    def write_metrics(self, state, now):
        _write_atomic(self._directory / METRICS_FILE, self.render(state, now))

    def render(self, state, now):
        """One Prometheus textfile. Every series names the deployment."""
        lines = []

        def emit(name, kind, help_text, samples):
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} {kind}")
            for labels, value in samples:
                pairs = {"deployment": self._deployment, **labels}
                rendered = ",".join(f'{key}="{_label(item)}"' for key, item in pairs.items())
                lines.append(f"{name}{{{rendered}}} {value}")

        builds = state.builds(self._deployment) if state.available else []
        control = state.control_get() if state.available else Control(0, None, False, None)
        candidate = state.verified_candidate(self._deployment) if state.available else None
        data = self.data
        by_state = {name: 0 for name in BUILD_STATES}
        for build in builds:
            by_state[build.state] += 1
        emit(
            "ci_burst_image_builds",
            "gauge",
            "Image builds by state.",
            [({"state": name}, count) for name, count in by_state.items()],
        )
        emit(
            "ci_burst_image_last_build_timestamp_seconds",
            "gauge",
            "Unix time of the last build that ended with this outcome.",
            [({"outcome": kind}, int(at)) for kind, at in data["last_outcome_at"].items() if at is not None],
        )
        if data["build_duration_seconds"] is not None:
            emit(
                "ci_burst_image_build_duration_seconds",
                "gauge",
                "Seconds from the start to the end of the last build that ended.",
                [({}, round(data["build_duration_seconds"], 3))],
            )
        if data["console_latency_seconds"] is not None:
            emit(
                "ci_burst_image_console_latency_seconds",
                "gauge",
                "Seconds from the build start to the latest sighting of the marker on the console.",
                [({}, round(data["console_latency_seconds"], 3))],
            )
        emit(
            "ci_burst_image_consecutive_failures",
            "gauge",
            "Builds that failed since the last build that reached a candidate.",
            [({}, control.consecutive_failures)],
        )
        emit(
            "ci_burst_image_blocked",
            "gauge",
            "1 while builds are blocked until the basis digest changes or a run is forced.",
            [({}, int(control.blocked))],
        )
        emit(
            "ci_burst_image_candidate_waiting_seconds",
            "gauge",
            "Seconds since the newest verified candidate was verified; 0 when none waits.",
            [({}, int(max(0.0, now - candidate.verified_at)) if candidate is not None else 0)],
        )
        if data["pin_image_created_at"] is not None:
            emit(
                "ci_burst_image_stale_seconds",
                "gauge",
                "Age of the image behind the configured pin.",
                [({}, int(max(0.0, now - data["pin_image_created_at"])))],
            )
        emit(
            "ci_burst_image_leaked_resources_total",
            "counter",
            "Leaked resources that reconcile found and removed, by kind.",
            [({"kind": kind}, data["leaked"][kind]) for kind in LEAK_KINDS],
        )
        emit(
            "ci_burst_image_last_run_timestamp_seconds",
            "gauge",
            "Unix time of the last completed image pass.",
            [({}, int(now))],
        )
        return "\n".join(lines) + "\n"


# -- the pipeline --------------------------------------------------------------


class ImagePipeline:
    """Plan, run and supervise the automated warm-image build of one deployment.

    ``config`` is the loaded ``Config`` and ``config_path`` the file it came from
    (the deletion rule reloads it to see the pins). ``aws_factory()`` returns a
    FRESH ``ImageAws`` and is called once per pass and once per ``plan``: the
    presigned archive URL dies with the role session, so a session is never
    reused across passes. ``source_factory()`` returns a ``ForgejoSource``.
    ``state`` is an ``ImageState``. ``clock``, ``monotonic`` and ``sleep`` are
    injectable. ``clock`` is the wall clock: every deadline and every time that is
    written down comes from it. ``monotonic`` measures elapsed time only, and no
    persisted time comes from it: the stray sweep is its one user (``_Pass``).
    ``script`` is the bytes of the warm script (the shipped one by default; its
    absence is ``IMAGE_SCRIPT_MISSING``).

    With ``[image]`` absent or disabled every entry point returns the decision
    ``disabled`` and calls neither factory.

    Refusals that mean "fix the configuration or the forge" (``IMAGE_GATE_REQUIRED``,
    ``IMAGE_SOURCE_FORBIDDEN``, ``IMAGE_BRANCH_UNPROTECTED``,
    ``IMAGE_BASIS_PATH_MISSING``, ``IMAGE_BUILD_TEMPLATE_UNSAFE``,
    ``IMAGE_USERDATA_TOO_LARGE`` in ``plan``, ``IMAGE_STATE_LOCKED`` and every
    provider read that fails) are raised. ``IMAGE_GATE_REQUIRED`` is raised by
    ``plan`` and by an applying pass whose state holds no build in flight and no
    archive deletion that is owed. A pass that settles either is not refused for
    it. One that starts with no build in flight (a cleanup pass, for an owed
    deletion) runs the deletions and answers ``refused`` with that code. One that
    starts with a build in flight answers the verdict of that build, and answers
    ``refused`` with that code only for a launch it would make: a stage done
    again. The answers of the trigger rules, and the two refusals of a start
    (``START_REFUSALS``), are returned as the decision ``refused`` with a
    ``reason``. So are ``IMAGE_BUILD_TEMPLATE_UNSAFE`` and
    ``IMAGE_INPUTS_CHANGED`` when a pass stages again a build that has a row:
    the row ends and counts no failure. A build that ends badly is returned as
    the decision ``failed`` with the reason code of the failure. A result holds
    ids, 12-character digests, counts and codes only.
    """

    def __init__(
        self,
        config,
        config_path,
        *,
        aws_factory,
        source_factory,
        state,
        clock=time.time,
        monotonic=time.monotonic,
        sleep=time.sleep,
        script=None,
    ):
        self._config = config
        self._image = config.image
        self._config_path = Path(config_path)
        self._aws_factory = aws_factory
        self._source_factory = source_factory
        self._state = state
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        self._script = script

    # -- shared inputs ---------------------------------------------------------
    def _gate_missing(self):
        """True when a launch would have neither a gate command nor the opt-out."""
        warm = self._image.warm
        return not warm.gate_command and not warm.allow_no_gate

    def _settlement_pending(self):
        """Whether the state file holds work that only an applying pass can settle. It reads and creates nothing.

        That is a build of this deployment that is not over, or the deletion of an archive that a finished build
        still owes (``ImageState.archives_owed``). A state that the caller opened (the command line opens it for
        writing and holds the writer lock) is read as it is and left open. A closed one is opened for reading only,
        for this one read. An absent file holds neither.
        """
        opened = not self._state.available
        present = self._state.connect_readonly() if opened else True
        try:
            if not present:
                return False
            deployment = self._config.deployment
            return self._state.active_build(deployment) is not None or bool(self._state.archives_owed(deployment))
        finally:
            if opened:
                self._state.close()

    def _inputs(self, *, apply=False):
        """The checks that need no network, then the warm script's bytes.

        The gate requirement guards a new launch. A missing gate refuses every entry point except an applying pass
        that finds a build in flight or an archive deletion owed: that pass settles them and launches nothing new
        (``_Pass._start_refusal``, and ``_Pass._run`` for a pass with no build).
        """
        if self._gate_missing():
            if not (apply and self._settlement_pending()):
                raise ImageRefusal(
                    IMAGE_GATE_REQUIRED, "image.warm.gate_command is empty and image.warm.allow_no_gate is false"
                )
            # A cleanup pass needs no script, so the pass reads it only when it settles a build (``_Pass._run``).
            return self._script
        return self._load_script()

    def _load_script(self):
        if self._script is None:
            self._script = image.shipped_script()
        return self._script

    def _read_basis(self, source, deadline=None):
        """The sha of the protected branch head and the basis files at that sha."""
        head = require_protected(source.branch(self._image.source.branch))
        return head.sha, self._basis_files(source, head.sha, deadline)

    def _basis_files(self, source, sha, deadline=None):
        """The basis files at the commit ``sha``, by path.

        The forge client puts no deadline on a read, so with a ``deadline`` the clock is read before each request:
        none starts at or after it (``DeadlineRefusal``).
        """
        files = {}
        for path in self._image.source.basis_paths:
            if deadline is not None and self._clock() >= deadline:
                raise DeadlineRefusal("the basis files")
            files[path] = source.raw_file(sha, path)
        return files

    def _digest(self, files, script):
        return self._digest_from_hashes(image.file_hashes(files), script)

    def _digest_from_hashes(self, hashes, script):
        """The digest of the basis-file hashes, the warm settings and the script as this process reads them."""
        warm = self._image.warm
        strip = self._image.source.strip_components
        return image.basis_digest_from_hashes(hashes, warm.commands, warm.gate_command, strip, script)

    def _pin_facts(self, aws, deadline):
        """The image behind the configured pin and that image's ``ci-burst:basis-digest`` tag."""
        name, version = self._config.aws.launch_template_name, self._config.aws.launch_template_version
        read = aws.template_versions(name, [version], deadline=deadline)
        if len(read) != 1 or read[0].version != version:
            raise ProviderRefusal(
                "AWS_INVENTORY_INCOMPLETE", f"the read did not return exactly version {version}", uncertain=True
            )
        image_id = read[0].data.get("ImageId")
        if not isinstance(image_id, str) or not image_id.startswith("ami-"):
            return _Pin(version, None, None, None)
        found = aws.image(image_id, deadline=deadline)
        if found is None:
            return _Pin(version, image_id, None, None)
        return _Pin(version, image_id, found.tags.get(BASIS_DIGEST_TAG), found.created_at)

    def _check_build_template(self, aws, deadline):
        """Read the build launch template version and its security groups, and refuse unless it is safe.

        The detail of a refusal names the failing properties, never a value. A read of the security groups
        that fails is raised as the provider's refusal and never passes the check.
        """
        build = self._image.build
        found = aws.launch_templates([build.launch_template_name], deadline=deadline)
        if not any(item.name == build.launch_template_name for item in found):
            raise ImageRefusal(IMAGE_BUILD_TEMPLATE_UNSAFE, "the build launch template was not found")
        read = aws.template_versions(build.launch_template_name, [build.launch_template_version], deadline=deadline)
        if len(read) != 1 or read[0].version != build.launch_template_version:
            raise ImageRefusal(IMAGE_BUILD_TEMPLATE_UNSAFE, "the build launch template version was not found")
        data = read[0].data
        ids, names, _ = _security_group_refs(data)
        groups = aws.security_groups(group_ids=ids, group_names=names, deadline=deadline)
        problems = _template_problems(data, groups)
        if problems:
            raise ImageRefusal(IMAGE_BUILD_TEMPLATE_UNSAFE, "unsafe properties: " + ", ".join(problems))
        return {
            "name": build.launch_template_name,
            "version": build.launch_template_version,
            "image_id": data["ImageId"],
            "volume_gib": _volume_gib(data),
        }

    def _decision(self, facts, digest, pin, now, force, active):
        last = facts.last_build
        failed = facts.last_failed
        return image.build_decision(
            digest=digest,
            pin_digest=pin.digest,
            now=now,
            last_build_started_at=last.created_at if last is not None else None,
            builds_last_day=facts.builds_last_day,
            control=facts.control,
            active=active,
            config=self._image,
            force=force,
            last_failed_digest=failed.basis_digest if failed is not None else None,
        )

    # -- plan --------------------------------------------------------------------
    def plan(self, *, force=False):
        """Say whether a build would start, and what a pass would delete. Writes nothing.

        The checks run in an order that keeps the promises of the design: the
        gate and the script (no network), then the forge (a 401 or 403 is
        ``IMAGE_SOURCE_FORBIDDEN`` before any provider call), then the provider.
        The state file is opened for reading only, and a missing file answers as a
        new one. A state that the caller opened is read as it is and left open:
        ``plan`` itself only reads, whichever way that connection was opened.
        ``force`` shows what a forced run would decide.
        """
        if not self._image.enabled:
            return {"decision": DISABLED}
        script = self._inputs()
        now = self._clock()
        deadline = now + PASS_DEADLINE_SECONDS
        settings = self._image.source
        source = self._source_factory()
        sha, files = self._read_basis(source, deadline)
        self._probe_archive(source, sha, deadline)
        digest = self._digest(files, script)
        aws = self._aws_factory()
        pin = self._pin_facts(aws, deadline)
        template = self._check_build_template(aws, deadline)
        size = self._user_data_bytes(script)
        builders = aws.builders(self._config.deployment, deadline=deadline)
        opened = not self._state.available
        # ``connect_readonly`` refuses a connection that is open for writing, and the caller's is read as it is.
        present = self._state.connect_readonly() if opened else True
        try:
            facts = _read_facts(self._state, self._config.deployment, now)
            decision = self._decision(facts, digest, pin, now, force, facts.active is not None or bool(builders))
            deletion = self._deletion_plan(aws, facts, now, deadline)
        finally:
            if opened:
                self._state.close()
        result = {
            "decision": decision["decision"],
            "reason": decision["reason"],
            "forced": force,
            "clear_control": decision["clear_control"],
            "source": {"branch": settings.branch, "sha": _hex12(sha), "protected": True, "basis_files": len(files)},
            "basis_digest": _hex12(digest),
            "pin": _pin_summary(pin),
            "script_sha256": image.script_sha256(script),
            "user_data": {"bytes": size, "limit": image.USER_DATA_LIMIT},
            "gate": {
                "configured": bool(self._image.warm.gate_command),
                "allow_no_gate": self._image.warm.allow_no_gate,
            },
            "build_template": template,
            "builders": [builder.instance_id for builder in builders],
            "state": {
                "present": present,
                "active_build": _summary(facts.active),
                "candidate": _summary(facts.candidate),
                "control": _control_summary(facts.control),
            },
            "deletion": deletion,
        }
        return result

    def _probe_archive(self, source, sha, deadline):
        """Read the first chunk of the archive: the plan tests the archive endpoint too."""
        chunks = source.archive(sha, self._image.source.max_archive_bytes, deadline=deadline)
        try:
            next(iter(chunks), None)
        finally:
            close = getattr(chunks, "close", None)
            if close is not None:
                close()

    def _user_data_bytes(self, script):
        """The size of the user data of a build, with a URL as long as a real presigned one and an owner."""
        url = "https://" + "x" * (SYNTHETIC_URL_CHARS - len("https://"))
        text = image.render_user_data(script, image.warm_exports(self._image, url, "0" * 64, "0" * 12))
        return len(text.encode("utf-8"))

    def _deletion_items(self, aws, facts, now, deadline, mode):
        """What the deletion rule selects for ``mode`` (the ``plan_deletions`` argument), from the state file's facts.

        The protected set is resolved first, and a refusal of any read or of the rule passes unchanged. A last read
        that returns at or after ``deadline`` refuses too (``DeadlineRefusal``): no plan is made from inputs that came
        after the cutoff. The first deletion call of a run reads the deadline again (``apply_deletions``).
        """
        protected = image_deletion.protected_set(
            aws,
            self._config_path,
            previous_pin=facts.previous_pin,
            promoted_pin=facts.promoted_pin,
            latest_pins=facts.latest_pins,
            pending_journal=facts.pending,
            candidate=facts.candidate,
            active=facts.active,
            deadline=deadline,
        )
        deployment = self._config.deployment
        images = aws.images(deployment, deadline=deadline)
        snapshots = aws.snapshots(deployment, deadline=deadline)
        if deadline is not None and self._clock() >= deadline:
            raise DeadlineRefusal("the deletion inventory")
        return image_deletion.plan_deletions(
            images,
            snapshots,
            protected,
            deployment=deployment,
            mode=mode,
            now=now,
            config=self._image,
            builds=facts.builds,
        )

    def _deletion_plan(self, aws, facts, now, deadline):
        """What the deletion rule would remove now, as a dry run: nothing is called."""
        try:
            plan = self._deletion_items(aws, facts, now, deadline, "all")
        except Refusal as refusal:
            return {"refused": refusal.reason}
        report = image_deletion.apply_deletions(aws, plan, apply=False)
        return {"items": report}

    # -- run ---------------------------------------------------------------------
    def run_pass(self, *, apply, force=False):
        """Run one bounded pass. Without ``apply`` this is ``plan``.

        With ``apply`` the pass takes the state file's writer lock (a pass that
        is already running gives ``IMAGE_STATE_LOCKED``) and releases it at the
        end. Once the inputs are validated, the lock and the connection end
        together, even for a state that the caller opened; a refusal before that
        point (such as ``IMAGE_GATE_REQUIRED``) leaves a caller's state to its
        caller. Without a gate command or the opt-out the pass is refused
        (``IMAGE_GATE_REQUIRED``) before any client is built, unless the state
        holds a build in flight or an archive deletion that a finished build
        owes. The pass then settles what the state holds and starts no build.
        With no build in flight at its start it is a cleanup pass: it runs the
        owed deletions and answers ``refused`` (``cleanup_only``). With a build
        in flight at its start it answers the verdict of that build (``building``,
        ``imaging``, ``candidate`` or ``failed``). It answers ``refused`` only for
        a launch it would make: a stage done again.
        """
        if not self._image.enabled:
            return {"decision": DISABLED}
        if not apply:
            return self.plan(force=force)
        script = self._inputs(apply=True)
        try:
            self._state.acquire_writer()  # before the writable open, which rolls back a hot journal
            self._state.connect()
            return _Pass(self, script, force).run()
        finally:
            # The lock and the writable connection end together: a connection kept without the lock could roll
            # back a journal that another writer left between passes. The next pass opens again under the lock.
            self._state.close()

    def run_until_done(self, *, force=False):
        """Repeat passes, with a fixed sleep between them, until the build is over.

        It applies: there is no dry form. ``force`` counts for the first pass
        only, because the passes after it resume the build that pass started.
        Each pass builds its own provider session. A build that is ``candidate``
        or ``failed``, or a pass with nothing in flight (a refusal, an unchanged
        digest), ends the loop with that pass's result. A pass that raises ends
        the loop too, and rerunning resumes the same build from the state file.
        The loop ends because every state in flight fails at the build deadline.
        """
        if not self._image.enabled:
            return {"decision": DISABLED}
        first = True
        while True:
            result = self.run_pass(apply=True, force=force and first)
            first = False
            if result["decision"] not in IN_PROGRESS:
                return result
            self._sleep(SUPERVISOR_SLEEP_SECONDS)


# -- one pass ------------------------------------------------------------------


class _Pass:
    """One apply pass. The state file's writer lock is held for its whole life."""

    def __init__(self, pipeline, script, force):
        self.p = pipeline
        self.s = pipeline._state
        self.cfg = pipeline._image
        self.dep = pipeline._config.deployment
        self.script = script
        self.force = force
        self.clock = pipeline._clock
        self.sleep = pipeline._sleep
        self.started_at = self.clock()
        #: The elapsed time of the pass, for the stray sweep only (``_reconcile``). A reading means nothing alone, and
        #: no deadline and no persisted time comes from it.
        self.monotonic = pipeline._monotonic
        self.started_monotonic = self.monotonic()
        self.deadline = self.started_at + PASS_DEADLINE_SECONDS
        self.poll_until = self.deadline - CLEANUP_RESERVE_SECONDS
        self.tele = _Telemetry(self.s.directory, self.dep, self.clock)
        self.aws = None
        self.source = None
        self.notes = []
        self.terminated_foreign = 0
        #: The builders that reconcile ended because their build is past its deadline.
        self.ended = set()
        #: True when the build must wait for the next pass: a launch whose outcome is unknown, or a stage that
        #: the pass deadline ended.
        self.hold = False
        #: The reason a check refused the start of a build, else ``None``. The pass then answers ``refused``.
        self.refused = None
        self.check = {}
        #: The reconcile summary of the result, which the owed tail adds its count to. It is not the result's until
        #: reconcile has made it.
        self.summary = self._reconcile_summary()
        #: True once the owed deletions ran: the cleanup-only pass runs them inside its own work.
        self.owed_done = False
        #: The ids of the rows whose archive delete this pass has attempted, whatever the outcome: the end of a build
        #: records its own, and ``_delete_owed`` skips them. The persisted ``archive_delete_seq`` orders the
        #: rows (``ImageState.archives_owed``).
        self.delete_attempted = set()

    def run(self):
        try:
            result = self._run()
        except BaseException as error:
            # The owed deletions, the counters and the metrics also belong to a pass that raised. A failure of
            # their own must not hide the failure that ended the pass. A cancellation (``KeyboardInterrupt``,
            # ``SystemExit``, ``CancelledError``: a ``BaseException`` that is no ``Exception``) starts no delete.
            try:
                if isinstance(error, Exception):
                    self._owed_tail()
                self._publish(checked=False)
            except Exception:  # noqa: BLE001 - the original error is re-raised below
                pass
            raise
        self._owed_tail()
        self._publish(checked=True)
        return result

    def _owed_tail(self):
        """The last step of every pass: the owed archive deletions, on the time that the pass's own work left.

        It runs after the work whether that returned or raised an ``Exception``, so a pass that ended on a refusal (an
        overdue build whose listing is denied, say) still retries them. It starts none while a build is active whose
        builder this pass has not ended (``_delete_owed``). A cancellation does not reach it (``run``).
        The counts of what it did, refused or deferred are written as an event, so they stay visible when no result
        is returned. It never changes the result or the error of the work: the
        count and the notes join the result that was built (``self.summary`` and ``self.notes`` are the objects
        in it), and a failure of its own is noted and goes no further. The cleanup-only pass ran its own.
        """
        if self.owed_done or self.aws is None:
            return
        try:
            self._delete_owed(self.summary)
        except Exception:  # noqa: BLE001 - the tail must not replace the result or the error of the pass
            self._note("archive:delete_tail_failed")
        finally:
            self._owed_event(self.summary)

    def _publish(self, *, checked):
        """Write the check time (after a pass that finished), the counters and the metrics."""
        now = self.clock()
        if checked:
            self.s.control_set(last_check_at=now)
        self.tele.save()
        self.tele.write_metrics(self.s, now)

    def _run(self):
        cleanup_only = self.p._gate_missing() and self.s.active_build(self.dep) is None
        if self.script is None and not cleanup_only:
            self.script = self.p._load_script()
        self.aws = self.p._aws_factory()
        if cleanup_only:
            return self._cleanup_only()
        reconcile = self._reconcile()
        self.summary = reconcile
        pin = self.p._pin_facts(self.aws, self.deadline)
        if pin.image_id is not None:
            self.s.pin_observe(pin.version, pin.image_id)
        self.tele.data["pin_image_created_at"] = pin.created_at
        build = self.s.active_build(self.dep)
        verdict = None
        if build is None and self.p._gate_missing():
            # The build that let this pass run without a gate is over by now (``ImagePipeline._inputs``), and a new
            # build needs a gate: the pass answers with the requirement and reads no forge file.
            self.refused = IMAGE_GATE_REQUIRED
        elif build is None:
            verdict, build = self._decide(pin)
        if build is not None and build.state in ACTIVE_STATES and not self.hold:
            build = self._advance(build)
        retention = self._retention()
        if self.refused is not None:
            # A check refused the start, which is no build and no failure: the answer is the refusal.
            build, verdict = None, {"decision": REFUSED, "reason": self.refused}
        if build is not None:
            decision = build.state
            reason = build.reason_code or None if build.state == "failed" else None
        else:
            decision, reason = verdict["decision"], verdict["reason"]
        self._check_event(decision, reason, build, pin)
        return {
            "decision": decision,
            "reason": reason,
            "forced": self.force,
            "build": _summary(build),
            "pin": _pin_summary(pin),
            "reconcile": reconcile,
            "retention": retention,
            "control": _control_summary(self.s.control_get()),
            "notes": self.notes,
        }

    def _cleanup_only(self):
        """The pass that runs without a gate and with no build in flight, only because a deletion is owed.

        It runs the bounded owed deletions and answers ``refused`` with ``IMAGE_GATE_REQUIRED``. It reads nothing
        else from the provider (no pin, no builders, no stray archives, no images, no retention) and nothing from the
        forge, so an unrelated refusal of those reads cannot hide the result. Without a gate, a pass with nothing in
        flight was refused before any client was built, so skipping them loses nothing. The result keeps its shape:
        the pin fields that were not read are ``None``, ``retention`` is ``None`` and ``cleanup_only`` is true.
        """
        summary = self._reconcile_summary()
        try:
            self._delete_owed(summary)
        finally:
            self._owed_event(summary)
        pin = _Pin(self.p._config.aws.launch_template_version, None, None, None)
        self.refused = IMAGE_GATE_REQUIRED
        self._check_event(REFUSED, IMAGE_GATE_REQUIRED, None, pin)
        return {
            "decision": REFUSED,
            "reason": IMAGE_GATE_REQUIRED,
            "forced": self.force,
            "build": None,
            "pin": _pin_summary(pin),
            "reconcile": summary,
            "retention": None,
            "control": _control_summary(self.s.control_get()),
            "notes": self.notes,
            #: Tells the caller that no pin was read: the command line stamps no pin evidence after this pass.
            "cleanup_only": True,
        }

    def _check_event(self, decision, reason, build, pin):
        self.tele.event(
            "image_check",
            decision=decision,
            reason=reason,
            forced=self.force,
            build_id=build.id if build is not None else None,
            pin_version=pin.version,
            pin_digest=_hex12(pin.digest),
            **self.check,
        )

    # -- reconcile ---------------------------------------------------------------
    def _sweep_over(self):
        """True once the pass is ``STRAY_SWEEP_SECONDS`` old by elapsed time on the monotonic clock.

        The adapter calls it where a stray delete starts (``ImageAws._check_deadline``), next to the wall-clock cutoff
        that it is given, so the one injected clock of the pass decides in both places.
        """
        return self.monotonic() - self.started_monotonic >= STRAY_SWEEP_SECONDS

    def _reconcile(self):
        """Clean up first, before any transition. Nothing here depends on the forge."""
        s, aws, dep = self.s, self.aws, self.dep
        now = self.clock()
        summary = self._reconcile_summary()
        active = s.active_build(dep)
        # The first step of the pass, before any read that can fail: the builder of a build that is past its
        # deadline goes. The state machine below ends the build itself, with the code of the deadline.
        self._end_overdue(active, now, summary)
        # The archives that finished builds still owe are not deleted here: a delete that times out would take
        # 30 seconds of the work that follows. ``_owed_tail`` runs them after it.
        # Builders. The state machine owns the active build's builder. Every
        # other builder is terminated. A builder tagged with the active build's
        # id that the row does not know yet is the one a crash between
        # ``RunInstances`` and the state write left behind: adopt it.
        foreign = []
        for builder in aws.builders(dep, deadline=self.deadline):
            owned = (
                active is not None
                and builder.tags.get(BUILD_ID_TAG) == active.id
                and active.builder_id in (None, builder.instance_id)
            )
            if not owned:
                foreign.append(builder.instance_id)
            elif active.builder_id is None:
                active = s.advance_build(active.id, builder_id=builder.instance_id)
                summary["builder_adopted"] = True
                self._end_overdue(active, now, summary)
        if foreign:
            # A termination ends spending, so no deadline holds it back (here and in ``_end_overdue``, ``_fail``).
            aws.terminate(foreign, deadline=None)
            summary["builders_terminated"] += len(foreign)
            self.terminated_foreign = len(foreign)
            self.tele.leak("builder", len(foreign))
        # Stray archives. A pass with an active build lists none: the listing asks for the account first, and either
        # call would delay or stop the pass that has to settle that build. A stray: not one that a finished build still
        # owes (whether or not the bound reached it in this pass: its retries and their timestamps belong to
        # ``_delete_owed``), and older than an hour. The listing is bounded by the pass deadline and ends before the
        # first delete, so the deletes have a bound of their own: none starts once the pass is ``STRAY_SWEEP_SECONDS`` old, whether the listing
        # returned late or the deletes before it were slow. Two clocks measure that age, and the first to reach it
        # stops the sweep: the wall clock (``sweep_until``) and elapsed time on the monotonic clock (``_sweep_over``),
        # because a wall clock that is stepped back would stretch the first. The adapter evaluates both where each
        # delete starts (``stop``), because time passes between this loop and that point; the read here is an early
        # stop that saves the call. A stray that the bound leaves is swept by a later pass.
        storage = self.cfg.storage
        keep = {row.archive_key for row in s.archives_owed(dep) if row.archive_bucket == storage.bucket}
        sweep_until = self.started_at + STRAY_SWEEP_SECONDS
        prefix = _archive_prefix(storage.prefix)
        strays = [] if active is not None else aws.list_objects(storage.bucket, prefix, deadline=self.deadline)
        for stored in strays:
            if stored.key in keep or stored.last_modified is None:
                continue
            if now - stored.last_modified <= STRAY_ARCHIVE_AGE_SECONDS:
                continue
            try:
                if self._sweep_over():
                    raise DeadlineRefusal("the stray sweep")
                aws.delete_object(storage.bucket, stored.key, deadline=sweep_until, stop=self._sweep_over)
            except DeadlineRefusal:
                self._note("archive:sweep_deferred")
                break
            except ProviderRefusal as refusal:
                summary["failures"].append(refusal.reason)
            else:
                summary["archives_deleted"] += 1
        self.tele.leak("archive", summary["archives_deleted"])
        # Images. One that carries the active build's id and that the row does
        # not know yet was created by a crash after ``CreateImage``, or by a call
        # that ended with an unknown outcome: adopt it.
        # A tagged image with no row at all is recorded, in whatever state it
        # is, and never verified or pinned. A later pass follows it.
        rows = {build.id: build for build in s.builds(dep)}
        for found in aws.images(dep, deadline=self.deadline):
            tags = found.tags
            build_id = tags.get(BUILD_ID_TAG)
            if tags.get(IMAGE_BUILD_TAG) != "true" or tags.get(DEPLOYMENT_TAG) != dep or not build_id:
                continue
            if active is not None and build_id == active.id:
                if active.state == "building" and active.image_id is None:
                    active = s.advance_build(active.id, image_id=found.image_id, state="imaging")
                    summary["image_adopted"] = True
                continue
            row = rows.get(build_id)
            if row is None:
                row = rows[build_id] = s.insert_orphan(
                    build_id=build_id,
                    deployment=dep,
                    basis_digest=tags.get(BASIS_DIGEST_TAG) or "",
                    source_sha=tags.get(SOURCE_SHA_TAG) or "",
                    image_id=found.image_id,
                    created_at=found.created_at if found.created_at is not None else 0.0,
                    reason_code=IMAGE_ORPHAN_RECORDED,
                )
                summary["images_recorded"] += 1
            if row.reason_code == IMAGE_ORPHAN_RECORDED:
                self._settle_orphan(row, found, now)
        # The images of failed builds, under the deletion rule: after the rows above are current and before
        # anything starts. The other paths run at the end of the pass.
        summary["failed_images"] = self._delete((image_deletion.FAILED,))
        if (
            summary["builders_terminated"]
            or summary["archives_deleted"]
            or summary["owed_archives_deleted"]
            or summary["images_recorded"]
            or summary["builder_adopted"]
            or summary["image_adopted"]
        ):
            self.tele.event(
                "image_reconciled",
                builders_terminated=summary["builders_terminated"],
                archives_deleted=summary["archives_deleted"],
                owed_archives_deleted=summary["owed_archives_deleted"],
                images_recorded=summary["images_recorded"],
                builder_adopted=summary["builder_adopted"],
                image_adopted=summary["image_adopted"],
                build_id=active.id if active is not None else None,
            )
        return summary

    @staticmethod
    def _reconcile_summary():
        return {
            "builders_terminated": 0,
            "archives_deleted": 0,
            "owed_archives_deleted": 0,
            "owed_archive_delete_failed": 0,
            "owed_archives_deferred": 0,
            "images_recorded": 0,
            "builder_adopted": False,
            "image_adopted": False,
            "failures": [],
        }

    def _delete_owed(self, summary):
        """Retry the owed archive deletions, within the bound of the pass.

        At most ``OWED_ARCHIVES_PER_PASS`` start, none once the pass deadline is less than
        ``OWED_DELETE_RESERVE_SECONDS`` away, and none while a build is active whose builder this pass has not ended
        (``_end_overdue``): the time of a delete would delay the next pass, which that build needs. No clock decides it,
        because a deadline can pass in any read and the wall clock can step back, and a build with no recorded builder
        may have one that the refused listing would have shown. The clock is read before each delete, and again after its owner check
        (``_delete_archive``), which can be the first use of the account and so take time, and once more by the adapter
        after it built its S3 client. ``ImageState.archives_owed`` lists the rows never tried first, then the
        least recently tried, so a deletion that stays refused cannot keep a newer row from its turn. A row whose
        delete this pass attempted (``delete_attempted``) is not tried again in it. The rows that the bound left, and
        the row whose owner check or client build ended inside the reserve, stay owed and are noted as
        ``archive:delete_deferred``.
        """
        self.owed_done = True
        # A row whose delete was attempted in this pass already, for instance at the end of its own build, is not
        # tried again. The set lives in memory, so a clock that moved does not decide it.
        rows = [row for row in self.s.archives_owed(self.dep) if row.id not in self.delete_attempted]
        build = self.s.active_build(self.dep)
        most = OWED_ARCHIVES_PER_PASS if build is None or build.builder_id in self.ended else 0
        cutoff = self.deadline - OWED_DELETE_RESERVE_SECONDS
        started = 0
        for index, owed in enumerate(rows):
            outcome = None
            if started < most and self.clock() < cutoff:
                started += 1
                outcome = self._delete_archive(owed, not_after=cutoff)
            if outcome is None:
                # No delete started: a build is in flight, the bound is met, or the owner check or the client build of this row ended inside
                # the reserve.
                self._note("archive:delete_deferred")
                summary["owed_archives_deferred"] += len(rows) - index
                break
            # Each outcome is counted as its attempt ends, so that a later attempt that raises (a state write that
            # fails, say) leaves the counts of the earlier ones for ``_owed_event``.
            if outcome:
                summary["owed_archives_deleted"] += 1
                self.tele.leak("archive", 1)
            else:
                summary["owed_archive_delete_failed"] += 1

    def _owed_event(self, summary):
        """The event of the owed deletions: counts only, never a key or a bucket. Nothing is written for none.

        It runs in a ``finally`` after the deletions, so it never raises: a failure of its own is noted, and cannot
        replace the error that the deletions or the pass ended on.
        """
        counts = (
            summary["owed_archives_deleted"],
            summary["owed_archive_delete_failed"],
            summary["owed_archives_deferred"],
        )
        if not any(counts):
            return
        try:
            self.tele.event(
                "image_reconciled",
                builders_terminated=0,
                archives_deleted=0,
                owed_archives_deleted=counts[0],
                owed_archive_delete_failed=counts[1],
                owed_archives_deferred=counts[2],
                images_recorded=0,
                builder_adopted=False,
                image_adopted=False,
                build_id=None,
            )
        except Exception:  # noqa: BLE001 - see the docstring
            self._note("archive:delete_tail_failed")

    def _note(self, note):
        if note not in self.notes:
            self.notes.append(note)

    def _end_overdue(self, build, now, summary):
        """Terminate the builder of an active build whose deadline has come, once per pass.

        A refusal is reported and the pass goes on: ``_fail`` asks again when the state machine ends the build.
        """
        if build is None or build.builder_id is None or build.builder_id in self.ended or now < build.deadline_at:
            return
        try:
            self.aws.terminate([build.builder_id], deadline=None)
        except ProviderRefusal as refusal:
            summary["failures"].append(refusal.reason)
            return
        self.ended.add(build.builder_id)
        summary["builders_terminated"] += 1

    def _settle_orphan(self, row, found, now):
        """Follow a recorded orphan image after it was recorded.

        An image that is ``available`` is noted as such and stays an unverified candidate. One that is not
        available, once it is older than the orphan hold (it failed, or it stayed pending), is marked failed,
        so that the failed-build path removes it: the orphan path did that before every tagged image had a
        row. A younger image, or one with no known age, is kept and only its state is noted. The reason code
        stays, so the row is never taken for a build of ours that failed.
        """
        if row.state != "candidate":
            return
        if found.state == "available":
            if row.image_state != "available":
                self.s.advance_build(row.id, image_state="available")
            return
        held = found.created_at is None or now - found.created_at <= image_deletion.ORPHAN_AGE_SECONDS
        if not held:
            self.s.advance_build(row.id, state="failed", image_state=found.state)
        elif row.image_state != found.state:
            self.s.advance_build(row.id, image_state=found.state)

    # -- decide and start --------------------------------------------------------
    def _source(self):
        if self.source is None:
            self.source = self.p._source_factory()
        return self.source

    def _decide(self, pin):
        """Read the forge, apply the trigger rules and, when a build is due, start it."""
        now = self.clock()
        sha, files = self.p._read_basis(self._source(), self.deadline)
        hashes = image.file_hashes(files)
        digest = self.p._digest_from_hashes(hashes, self.script)
        facts = _read_facts(self.s, self.dep, now)
        # A builder that reconcile just terminated still counts as active for this
        # pass: the next pass starts clean, and a lost state file cannot start a
        # build on top of the one it forgot.
        decision = self.p._decision(facts, digest, pin, now, self.force, self.terminated_foreign > 0)
        self.check = {"digest": _hex12(digest), "source_sha": _hex12(sha)}
        if decision["clear_control"]:
            self.s.control_set(blocked=False, cooldown_until=None)
        if not decision["start"]:
            return decision, None
        return decision, self._start(sha, digest, hashes)

    def _start(self, sha, digest, hashes):
        """The start sequence. The checks that can refuse come first and the row before any provider call that costs.

        The result is the build, or ``None`` when a check refused the start: nothing was written then. ``hashes`` are
        the hashes of the basis files that gave ``digest``: the row keeps them, so a stage that is done again reads
        no file. ``_run`` never starts a build without a gate, so ``_start_refusal`` holds the gate requirement only
        as the guard of every launch.

        A deadline decides before the outcome of any call that took time (``_deadline_first``), here as in the
        restage and the launch: the template read, the lookup of the credential and the listing of the builders each
        take time, and the session ages during them. No row exists yet, so only the pass deadline can have passed, and
        the pass ends on it (``DeadlineRefusal``) instead of answering ``refused`` for a credential that a late call
        aged, and instead of inserting a row on a listing that came back after the deadline.
        """
        s, aws, cfg = self.s, self.aws, self.cfg
        with self._deadline_first():
            self.p._check_build_template(aws, self.deadline)
        reason = self._start_refusal()
        if reason is not None:
            self.refused = reason
            return None
        now = self.clock()
        build_id, token = str(uuid.uuid4()), str(uuid.uuid4())
        build = s.insert_build(
            build_id=build_id,
            deployment=self.dep,
            client_token=token,
            basis_digest=digest,
            source_sha=sha,
            basis_file_hashes=hashes,
            deadline_at=image.build_deadline(now, cfg),
            script_sha256=image.script_sha256(self.script),
            gate_configured=int(bool(cfg.warm.gate_command)),
        )
        return self._stage(build)

    def _start_refusal(self, build=None):
        """The reason a launch is refused now, or ``None``. None of the checks reads the forge or spends anything.

        The gate requirement is the first. A pass that settles a build in flight runs without a gate command or the
        opt-out (``ImagePipeline._inputs``), and a launch needs one of them, whether the build is new or a stage that
        is done again.

        The lookup of the account, the one of the credential and the listing of the builders take time, so a deadline
        decides before their outcome (``_deadline_first``, ``_check_no_builder``): a deadline that has passed is raised
        instead of a reason (a listing that shows a builder excepted), and ``None`` means that neither had passed when
        the last check returned. ``build`` is the row of a stage that is done again, or ``None`` before a row exists,
        when only the pass deadline applies.
        """
        if self.p._gate_missing():
            return IMAGE_GATE_REQUIRED
        try:
            with self._deadline_first(build):
                # The stage names the account. A refusal of its lookup ends the pass: no row is inserted, and one that
                # exists stays for the next pass.
                self.aws.account_id(deadline=self._cutoff(build))
                self.aws.check_credential_life(self.cfg.source.presign_seconds, deadline=self._cutoff(build))
            self._check_no_builder(build)
        except Refusal as refusal:
            if refusal.reason in START_REFUSALS:
                return refusal.reason
            raise
        return None

    def _check_no_builder(self, build=None):
        """Single-flight at the provider: refuse while any builder of this deployment exists.

        A listing that shows a builder is refused (``IMAGE_BUILD_ALREADY_ACTIVE``) whenever it returns: the order of
        that refusal and a deadline is open (issue #232). The other outcomes of the listing took time like any call, so
        both deadlines are read before the pipeline acts on them (``_refuse_past_a_deadline``). An empty listing
        inserts no row, uploads nothing and launches no builder after a deadline, and a refusal of the listing (the
        provider's, or the pass deadline's) ends no row and no pass with its own code after one.
        """
        try:
            found = self.aws.builders(self.dep, deadline=self._cutoff(build))
        except Refusal:
            self._refuse_past_a_deadline(build)
            raise
        if found:
            raise ImageRefusal(IMAGE_BUILD_ALREADY_ACTIVE)
        self._refuse_past_a_deadline(build)

    def _stage(self, build, restage=False):
        """Stage the archive and launch the builder, and settle every way that can end short of a launch.

        A staging bucket that S3 refuses (``IMAGE_STAGING_BUCKET_DENIED``: the bucket is owned by another account,
        or the role may not use it) or that does not exist (``IMAGE_STAGING_BUCKET_MISSING``) ends a restage as a
        refused start: the row records the bucket of its earlier stage, which a rotation may have released or
        removed, and the next pass inserts a row for the configured one. For a new row it is a failed build and
        counts, so that a configured bucket that is refused or missing ends in the cooldown and the block instead
        of in one row per pass.

        The pass deadline ends the stage without ending the build, unless the build deadline has passed too
        (``_settle_a_cut_stage``).
        """
        try:
            return self._stage_and_launch(build)
        except DeadlineRefusal:
            return self._settle_a_cut_stage(build)
        except Refusal as refusal:
            if refusal.reason in START_REFUSALS or (restage and refusal.reason in STAGING_BUCKET_REFUSALS):
                return self._end_refused(build, refusal.reason)
            # Nothing was launched: a launch whose outcome is unknown is handled inside ``_stage_and_launch`` and
            # does not come here.
            return self._fail(build, refusal.reason, builder_alive=False)

    def _settle_a_cut_stage(self, build):
        """Settle a build whose stage the pass deadline cut before a builder was launched.

        The cut can fall wherever a call of the stage has returned (``_deadline_first``) or the adapter refused to start
        one. The row stays ``building`` with no builder and no staged archive, and the next pass stages it again
        (``_restage``). A build that is out of time ends here instead, in the pass that sees it: ``CONSOLE_BLIND``, and
        ``_fail`` deletes the archive that the row names. The pass deadline never decides before the build deadline.
        """
        if self.clock() >= build.deadline_at:
            return self._fail(build, image_console.CONSOLE_BLIND, builder_alive=False)
        self.notes.append("pass_deadline_exceeded")
        self.hold = True
        return self.s.build(build.id)

    def _restage(self, build):
        """Stage again a build that has no builder and no staged archive, because the pass deadline ended its stage.

        The key and the bucket are the recorded ones (``_stage_and_launch``), so the new archive replaces whatever the
        earlier stage left, even when the configured prefix or bucket has changed since.

        Three checks of a start run again first, because each can have changed since the row was written. The inputs
        (``_check_inputs_unchanged``) must still give the digest that the row was inserted under, because that digest
        tags the image. The gate requirement comes next, before the template is read, so that no template refusal masks
        it: the digest does not hold the opt-out, so a row inserted under it gives the same digest once it is gone. The
        build template is read last, because the rules of its groups can change between two passes. Changed inputs, a
        missing gate or an unsafe template end the row as a refused start (``_end_refused``): ``failed`` with its code,
        no failure counted, and the next pass decides from the new inputs. Damaged recorded hashes are raised
        (``IMAGE_STATE_UNREADABLE``) and leave the row. The other checks of a launch (``_start_refusal``) run last.

        The pass reaches these checks after reads that took time, the pin read of ``_run`` among them, so all three run
        inside ``_deadline_first``: a deadline that has passed when they return decides before their outcome. At or
        after the build deadline the build fails ``CONSOLE_BLIND`` and ``_fail`` deletes the archive that the row names;
        at or after the pass deadline the row stays for the next pass (``_settle_a_cut_stage``). The reads of the
        template take the earlier deadline (``_cutoff``). A listing that shows a builder is the exception: it is refused
        whenever it returns (``_check_no_builder``, issue #232).
        """
        try:
            with self._deadline_first(build):
                self._check_inputs_unchanged(build)
                if self.p._gate_missing():
                    raise ImageRefusal(IMAGE_GATE_REQUIRED)
                self.p._check_build_template(self.aws, self._cutoff(build))
        except DeadlineRefusal:
            return self._settle_a_cut_stage(build)
        except ImageRefusal as refusal:
            if refusal.reason == image_console.CONSOLE_BLIND:
                # The build deadline had passed when the checks returned, and it decides before any of their refusals.
                return self._fail(build, refusal.reason, builder_alive=False)
            return self._end_refused(build, refusal.reason)
        try:
            reason = self._start_refusal(build)
        except DeadlineRefusal:
            return self._settle_a_cut_stage(build)
        except ImageRefusal as refusal:
            # The build deadline (``_start_refusal`` returns the refusals of a start): ``_stage`` ends it the same way.
            return self._fail(build, refusal.reason, builder_alive=False)
        if reason is not None:
            return self._end_refused(build, reason)
        return self._stage(build, restage=True)

    def _check_inputs_unchanged(self, build):
        """Refuse with ``IMAGE_INPUTS_CHANGED`` unless the inputs of ``build`` still give the digest of its row.

        ``_decide`` hashed the files at the branch head, the warm settings and the script into that digest, and the
        row kept the hash of each file. The files at that commit never change, so this reads none: it takes the
        recorded hashes, and it gives the digest again with the settings and the script as this pass reads them.
        The paths are compared first, because the hashes cannot show a path that the configuration has gained or
        lost since: a changed set of basis paths counts as changed inputs.

        A row with no valid recorded hashes is damaged state (``IMAGE_STATE_UNREADABLE``, raised by
        ``build_file_hashes``), never read from the forge instead: every row that a build made has them.
        """
        hashes = build_file_hashes(build)
        if set(hashes) != set(self.cfg.source.basis_paths):
            raise ImageRefusal(IMAGE_INPUTS_CHANGED, "the basis paths changed since the row was written")
        if self.p._digest_from_hashes(hashes, self.script) != build.basis_digest:
            raise ImageRefusal(IMAGE_INPUTS_CHANGED, "the inputs of the build changed since its row was written")

    def _end_refused(self, build, reason):
        """End a build whose start or restage a check refused: drop its archive and count no failure.

        Nothing was launched, so the row is no failed build: the cooldown, the failure count and the block stay as
        they were. The row ends as ``failed`` with the refusal's code, because the one-active index needs it to end.
        """
        build = self.s.advance_build(build.id, state="failed", reason_code=reason)
        self._delete_archive(build)
        self.refused = reason
        return build

    def _stage_and_launch(self, build):
        s, aws, cfg = self.s, self.aws, self.cfg
        if not (build.archive_key and build.archive_bucket):
            # The first stage of the row. The bucket, the key and the account that owns the bucket (the account of
            # this identity) go into the row before the upload starts, so that a pass that stops anywhere after it
            # leaves an object that the row names. A stage that is done again finds them in the row and uses them,
            # whatever the configuration says by then.
            build = s.advance_build(
                build.id,
                archive_bucket=cfg.storage.bucket,
                archive_owner=aws.account_id(deadline=self._cutoff(build)),
                archive_key=f"{_archive_prefix(cfg.storage.prefix)}{build.id}.tar.gz",
            )
        else:
            self._check_archive_owner(build, deadline=self._cutoff(build))
        chunks = self._source().archive(build.source_sha, cfg.source.max_archive_bytes, deadline=self._cutoff(build))
        try:
            # The upload takes time, and so does the refusal that S3 or the forge can end it with. Both deadlines are
            # read once it has returned (``_deadline_first``): a deadline that has passed decides before the outcome,
            # and the launch begins only when neither has. The row has no archive hash yet, so a stage that a deadline
            # cut here is not staged.
            with self._deadline_first(build):
                upload = aws.put_archive(
                    build.archive_bucket,
                    build.archive_key,
                    chunks,
                    max_bytes=cfg.source.max_archive_bytes,
                    deadline=self._cutoff(build),
                    owner=build.archive_owner,
                )
        finally:
            close = getattr(chunks, "close", None)
            if close is not None:
                close()
        # ``_launch`` renders the gate command into the user data from ``cfg``, so the row records the gate of this
        # launch before it happens. A stage that is done again gets here only when the inputs still give the digest of
        # the row, the gate command among them, so this writes the value the row already has, and repairs a row that
        # lost it.
        build = s.advance_build(
            build.id, archive_sha256=upload.sha256, gate_configured=int(bool(cfg.warm.gate_command))
        )
        try:
            instance_id = self._launch(build, upload)
        except DeadlineRefusal:
            # The pass ran out of time before the launch call, so no builder was launched: the row goes back to
            # "not staged" and the next pass stages again (``_stage`` ends it instead when the build is out of time
            # too). The key stays, so the end of the build deletes the object.
            s.advance_build(build.id, archive_sha256=None)
            raise
        if instance_id is None:
            self.notes.append("run_builder:uncertain")
            self.hold = True
            return build
        build = s.advance_build(build.id, builder_id=instance_id)
        self.tele.event(
            "image_build_started",
            build_id=build.id,
            builder_id=instance_id,
            digest=_hex12(build.basis_digest),
            source_sha=_hex12(build.source_sha),
            forced=self.force,
            deadline_at=build.deadline_at,
        )
        return build

    def _check_archive_owner(self, build, *, deadline=None):
        """Refuse with ``IMAGE_STAGING_OWNER_CHANGED`` unless the row's owner is the account of this session.

        The recorded bucket name may exist in the account that this identity is in now, and it is not the bucket
        that the row staged to. A row with no recorded owner is refused too. The detail holds no account number. A
        lookup of the account does not start at or after ``deadline`` (``ImageAws.account_id``).
        """
        if build.archive_owner != self.aws.account_id(deadline=deadline):
            raise ProviderRefusal(
                IMAGE_STAGING_OWNER_CHANGED, "the account of the archive's bucket is not the account of this session"
            )

    def _refuse_past_a_deadline(self, build=None):
        """Refuse a step that would start, or an outcome that would be acted on, at or after either deadline.

        The build deadline decides first. At or after it the refusal is ``CONSOLE_BLIND``, the code of a console that
        never showed anything: ``_stage`` and ``_restage`` end the build with it, and ``_fail`` deletes the archive that
        the row names. Otherwise, at or after the pass deadline, it is a ``DeadlineRefusal``: with a row the stage was
        cut and no builder was launched, so the row waits for the next pass to stage it again
        (``_settle_a_cut_stage``), and before a row exists the pass ends on the deadline. ``build`` is ``None`` before a
        row exists, and only the pass deadline applies then. One reading of the clock decides both.
        """
        now = self.clock()
        if build is not None and now >= build.deadline_at:
            raise ImageRefusal(image_console.CONSOLE_BLIND)
        if now >= self.deadline:
            raise DeadlineRefusal("the start of a build")

    def _cutoff(self, build=None):
        """The deadline that a call of a stage hands the adapter: the earlier of the pass and the build deadline.

        A call that returns after the build deadline is then followed by no later call of the stage, and
        ``_deadline_first`` ends the build ``CONSOLE_BLIND``. Before a row exists only the pass deadline applies.
        """
        return self.deadline if build is None else min(self.deadline, build.deadline_at)

    @contextmanager
    def _deadline_first(self, build=None):
        """Run a call that can take time, then read both deadlines before the pipeline acts on what it produced.

        This is the one rule of the start, the restage and the launch. A call that returns late (a read of the
        template, a lookup of the credential, the upload, the presign) took time that the checks before it did not see,
        so what it produced is the answer of a pass, or of a build, that can be out of time. The deadlines are read
        again once the call has returned (``_refuse_past_a_deadline``, the build deadline first), whether it returned a
        result or a refusal: a deadline that has passed decides, and the refusal of the call
        (``IMAGE_CREDENTIAL_SHORT``, an unsafe template, a bucket that S3 refused) is not acted on, as a result is not
        either. With no deadline passed, a refusal goes on as it was raised.

        Two things are not read this way, because nothing is gained by it. The answer of the launch call itself: a
        builder that it started must be recorded, and a refusal of it ends the row by the provider's code. The result
        of a listing that shows a builder (``_check_no_builder``). The lookup of the account that owns the bucket
        (``account_id``) takes no time in a stage: ``_start_refusal`` asked before it, and the adapter keeps the answer.
        """
        try:
            yield
        except Refusal:
            self._refuse_past_a_deadline(build)
            raise
        self._refuse_past_a_deadline(build)

    def _launch(self, build, upload):
        """Presign, render, check the tags and launch. The URL and the user data live only here.

        The result is the builder's id, or ``None`` when ``RunInstances`` ended
        with an unknown outcome: the builder may exist, and the next pass adopts
        it by its build-id tag or fails the build.

        A deadline decides before the outcome of any call that took time, here as in ``_start`` and ``_restage``
        (``_deadline_first``). The presign takes time, and the session can age during it so that it refuses
        ``IMAGE_CREDENTIAL_SHORT``, which would end the row as a refused start (``_stage``). So both deadlines are read
        when the presign has returned, whether it answered or refused, and again when the listing of the builders that
        follows has returned (``_check_no_builder``), right before the launch call, and the adapter reads the earlier
        of the two where the launch call starts (``ImageAws._check_deadline``). At or after the build deadline the
        launch is refused with ``CONSOLE_BLIND``; at or after the pass deadline with ``DeadlineRefusal``, and the row
        waits for the next pass (``_settle_a_cut_stage``). A build that is out of time when the presign returns starts
        no listing. The answer of the launch call is never read this way: a builder that it started is recorded, and a
        refusal ends the row by its own code.
        """
        aws, cfg = self.aws, self.cfg
        with self._deadline_first(build):
            url = aws.presign_get(
                build.archive_bucket,
                upload.key,
                cfg.source.presign_seconds,
                deadline=self._cutoff(build),
                owner=build.archive_owner,
            )
        exports = image.warm_exports(cfg, url, upload.sha256, build.archive_owner)
        user_data = image.render_user_data(self.script, exports)
        self._check_no_builder(build)
        try:
            return aws.run_builder(
                template_name=cfg.build.launch_template_name,
                template_version=cfg.build.launch_template_version,
                deployment=self.dep,
                build_id=build.id,
                expires_at=build.deadline_at,
                user_data=user_data,
                client_token=build.client_token,
                deadline=self._cutoff(build),
            )
        except ProviderRefusal as refusal:
            if refusal.uncertain:
                return None
            raise

    # -- advance -----------------------------------------------------------------
    def _advance(self, build):
        try:
            if build.state == "building":
                build = self._building(build)
            if build.state == "imaging":
                build = self._imaging(build)
        except DeadlineRefusal:
            # The pass ran out of time inside a read. Nothing is lost: the next
            # pass resumes from whatever the row says.
            self.notes.append("pass_deadline_exceeded")
            build = self.s.build(build.id)
        return build

    def _wait(self):
        """Sleep one poll interval if the pass can still use it. False means the pass must end."""
        if self.clock() + CONSOLE_POLL_SECONDS > self.poll_until:
            return False
        self.sleep(CONSOLE_POLL_SECONDS)
        return True

    def _building(self, build):
        if build.builder_id is None and build.archive_sha256 is None:
            # The pass deadline ended the stage before a builder was launched: stage it again.
            build = self._restage(build)
            if build.state != "building" or build.builder_id is None:
                return build
        if build.builder_id is None or build.archive_sha256 is None:
            return self._fail(build, IMAGE_BUILDER_GONE, builder_alive=False)
        while True:
            now = self.clock()
            found = self.aws.instances([build.builder_id], deadline=self.deadline)
            alive = any(item.instance_id == build.builder_id and item.state in BUILDER_STATES for item in found)
            if not alive and now - build.updated_at < BUILDER_VISIBILITY_GRACE_SECONDS:
                alive = True  # a builder that was just recorded may not be listed yet
            if build.builder_id in self.ended:
                alive = False  # reconcile ended it at the deadline, whatever the provider still lists
            try:
                console = self.aws.console_output([build.builder_id], deadline=self.deadline).get(build.builder_id)
            except ProviderRefusal as refusal:
                # An unreadable console is a blind one. Before the build deadline the pass refuses and the next pass
                # reads again. At or after it, the build ends ``CONSOLE_BLIND`` here, as an empty console does at the
                # deadline. The one clock reading decides both, so a clock that steps back cannot change the verdict.
                if self.clock() < build.deadline_at:
                    raise
                self.notes.append(f"console_read:{refusal.reason}")
                return self._fail(build, image_console.CONSOLE_BLIND)
            # The reads above can take time. Every check below, and the latency, use the time after the last of them.
            now = self.clock()
            marker = image_console.read_marker(console, build.archive_sha256)
            outcome = marker["outcome"]
            if outcome == image_console.READY:
                self.tele.data["console_latency_seconds"] = max(0.0, now - build.created_at)
                self.tele.event(
                    "image_marker_seen",
                    build_id=build.id,
                    builder_id=build.builder_id,
                    latency_seconds=max(0.0, now - build.created_at),
                )
                if not alive:
                    return self._fail(build, IMAGE_BUILDER_GONE, console, builder_alive=False)
                if now >= build.deadline_at:
                    # Reconcile ends an overdue builder first, so a builder that is alive here is one it could not
                    # end, or one that the deadline overtook during this pass. The build is out of time and
                    # ``CreateImage`` is never called past the deadline. ``_fail`` ends the builder.
                    return self._fail(build, image_console.MARKER_TIMEOUT, console)
                return self._create_image(build, console)
            if outcome in (image_console.FAILED, image_console.MISMATCH):
                return self._fail(build, marker["reason"], console)
            # A build past its deadline ends with the deadline code, whatever became of its builder:
            # reconcile ends an overdue builder first.
            if now >= build.deadline_at:
                return self._fail(build, image_console.deadline_reason(outcome), console)
            if not alive:
                return self._fail(build, IMAGE_BUILDER_GONE, console, builder_alive=False)
            if not self._wait():
                return build

    def _create_image(self, build, console):
        """``CreateImage`` in the pass that first sees the marker, before any step that is not a read.

        An earlier call can have ended with an unknown outcome and made the image, which the provider may not list
        yet. So the image is looked up by this build's tags first, and an image that is there is adopted instead of
        asked for again. The name is the build's id and nothing else, so a call that goes out while the image exists
        unlisted is refused by the provider as a duplicate name. That refusal is as uncertain as any other, and the
        next pass looks again: the name is never changed.

        The clock is read after the last read, and again by the adapter where the call starts
        (``ImageAws._check_deadline``), and the call is never made at or after the build deadline. The build then
        fails as a marker that came too late, and ``_fail`` ends the builder.
        """
        found = self._find_image(build)
        if found is not None:
            return self._record_image(build, found)
        tags = {
            SOURCE_SHA_TAG: build.source_sha,
            SCRIPT_SHA_TAG: build.script_sha256 or image.script_sha256(self.script),
        }
        base_image = self._base_image()
        if base_image is not None:
            tags[BASE_IMAGE_TAG] = base_image
        if self.clock() >= build.deadline_at:
            return self._fail(build, image_console.MARKER_TIMEOUT, console)
        try:
            image_id = self.aws.create_image(
                build.builder_id,
                f"ci-burst-{_safe_name(self.dep)}-{build.id}",
                deployment=self.dep,
                build_id=build.id,
                basis_digest=build.basis_digest,
                deadline=build.deadline_at,
                extra_tags=tags,
            )
        except DeadlineRefusal:
            return self._fail(build, image_console.MARKER_TIMEOUT, console)
        except ProviderRefusal as refusal:
            # An unknown outcome may have made the image, so before the deadline the row stays as it is. The next
            # pass adopts the image when the provider lists it, and else asks again under the same name, which the
            # provider refuses when the image exists. A definite refusal, or an unknown outcome that outlived the
            # deadline, is the build's verdict, and an image that shows up late carries the failed build's id: the
            # deletion rule removes it as the image of a failed build.
            if refusal.uncertain and self.clock() < build.deadline_at:
                self.notes.append(f"create_image:{refusal.reason}")
                return build
            return self._fail(build, refusal.reason, console)
        return self._record_image(build, image_id)

    def _record_image(self, build, image_id):
        """Write down the image of the build, made now or found, and move the build to ``imaging``."""
        build = self.s.advance_build(build.id, image_id=image_id, state="imaging")
        self.tele.event("image_created", build_id=build.id, builder_id=build.builder_id, image_id=image_id)
        return build

    def _find_image(self, build):
        """The id of the image that already carries this build's tags, or ``None``.

        A refused read, the pass deadline included, never delays ``CreateImage``: the pass notes
        ``image_lookup:<reason>`` and goes on as if it had found no image. That is safe, because the image's name
        is the build's and the provider refuses a second image under it.
        """
        try:
            listed = self.aws.images(self.dep, deadline=self.deadline)
        except Refusal as refusal:
            self.notes.append(f"image_lookup:{refusal.reason}")
            return None
        for found in listed:
            tags = found.tags
            if (
                tags.get(IMAGE_BUILD_TAG) == "true"
                and tags.get(DEPLOYMENT_TAG) == self.dep
                and tags.get(BUILD_ID_TAG) == build.id
            ):
                return found.image_id
        return None

    def _base_image(self):
        """The cold base image of the builder: the image its (immutable) template version names.

        A refused read, the pass deadline included, never delays ``CreateImage``: the image is created without the
        tag and the pass notes ``base_image:<reason>``.
        """
        settings = self.cfg.build
        try:
            read = self.aws.template_versions(
                settings.launch_template_name, [settings.launch_template_version], deadline=self.deadline
            )
        except Refusal as refusal:
            self.notes.append(f"base_image:{refusal.reason}")
            return None
        image_id = read[0].data.get("ImageId") if len(read) == 1 else None
        return image_id if isinstance(image_id, str) and image_id.startswith("ami-") else None

    def _imaging(self, build):
        while True:
            now = self.clock()
            found = self.aws.image(build.image_id, deadline=self.deadline)
            name = found.state if found is not None else None
            if name == "available":
                return self._complete(build)
            if name in _IMAGE_FAILED_STATES:
                return self._fail(build, IMAGE_NOT_AVAILABLE)
            if now >= build.deadline_at:
                return self._fail(build, IMAGE_NOT_AVAILABLE)
            if not self._wait():
                return build

    def _complete(self, build):
        """The image is available: end the builder, then create and check the candidate version."""
        if build.builder_id is not None:
            found = self.aws.instances([build.builder_id], deadline=self.deadline)
            if any(item.instance_id == build.builder_id and item.state in BUILDER_STATES for item in found):
                self.aws.terminate([build.builder_id], deadline=None)
        if build.source_template is None or build.source_region is None or build.source_pin is None:
            # The token of the version is the build's, so every request under it names the template and the pin
            # recorded here, and the row records the Region that the first one goes to. A template, Region or pin
            # that changed later leaves the candidate refused at promotion (``PIN_MOVED``). The values are recorded
            # only while the pass deadline has not passed, so a pass out of time records nothing. The record must
            # precede the first request, so a stop between the two can still leave values with no request sent; a
            # pin moved after that ends in ``PIN_MOVED`` and a new build, so that state fails closed.
            if self.clock() >= self.deadline:
                raise DeadlineRefusal("the first version request")
            settings = self.p._config.aws
            build = self.s.advance_build(
                build.id,
                source_template=settings.launch_template_name,
                source_region=settings.region,
                source_pin=settings.launch_template_version,
            )
        try:
            outcome = create_candidate_version(
                self.aws,
                template_name=build.source_template,
                source_pin=build.source_pin,
                image_id=build.image_id,
                build_id=build.id,
                basis_digest=build.basis_digest,
                client_token=f"{build.client_token}-v",
                deadline=self.deadline,
            )
        except ProviderRefusal as refusal:
            # The version may exist already. The next pass asks again with the
            # same token and gets the same version, so no rebuild is needed.
            if self.clock() >= build.deadline_at:
                return self._fail(build, refusal.reason, builder_alive=False)
            self.notes.append(f"create_version:{refusal.reason}")
            return build
        if outcome["drift"] == TEMPLATE_DRIFT:
            return self._fail(
                build,
                TEMPLATE_DRIFT,
                builder_alive=False,
                drift_fields=",".join(outcome["fields"]),
                template_version=outcome["version"],
                drift_result=TEMPLATE_DRIFT,
            )
        return self._succeed(build, outcome["version"])

    # -- terminal states -----------------------------------------------------------
    def _succeed(self, build, version):
        s, now = self.s, self.clock()
        # The evidence is the launched build's, never the gate that the configuration holds now: the file may have
        # changed since the launch. The builder prints its ready marker only after its gate command passed, so a
        # build that launched with a gate passed it. Only the integer 1 on the row shows that a gate ran: a row that
        # records nothing, or any other value, shows that none did.
        gate = 1 if type(build.gate_configured) is int and build.gate_configured == 1 else 0
        with s.transaction():
            build = s.advance_build(
                build.id,
                state="candidate",
                template_version=version,
                drift_result=CLEAN,
                template_version_exists=1,
                image_state="available",
                script_sha256=build.script_sha256 or image.script_sha256(self.script),
                gate_configured=gate,
                gate_passed=gate,
                verified_at=now,
            )
            self._write_control(image.record_success(s.control_get()))
        self._delete_archive(build)
        self.tele.outcome("candidate", build, now)
        self.tele.event(
            "image_candidate_ready",
            build_id=build.id,
            image_id=build.image_id,
            template_version=version,
            digest=_hex12(build.basis_digest),
            duration_seconds=max(0.0, now - build.created_at),
        )
        return build

    def _fail(self, build, reason, console=None, *, builder_alive=True, drift_fields=None, **fields):
        """End a build as failed: stop its builder, record the verdict and the failure, drop the archive.

        ``fields`` are columns of the build row. ``drift_fields`` names the
        template fields that drifted and goes into the event only.
        """
        s, now = self.s, self.clock()
        if builder_alive and build.builder_id is not None and build.builder_id not in self.ended:
            try:
                self.aws.terminate([build.builder_id], deadline=None)
            except ProviderRefusal:
                # The build is over either way. The builder is no longer the
                # active build's, so the next pass's reconcile terminates it.
                self.notes.append("terminate:failed")
        with s.transaction():
            build = s.advance_build(build.id, state="failed", reason_code=reason, **fields)
            recorded = image.record_failure(s.control_get(), now, self.cfg)
            self._write_control(recorded["control"])
        self._delete_archive(build)
        self.tele.outcome("failed", build, now)
        self.tele.event(
            "image_build_failed",
            build_id=build.id,
            reason=reason,
            image_id=build.image_id,
            digest=_hex12(build.basis_digest),
            duration_seconds=max(0.0, now - build.created_at),
            drift_fields=drift_fields,
            framed_tail=_mask_archive(image_console.framed_tail(console), build.archive_key),
        )
        if recorded["newly_blocked"]:
            self.tele.event(
                "image_blocked", consecutive_failures=recorded["control"].consecutive_failures, build_id=build.id
            )
        return build

    def _write_control(self, control):
        self.s.control_set(
            consecutive_failures=control.consecutive_failures,
            cooldown_until=control.cooldown_until,
            blocked=control.blocked,
        )

    def _delete_archive(self, build, *, not_after=None):
        """Delete the archive that the row names, at the bucket and the key it recorded, and record the deletion.

        The result says how the call ended: ``True`` when S3 answered the delete as done (no proof that the key stays
        empty, issue #224), ``False`` when it failed, and ``None`` when it did not start (``not_after``). A failure here is no failed build: the row stays owed
        (``ImageState.archives_owed``) and ``_reconcile`` of every later pass tries again. S3 answers a delete of a
        key that was never written as a success, so a row whose upload never happened settles at the first try.

        The owner check can be the first use of the account in this session, a provider call that takes time, and the
        first S3 call of the session builds its client, which takes time too. With ``not_after`` set, the adapter reads
        it where the lookup starts, the clock is read once the check has returned (with an answer or a refusal), and the
        adapter reads it again where the delete starts (``ImageAws._check_deadline``): a lookup or a delete that would
        start at or after it does not start. The row is then left as it was (not tried, still owed) for a later pass.
        """
        if not build.archive_key or not build.archive_bucket:
            return False
        # Before the call: an attempt that ends in an error that is no refusal is an attempt too.
        self.delete_attempted.add(build.id)
        try:
            # No call is made about the archive of a row that another account owns, or that records no owner.
            try:
                self._check_archive_owner(build, deadline=not_after)
                refused = None
            except ProviderRefusal as refusal:
                refused = refusal
            # One reading of the clock decides either outcome of the lookup: one that returns at or after the cutoff,
            # with an answer or a refusal, started no delete and leaves the row as it was.
            if not_after is not None and self.clock() >= not_after:
                self.delete_attempted.discard(build.id)
                return None
            if refused is not None:
                raise refused
            self.aws.delete_object(
                build.archive_bucket, build.archive_key, owner=build.archive_owner, deadline=not_after
            )
        except DeadlineRefusal:
            # The client of the first STS or S3 call was built, or failed to build, after the cutoff, so the adapter
            # did not call the lookup or the delete: it never started, as in the check above.
            self.delete_attempted.discard(build.id)
            return None
        except ProviderRefusal as refusal:
            self.s.mark_archive_delete_tried(build.id, self.clock())
            self._note("archive:delete_failed")
            if refusal.reason == IMAGE_STAGING_OWNER_CHANGED:
                self._note("archive:owner_changed")
            return False
        self.s.mark_archive_deleted(build.id, self.clock())
        return True

    # -- retention -----------------------------------------------------------------
    def _retention(self):
        """The one deletion rule with every path, at the end of the pass."""
        return self._delete("all")

    def _delete(self, mode):
        """Apply the one deletion rule for ``mode``. A refusal deletes nothing and is the result."""
        now = self.clock()
        facts = _read_facts(self.s, self.dep, now)
        try:
            plan = self.p._deletion_items(self.aws, facts, now, self.deadline, mode)
        except Refusal as refusal:
            return {"refused": refusal.reason}
        try:
            report = image_deletion.apply_deletions(self.aws, plan, apply=True, deadline=self.deadline)
        except DeadlineRefusal as refusal:
            # The first deletion call would have started at or after the cutoff, so nothing was deleted.
            return {"refused": refusal.reason}
        orphans = {row.image_id for row in facts.builds if row.reason_code == IMAGE_ORPHAN_RECORDED and row.image_id}
        counts, leaked = _deletion_counts(report, orphans)
        for kind, count in leaked.items():
            self.tele.leak(kind, count)
        if counts["deregistered"] or counts["snapshots_deleted"] or counts["failed"]:
            self.tele.event(
                "image_pruned",
                deregistered=counts["deregistered"],
                snapshots_deleted=counts["snapshots_deleted"],
                failed=counts["failed"],
                skipped=counts["skipped"],
            )
        return counts
