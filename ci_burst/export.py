"""Bounded worker console evidence.

An instance that never registers leaves no trace in the queue: the next
controller decision sees only a busy slot. The instance console is the one
channel that exists for a worker which never reached the network, so this module
reads it for the instances a deployment owns, extracts a small fixed vocabulary
of progress and failure markers, and writes two files:

* an append-only stream of observations, one JSON object per line, so a log
  collector can ship it without parsing a provider payload;
* one Prometheus textfile, so launches and registrations can be compared over a
  window instead of only for instances that still exist.

The command mutates nothing, holds no queue credential, and copies no console
text at all. A line contributes only a marker *name* from a fixed list: a step
name from the shipped first-boot script, an exit status, or one failure kind.
The single exception is the Spot interruption marker, which contributes three
validated values and no free text: the notice's action, one of a closed set; the
worker hostname, matched against a fixed pattern; and the runner's registration
id, matched against the identifier's pattern. Truncation is not redaction, so
nothing else from the console is published.

Delivery is at least once. The event line carries a stable ``id`` that is a
function of the instance and the marker, so a consumer can deduplicate the
repeat that follows a crash between publishing an event and persisting the
dedupe record; the alternative — persisting first — would lose a failure event
instead of repeating it.

A set of export files has one writer (``docs/observation.md``, "One writer"),
and the guarantees below hold for that writer only. The directory locks
(``_directory_locks``) are a guard that makes an accidental second run wait;
they attach no guarantee.

The counter contract sets the order of the last writes (``_publish``). The
cumulative counters are saved in the record, and a collector must never read a
total that a later run lowers, so a run saves the record before it replaces the
metrics textfile. A textfile that a run writes never carries a total that the record on disk lacks, whether it is the
copy that the shipped unit publishes after the command exits 0 or the file that
a collector reads from ``--metrics-file`` itself, and whether a write fails or
the process stops. Counters fall only when
the record is lost, damaged or unreadable: deleted, or replaced by
``load_state`` because it cannot read or use it. The counters then start again,
and until a run replaces the textfile, the textfile of an earlier run can hold
more than the record.

The dedupe record is derived observation, not decision state. Deleting it loses
the emitted history and the cumulative counters. It influences admission in one
way only: ``apply`` and ``plan`` read it as a read-only brake that can withhold a
launch after repeated futile launches (``launch_evidence``). The brake reads the
file's modification time as a heartbeat, so every successful run advances it,
even when nothing changed, and does it last, after the textfile is replaced. The
record is saved under the time of the file that the run read, or under the epoch
when it read none, so a run that fails does not advance the modification time
and the record ages. The record never authorizes a launch and never influences
termination.

A run also keeps the configuration history beside its record
(``_record_config``). Nothing in the controller reads it, and its failure never
stops a run.
"""

import contextlib
import fcntl
import hashlib
import itertools
import json
import math
import os
import random
import re
import stat
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import notify
from .aws import Aws
from .config import INSTANCE_TYPE_PATTERN, MAX_INSTANCE_TYPE_LENGTH
from .cost import CostModel
from .errors import ProviderRefusal, Refusal
from .explain import REASONS
from .ledger import NONTERMINAL, TERMINAL, Ledger, current_window
from .money import format_money
from .pause import Pause, read_pause

#: The smallest read budget of one run. The budget is spent on records that can
#: still carry new evidence, live workers first; a run with more candidates defers
#: the terminal surplus to the next run. Above 16 unfinished live workers the budget
#: is five for each four of them, so ended workers still get reads, and
#: ``FIRST_READ_SECONDS`` bounds the run.
MAX_CONSOLE_READS = 20

#: No first read starts this many seconds or more after the first one started, on
#: a monotonic clock. A read can take 40 seconds to fail, and a run that the
#: export unit stops at its start timeout saves nothing, so stalled reads leave the
#: remaining workers for a later run.
FIRST_READ_SECONDS = 120

#: The repeated reads of one run end within this many seconds of their start, on
#: a monotonic clock: a read still in flight then is abandoned. A run therefore
#: lasts at most this much longer than the release without repeated reads, so
#: the export unit's start timeout and the export staleness alert keep their
#: margin (``deploy/ci-burst-export.service``).
REPEATED_READ_SECONDS = 20

#: A worker that a read observed in one of these states prints no further console
#: line. The provider can publish the console several minutes later, so a record
#: without an exit marker is read again (``_read_finished``). ``shutting-down``,
#: ``stopping`` and ``stopped`` are termination in progress for the controller;
#: only a ``terminated`` instance frees its slot.
CONSOLE_FINAL_STATES = frozenset({"terminated", "stopped"})

#: The provider lists a terminated instance for at most about this long. Its
#: inventory is eventually consistent, so one list without an ended worker is not
#: proof: the worker is gone only when its last read is older than this.
LISTED_AFTER_END_SECONDS = 3600

#: What the last console read of a worker gave. It tells a marker that was not in
#: the text from a read that gave no text. Neither proves that nothing happened.
CONSOLE_RESULTS = ("read", "empty", "failed")

MAX_ERROR_KINDS = 3
MAX_EVENTS_BYTES = 4 * 1024 * 1024
CONFIG_HISTORY_FILE = "config-history.ndjson"
MAX_CONFIG_HISTORY_BYTES = 256 * 1024
#: What each notification channel got, beside the record. It is separate from the
#: record, which is saved before a message goes out and dates the launch hold.
NOTIFY_STATE_FILE = "notify.json"
MAX_NOTIFY_STATE_BYTES = 4096
STATE_RETENTION_SECONDS = 7 * 86400
STATE_VERSION = 2

#: A persisted counter is incremented and re-serialized on every run. Python
#: refuses to convert an extremely long integer back to a decimal string, so an
#: unbounded counter read from disk could fail the write that persists it. No real
#: deployment approaches this bound.
MAX_COUNTER = 10**9

#: A fleet snapshot older than this is not published as current: the count
#: gauges are omitted and the run says so, while the timestamp series stays
#: readable so a consumer can alert on staleness itself.
FLEET_STALE_SECONDS = 15 * 60

#: The controller generates an operation id from ``uuid.uuid4().hex``. An
#: instance tag carrying anything else is not one of ours, and the value is
#: published in every event, so it is validated rather than trusted.
OPERATION_PATTERN = re.compile(r"^[0-9a-f]{32}$")

#: An EC2 instance identifier and an availability-zone name. Both are published
#: in events; a tag or a record that fails these patterns is not one of ours.
#: The instance type uses the configuration's own grammar (``_instance_type``).
INSTANCE_PATTERN = re.compile(r"^i-[0-9a-f]{8,17}$")
ZONE_PATTERN = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-[0-9][a-z]$")

#: The provider states a worker can be in. Anything else is not published.
INSTANCE_STATES = frozenset(
    {"pending", "running", "shutting-down", "terminated", "stopping", "stopped"}
)

#: The ledger's own lifecycle vocabulary, imported from its owner.
LEDGER_STATES = frozenset(NONTERMINAL + TERMINAL)

#: The decisions that a finished ``apply`` pass can report. Its reasons are the codes of ``explain.REASONS``.
APPLY_DECISIONS = frozenset(
    {"wait", "refused", "launched", "resumed", "launch_failed", "uncertain", "cleanup_failed"}
)

#: Every exit identity the command can produce. A persisted identity is matched
#: against this set, so a Unicode digit, an oversized number or a noncanonical
#: zero-padded form is rejected by comparison rather than by parsing.
EXIT_IDENTITIES = frozenset(f"exit:{status}" for status in range(256))

#: The step markers the shipped first-boot script emits. A name outside this set
#: is not a marker: an image could print any `STEP ...` line, and the command
#: publishes names, so the set has to be closed rather than pattern-matched.
STEP_NAMES = frozenset({"mount-options", "register", "claim-timeout", "job"})

#: The steps the shipped first-boot script prints only after the register step. A
#: record that shows one of them proves that the worker registered, even when the
#: registration line scrolled out of the console before the first read.
POST_REGISTRATION_STEPS = frozenset({"claim-timeout", "job"})

#: Ordered classification rules for console lines that are not a marker. The
#: first matching rule wins, so a specific failure is named before a generic one.
#: A rule contributes its kind only: the matched line itself is never published.
ERROR_RULES = (
    ("forgejo_ping", ("cannot ping the forgejo instance server",)),
    ("ssm_timeout", ("connect timeout on endpoint url",)),
    ("apt_failed", ("unable to locate package", "e: failed to fetch", "e: sub-process")),
    ("register_failed", ("failed to register", "registration failed")),
    ("runner_error", ("level=error",)),
)

#: Every kind the classifier can produce. Persisted state is validated against
#: it as well: a record is not a trusted input, and a kind is published.
KNOWN_ERROR_KINDS = frozenset(kind for kind, _ in ERROR_RULES)

#: What may stand in front of a marker: nothing, or the cloud-init prefix of the
#: console copy. Text of another writer that did not end its line may stand before
#: the timestamp. A "|" there is the frame of consumer output, as in the image build.
#: Lazy, so the first marker of a line wins over a copy that follows on that line.
CONSOLE_PREFIX = r"^(?:(?:[^|]*?\[ *[0-9.]+\] )?cloud-init(?:\[[0-9]+\])?: )??"

STEP_PATTERN = re.compile(CONSOLE_PREFIX + r"STEP ([a-z][a-z0-9-]{0,31})\b")
EXIT_PATTERN = re.compile(CONSOLE_PREFIX + r"bootstrap exiting rc=(\d{1,3})\b")

#: The bootstrap's own one-job process marker, matched before ``EXIT_PATTERN``.
#: It reports the runner process's outcome, never the Forgejo job's result: a
#: runner may exit 0 after a job that failed, and the job result stays with
#: Forgejo. ``completed`` is status 0, a timeout is the kernel's 124 or 137,
#: and every other status is a failure.
ONE_JOB_PATTERN = re.compile(CONSOLE_PREFIX + r"bootstrap one-job (completed|failed|timeout) rc=(\d{1,3})\b")
ONE_JOB_OUTCOMES = frozenset({"completed", "failed", "timeout"})
ONE_JOB_TIMEOUT_CODES = frozenset({124, 137})


def _job_process(outcome, status):
    """Return True when ``(outcome, status)`` is a marker the bootstrap emits.

    The outcome and the status are one vocabulary, not two: the script routes 0
    to ``completed``, 124 and 137 to ``timeout`` and every other status to
    ``failed``, so a pair from another route is not a marker.
    """
    if outcome not in ONE_JOB_OUTCOMES or not 0 <= status <= 255:
        return False
    if outcome == "completed":
        return status == 0
    if outcome == "timeout":
        return status in ONE_JOB_TIMEOUT_CODES
    return status != 0 and status not in ONE_JOB_TIMEOUT_CODES


#: Every job-process identity the command can produce. Membership replaces
#: parsing for the same reason ``EXIT_IDENTITIES`` does: a Unicode digit, an
#: oversized number or a padded zero never matches.
JOB_PROCESS_IDENTITIES = frozenset(
    f"job-process:{outcome}:{status}"
    for outcome in sorted(ONE_JOB_OUTCOMES)
    for status in range(256)
    if _job_process(outcome, status)
)

#: The Spot interruption marker: the worker observed the two-minute notice and
#: attempted to end its one job within a bounded window. ``action`` is the
#: notice's own value, and ``unknown`` is the
#: shipped fallback for a notice whose body carried no documented action;
#: ``runner`` is the registration id the worker captured, or ``unknown`` when it
#: could not capture one. Every value is validated before it is published, and
#: the marker contributes no other console text.
SPOT_PATTERN = re.compile(
    CONSOLE_PREFIX + r"bootstrap spot-interruption action=([a-z]{1,12}) "
    r"host=([A-Za-z0-9][A-Za-z0-9.-]{0,63}) "
    r"runner=([0-9a-f-]{36}|unknown)(?=$|\s)"
)
SPOT_ACTIONS = frozenset({"terminate", "stop", "hibernate", "unknown"})
HOST_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,63}")
RUNNER_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _spot_interruption(action, host, runner):
    """Return the triple when every value is one the bootstrap can emit.

    ``runner`` is ``None`` for the shipped ``unknown`` fallback: a worker that
    could not capture a registration id has none, and the event states that
    rather than inventing one.
    """
    if action not in SPOT_ACTIONS or _match(HOST_PATTERN, host) is None:
        return None
    if runner == "unknown":
        return (action, host, None)
    if _match(RUNNER_PATTERN, runner) is None:
        return None
    return (action, host, runner)


@dataclass(frozen=True)
class ConsoleFacts:
    """The recognised markers of one console, and nothing else."""

    steps: tuple
    exit_code: int | None
    errors: tuple
    job_process: tuple | None = None
    spot_interruption: tuple | None = None

    @property
    def registered(self):
        return "register" in self.steps

    def as_dict(self):
        return {
            "steps": list(self.steps),
            "exit_code": self.exit_code,
            "errors": list(self.errors),
            "job_process": list(self.job_process) if self.job_process is not None else None,
            "spot_interruption": (
                list(self.spot_interruption) if self.spot_interruption is not None else None
            ),
        }


def parse_console(text):
    """Extract the recognised markers from one console.

    The first-boot script duplicates its output to the serial console, so every
    line typically appears twice; markers are deduplicated by name, never by
    position. A marker counts only at the start of a line, after the console
    prefix. A failure is classified anywhere in a line.
    """
    steps, errors, exit_code, job_process = [], [], None, None
    spot_interruption = None
    # Not splitlines(): it also splits at `\r` and other characters that a job can print.
    for raw_line in (text or "").split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        match = SPOT_PATTERN.search(line)
        if match is not None:
            pair = _spot_interruption(match.group(1), match.group(2), match.group(3))
            if pair is not None and spot_interruption is None:
                spot_interruption = pair
            continue
        match = ONE_JOB_PATTERN.search(line)
        if match is not None:
            outcome = match.group(1)
            status = int(match.group(2))
            if _job_process(outcome, status):
                job_process = (outcome, status)
            continue
        match = EXIT_PATTERN.search(line)
        if match is not None:
            status = int(match.group(1))
            if 0 <= status <= 255:
                exit_code = status
            continue
        match = STEP_PATTERN.search(line)
        if match is not None:
            name = match.group(1)
            if name in STEP_NAMES and name not in steps:
                steps.append(name)
            continue
        if len(errors) >= MAX_ERROR_KINDS:
            continue
        lowered = line.lower()
        for kind, needles in ERROR_RULES:
            if any(needle in lowered for needle in needles):
                if kind not in errors:
                    errors.append(kind)
                break
    return ConsoleFacts(tuple(steps), exit_code, tuple(errors), job_process, spot_interruption)


def default_record_path(database):
    """Return the observation record's default path, beside the ledger.

    ``export`` writes the record here unless ``--state-file`` names another path,
    and the launch evidence reader reads it only here.
    """
    return Path(database).parent / "export" / "observed.json"


def _empty_totals():
    return {"launches": 0, "registered": 0, "unregistered": 0}


def _counter(value):
    """Return a counter value that is safely serializable, or ``None``."""
    return value if type(value) is int and 0 <= value <= MAX_COUNTER else None


def _increment(counter):
    return min(counter + 1, MAX_COUNTER)


def _refuse_constant(constant):
    """Refuse ``NaN``, ``Infinity`` and ``-Infinity`` while a record is decoded.

    ``json`` accepts the three words, but they are not JSON and this command never
    writes one. It is the decoder's ``parse_constant``, so it sees these words
    only: a number that overflows, such as ``1e309``, decodes to a float infinity,
    and the field rules drop it (``_number``, ``_counter`` and the integer
    checks). The error is a ``ValueError``.
    """
    raise ValueError(f"{constant} is not a JSON value")


def _refuse_repeated_member(pairs):
    """Refuse a JSON object that names one member twice, at any level.

    ``json`` keeps the last value of a repeated member, so a record with an invalid
    ``steps`` followed by a valid one would pass every field rule, and a key of
    ``instances`` that repeats would keep only its last record. This command
    cannot write either. It serialises its record with ``json.dumps`` from
    dictionaries whose keys are all text, the fixed field names and the instance
    identifiers that pass ``INSTANCE_PATTERN``, and a dictionary holds a key once.
    (``json.dumps`` can write one name twice only for keys of different types,
    such as ``1`` and ``"1"``, and this command has none.) The error is a
    ``ValueError``.

    This is the decoder's ``object_pairs_hook`` for both readers of the record:
    ``load_state`` and the launch evidence reader decode with it and with
    ``_refuse_constant``, so neither keeps a value that the other refuses. The
    reader calls the file ``malformed``. ``load_state`` takes its branch for a file
    that does not decode, and drops the whole file.
    """
    members = dict(pairs)
    if len(members) != len(pairs):
        raise ValueError("a JSON object names a member twice")
    return members


#: ``_read_record``'s content for a record that exists and cannot be read.
UNREADABLE_RECORD = object()


def _open_for_reading(path, flags):
    """Open ``path`` without blocking and without following a link.

    Both readers of the record open it through this function: ``load_state`` and
    the launch evidence reader. A plain read-only open of a FIFO that has no
    writer blocks forever, and ``apply`` reads the record while it holds the ledger
    writer lock. ``export`` replaces the record by a rename of a regular file, so a
    link at the path is not its output.
    """
    return os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW)


#: ``_read_to_end`` asks the descriptor for at most this many bytes at a time.
_READ_CHUNK_BYTES = 1024 * 1024


def _read_to_end(descriptor):
    """Return what ``descriptor`` holds, read with ``os.read`` until it returns no bytes.

    ``_open_for_reading`` makes the descriptor non-blocking, and a read that would
    block raises ``BlockingIOError`` here, an ``OSError``. A stream's ``read`` does
    not: it returns ``None``, or the bytes that it had read so far, and a caller
    would take that part for the whole file.
    """
    chunks = []
    while True:
        chunk = os.read(descriptor, _READ_CHUNK_BYTES)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _read_record(path):
    """Read the record at ``path`` once and return ``(content, times)``.

    ``content`` is the bytes of a regular file, ``None`` when there is no file, or
    ``UNREADABLE_RECORD`` when the path holds a link, a FIFO, a directory or
    another entry that is not a regular file, or when the read fails. ``times`` is
    the access and modification time, in nanoseconds, of the file that was read,
    and ``(0, 0)`` when none was: a run saves its record under these times
    (``_publish``), so it never gives the record a time that it did not read from
    the record itself. Only an open that finds no file is ``None``: an error
    after the open, ``FileNotFoundError`` included, is a read that failed, and so
    is a read that would block, which returns no part of the file.
    """
    try:
        stream = open(path, "rb", buffering=0, opener=_open_for_reading)
    except FileNotFoundError:
        return None, (0, 0)
    except OSError:
        return UNREADABLE_RECORD, (0, 0)
    try:
        with stream:
            descriptor = stream.fileno()
            status = os.fstat(descriptor)
            if not stat.S_ISREG(status.st_mode):
                return UNREADABLE_RECORD, (0, 0)
            return _read_to_end(descriptor), (status.st_atime_ns, status.st_mtime_ns)
    except OSError:
        return UNREADABLE_RECORD, (0, 0)


def load_state(path):
    """Return ``(state, note)``; an unusable record is replaced, not repaired.

    Nested types are validated here rather than at first use: a record that
    loads but cannot be iterated would fail the whole run, and a metrics run is
    the wrong place to fail closed on derived observation.

    A file that does not decode is replaced whole, and the note is
    ``state_rebuilt``. Besides text that is not JSON, the decoder refuses
    ``NaN``, ``Infinity`` and ``-Infinity``, and a JSON object that names a member
    twice, at any level. This command writes none of them, and the launch
    evidence reader refuses the same files. A loader that kept the last value of a
    repeat would keep a record that the reader would not read, skip the finished
    workers in it and rewrite the file with a fresh heartbeat. The emitted history
    and the cumulative counters start again, as they do when the file is deleted,
    and the run reads again the consoles that it selects within its read budget.

    A record whose registration evidence is damaged is kept with the values that
    are valid, its emitted markers and its counted flags. When no registration
    evidence survives, it loses its exit marker: the run does not read an ended worker
    again, so with the marker it would read as a futile launch that nobody observed.

    A record dated after the clock is kept, with its registration and its emitted
    markers; the launch evidence reader refuses the file until the clock reaches
    that date or a console read dates the record again. The run drops the exit
    marker of such a record, so it is no futile launch when the clock gets there.

    The file is read once, as ``_read_record`` reads it. An entry that exists and
    cannot be read is replaced as well, and the note is ``state_rebuilt``: a link,
    a FIFO, or a file whose read fails, even for a moment. The emitted history and
    the cumulative counters start again, as for a deleted file. A directory at the
    path reads the same way, and the run then fails when it saves the record.
    """
    return _state_from(_read_record(path)[0])


def _state_from(content):
    """``load_state`` for the content that ``_read_record`` returned."""
    empty = {"version": STATE_VERSION, "console_reads": 0, "totals": _empty_totals(), "instances": {}}
    if content is None:
        return empty, None
    if content is UNREADABLE_RECORD:
        return empty, "state_rebuilt"
    try:
        raw = content.decode("utf-8")
    except UnicodeDecodeError:
        return empty, "state_rebuilt"
    try:
        payload = json.loads(
            raw,
            parse_constant=_refuse_constant,
            object_pairs_hook=_refuse_repeated_member,
        )
    except (ValueError, RecursionError):
        return empty, "state_rebuilt"
    if not isinstance(payload, dict) or payload.get("version") != STATE_VERSION:
        return empty, "state_rebuilt"
    instances = payload.get("instances")
    if not isinstance(instances, dict):
        return empty, "state_rebuilt"
    rebuilt = False
    kept = {}
    for instance_id, record in instances.items():
        # The map key is published identity too: a foreign key is not an
        # instance this deployment ever owned.
        if not isinstance(record, dict) or _match(INSTANCE_PATTERN, instance_id) is None:
            rebuilt = True
            continue
        sanitized = _sanitize_record(record)
        if sanitized is None:
            rebuilt = True
            continue
        record_value, changed = sanitized
        # A record without a usable timestamp can never age out, so retention
        # would keep it forever. Drop it rather than leak it.
        if record_value["seen"] is None:
            rebuilt = True
            continue
        if changed:
            rebuilt = True
        kept[instance_id] = record_value
    totals = payload.get("totals")
    if not isinstance(totals, dict):
        totals = _empty_totals()
        rebuilt = True
    else:
        # Rebuild from the permitted keys only: a record may carry extra keys,
        # and a copy would republish whatever text they hold. One unusable
        # counter resets that counter alone; the others keep their history.
        counters = {}
        for key in ("launches", "registered", "unregistered"):
            value = _counter(totals.get(key))
            if value is None:
                rebuilt = True
                value = 0
            counters[key] = value
        totals = counters
    reads = _counter(payload.get("console_reads"))
    if reads is None and payload.get("console_reads") is not None:
        rebuilt = True
    state = {
        "version": STATE_VERSION,
        "console_reads": reads or 0,
        "totals": dict(totals),
        "instances": kept,
    }
    return state, ("state_rebuilt" if rebuilt else None)


def _marker_key_is_valid(key):
    """Return True for an identity this command could have produced.

    Membership in finite sets, not parsing: a Unicode digit passes
    ``str.isdigit`` and then fails ``int()``, and a long digit string fails a
    second bound. Comparison has neither failure mode.
    """
    if not isinstance(key, str):
        return False
    prefix, _, value = key.partition(":")
    if prefix == "step":
        return value in STEP_NAMES
    if prefix == "error":
        return value in KNOWN_ERROR_KINDS
    if prefix == "exit":
        return key in EXIT_IDENTITIES
    if prefix == "job-process":
        return key in JOB_PROCESS_IDENTITIES
    if prefix == "spot-interruption":
        action, _, rest = value.partition(":")
        host, _, runner = rest.partition(":")
        return _spot_interruption(action, host, runner) is not None
    return False


def _match(pattern, value):
    """Return the value only when it fullmatches; ``$`` alone accepts a newline."""
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _instance_type(value):
    """Return an instance type the configuration would accept, else ``None``."""
    if isinstance(value, str) and len(value) > MAX_INSTANCE_TYPE_LENGTH:
        return None
    return _match(INSTANCE_TYPE_PATTERN, value)


def _number(value):
    """Return a finite timestamp or ``None``.

    A JSON number can overflow to infinity (``1e309``); such a value can never
    satisfy an expiry comparison and cannot be written back as standard JSON.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        # A JSON integer may be arbitrarily long; retention arithmetic is
        # float-based, so a value that cannot be represented is unusable.
        return None
    return number if math.isfinite(number) else None


def _job_process_value(value):
    """Return ``value`` when it is the pair a record stores, else ``None``.

    The launch evidence reader applies the same rule: a stored value that this
    function does not return unchanged is one that the command cannot have
    written.
    """
    if (
        isinstance(value, list)
        and len(value) == 2
        and isinstance(value[0], str)
        and type(value[1]) is int
        and _job_process(value[0], value[1])
    ):
        return value
    return None


def _spot_interruption_value(value):
    """Return the list a record stores for a persisted notice, else ``None``.

    The stored value is the normalised triple, never the console spelling: an
    empty string or the literal "unknown" is not a registration id this command
    publishes, so it must not survive a rewrite. The launch evidence reader
    applies the same rule.
    """
    if (
        isinstance(value, list)
        and len(value) == 3
        and isinstance(value[0], str)
        and isinstance(value[1], str)
        and (value[2] is None or isinstance(value[2], str))
    ):
        normalized = _spot_interruption(value[0], value[1], value[2] or "unknown")
        if normalized is not None:
            return list(normalized)
    return None


def _is_text_list(value):
    return isinstance(value, list) and all(isinstance(name, str) for name in value)


def _is_marker_list(value):
    """Return True for an ``emitted`` list that holds only identities this command could have produced."""
    return isinstance(value, list) and all(_marker_key_is_valid(key) for key in value)


def _is_registration_marker(key):
    """Return True for the identity of a published marker that only a registered worker prints."""
    if not _marker_key_is_valid(key):
        return False
    prefix, _, value = key.partition(":")
    if prefix == "step":
        return value == "register" or value in POST_REGISTRATION_STEPS
    return prefix in ("job-process", "spot-interruption")


def _shows_registration(record):
    """Return True when a record holds registration evidence. The launch evidence reader uses this rule.

    ``emitted`` names each marker that was published, so it shows the registration
    when the field that held the marker lost its value.
    """
    return (
        record["registered"]
        or "register" in record["steps"]
        or not POST_REGISTRATION_STEPS.isdisjoint(record["steps"])
        or record["job_process"] is not None
        or record["spot_interruption"] is not None
        or any(_is_registration_marker(key) for key in record["emitted"])
    )


def _registration_evidence_is_damaged(record):
    """Return True when a stored record lost a value that could show registration.

    Damage is an absent key, as in the record of an older version, or a value that
    the loader cannot keep. A Spot notice that it normalises and a step name that it
    does not know are not damage: the reader decides the same verdict for both
    spellings.
    """
    return (
        not isinstance(record.get("registered"), bool)
        or not _is_text_list(record.get("steps"))
        or not _is_marker_list(record.get("emitted"))
        or any(
            key not in record or (record[key] is not None and stored(record[key]) is None)
            for key, stored in (
                ("job_process", _job_process_value),
                ("spot_interruption", _spot_interruption_value),
            )
        )
    )


def _sanitize_record(record):
    """Rebuild one persisted record from an explicit schema.

    The record is not a trusted input. Re-using it wholesale would carry unknown
    fields — and any text in them — into the rewritten state, and an arbitrary
    ``emitted`` key would suppress or forge a publication. Only the fields this
    command writes survive, and each is validated against the same closed
    vocabulary as fresh console input. Returns ``(record, changed)``, or
    ``None`` when the record is not usable at all.
    """
    changed = False
    steps = record.get("steps")
    steps = [name for name in steps if isinstance(name, str)] if isinstance(steps, list) else []
    kept_steps = [name for name in steps if name in STEP_NAMES]
    if len(kept_steps) != len(steps) or not isinstance(record.get("steps"), list):
        changed = True
    kinds = record.get("errors")
    kinds = [kind for kind in kinds if isinstance(kind, str)] if isinstance(kinds, list) else []
    kept_kinds = [kind for kind in kinds if kind in KNOWN_ERROR_KINDS][:MAX_ERROR_KINDS]
    if len(kept_kinds) != len(kinds) or not isinstance(record.get("errors"), list):
        changed = True
    exit_code = record.get("exit_code")
    if exit_code is not None and (type(exit_code) is not int or not 0 <= exit_code <= 255):
        exit_code = None
        changed = True
    job_process = _job_process_value(record.get("job_process"))
    if job_process != record.get("job_process"):
        changed = True
    spot_interruption = _spot_interruption_value(record.get("spot_interruption"))
    if spot_interruption != record.get("spot_interruption"):
        changed = True
    emitted = record.get("emitted")
    emitted = [key for key in emitted if _marker_key_is_valid(key)] if isinstance(emitted, list) else []
    if not isinstance(record.get("emitted"), list) or len(emitted) != len(record.get("emitted") or []):
        changed = True
    # ``step:register`` is published by the run that counts the registration.
    published = "step:register" in emitted
    registered = record.get("registered")
    if not isinstance(registered, bool):
        changed = True
    state = record.get("state")
    state = state if isinstance(state, str) and state in INSTANCE_STATES else None
    zone = _match(ZONE_PATTERN, record.get("zone"))
    instance_type = _instance_type(record.get("instance_type"))
    operation = _match(OPERATION_PATTERN, record.get("operation"))
    seen = _number(record.get("seen"))
    ended = _ended_value(record.get("ended"), seen, state)
    if "ended" in record and ended != record["ended"]:
        changed = True
    sanitized = {
        "first_seen": _number(record.get("first_seen")),
        "seen": seen,
        "ended": ended,
        "state": state,
        "zone": zone,
        "instance_type": instance_type,
        "operation": operation,
        "steps": kept_steps,
        "errors": kept_kinds,
        "exit_code": exit_code,
        "job_process": job_process,
        "spot_interruption": spot_interruption,
        "registered": bool(registered) or published or "register" in kept_steps,
        "emitted": emitted,
        "counted_registered": bool(record.get("counted_registered")) or published,
        "counted_unregistered": bool(record.get("counted_unregistered")),
    }
    for key in ("first_seen", "seen", "state", "zone", "instance_type", "operation"):
        if sanitized[key] != record.get(key):
            changed = True
    if record.get("console") in CONSOLE_RESULTS:  # a record written before the field has none
        sanitized["console"] = record["console"]
    if exit_code is not None and _registration_evidence_is_damaged(record) and not _shows_registration(sanitized):
        # The lost value may have shown registration. Without an exit marker the record is not futile.
        sanitized["exit_code"] = None
        changed = True
    return sanitized, changed


def _ended_value(value, seen, state):
    """Return the time of the first read that observed a final state, or ``None``.

    The first such read of a record written before this field existed was its last
    read, because an ended record was never read again: ``seen`` dates it. A value
    that is not a timestamp is replaced the same way. A value after ``seen`` is
    kept: a read after a backward clock step leaves one, and the reader refuses it
    only while it is after the clock.
    """
    ended = _number(value)
    if ended is not None:
        return ended
    return seen if state in CONSOLE_FINAL_STATES else None


def prune_state(state, now):
    """Drop per-instance records older than the retention window.

    The cumulative totals are deliberately untouched: they are the counter
    source, and a counter must not fall because a record expired.
    """
    kept = {}
    for instance_id, record in state["instances"].items():
        seen = record.get("seen")
        if not isinstance(seen, (int, float)):
            continue
        try:
            expired = now - seen > STATE_RETENTION_SECONDS
        except OverflowError:
            expired = True
        if expired:
            continue
        kept[instance_id] = record
    state["instances"] = kept
    return state


@dataclass
class RunSummary:
    """What one run observed, without the console text."""

    deployment: str
    observed: int = 0
    new_events: int = 0
    console_reads: int = 0
    states: dict = field(default_factory=dict)
    totals: dict = field(default_factory=_empty_totals)
    spend_micros: int | None = None
    committed_micros: int | None = None
    allowance_micros: int | None = None
    remaining_micros: int | None = None
    ledger_operations: dict = field(default_factory=dict)
    fleet: dict | None = None
    fleet_stale: bool = False
    apply_pass: dict | None = None
    router_running: bool | None = None
    #: The prices of the listed and watched types; empty without a watch list or a price read.
    spot_prices: list = field(default_factory=list)
    #: The watched types that are cheaper enough, with their price and the reference price. ``None`` when not known.
    cheaper_types: list | None = None
    pause: Pause | None = None
    notes: list = field(default_factory=list)
    duration: float = 0.0

    def as_dict(self):
        return {
            "deployment": self.deployment,
            "instances_observed": self.observed,
            "console_reads": self.console_reads,
            "events_emitted": self.new_events,
            "worker_states": dict(sorted(self.states.items())),
            "totals": dict(sorted(self.totals.items())),
            "spend_micros": self.spend_micros,
            "committed_micros": self.committed_micros,
            "allowance_micros": self.allowance_micros,
            "remaining_micros": self.remaining_micros,
            "ledger_operations": dict(sorted(self.ledger_operations.items())),
            "fleet": self.fleet,
            "apply_pass": self.apply_pass,
            "duration_seconds": round(self.duration, 3),
            "notes": list(self.notes),
        }


class Exporter:
    """One bounded observation run. Construct once per command."""

    def __init__(self, config, *, aws=None, ledger=None, clock=time.time):
        self.config = config
        self.clock = clock
        # Elapsed time only: a step of the wall clock must not stretch a run.
        self.monotonic = time.monotonic
        self.aws = aws if aws is not None else Aws(config, clock=clock)
        self._ledger = ledger

    def run(self, *, events_file, metrics_file, state_file, now=None):
        # The locks come before the clock, so a run that waited does not date its
        # reads before those of the run that it waited for.
        with _directory_locks(state_file, events_file, metrics_file):
            return self._run(events_file, metrics_file, state_file, now)

    def _run(self, events_file, metrics_file, state_file, now):
        started = self.clock()
        current = self.clock() if now is None else now
        summary = RunSummary(deployment=self.config.deployment)
        try:
            _record_config(Path(state_file).parent / CONFIG_HISTORY_FILE, self.config, current)
        except Exception as error:  # noqa: BLE001 - auxiliary record, never the run
            print(f"export: configuration history failed: {type(error).__name__}", file=sys.stderr)
            summary.notes.append("config_history_failed")

        instances = self.aws.owned_instances(self.config.deployment)
        instances = [item for item in instances if _match(INSTANCE_PATTERN, item.instance_id) is not None]
        if not instances:
            summary.notes.append("no_owned_instances")
        # The console-read bound is a bound per run, not a bound on what the
        # provider still remembers: a terminating worker keeps its tags for about
        # an hour, so a busy fleet legitimately shows many terminal records. The
        # admission ceiling is not a read bound either: lowering it is a supported
        # drain that evicts nothing, so its surplus is reported, never refused.
        limit = self.config.controller.max_instances
        live = [item for item in instances if _normalize_state(item.state) != "terminated"]
        if len(live) > limit:
            summary.notes.append("above_configured_limit")

        # The record is read once. The state and the times that the record is
        # saved under come from the same read.
        content, times = _read_record(state_file)
        state, note = _state_from(content)
        if note is not None:
            summary.notes.append(note)
        # Before retention, so that an expired record is still counted. A run that
        # refuses persists none of this; a run whose metrics write fails keeps it,
        # because the record is saved before the textfile.
        _count_vanished(state, {item.instance_id for item in instances}, current)
        prune_state(state, current)
        for record in state["instances"].values():
            # The date is wrong, so the record must not outrank the workers that are read before the clock reaches it.
            if record["seen"] > current:
                record["exit_code"] = None

        # A console carries evidence while it can still change: a live worker's
        # buffer grows, and the provider can publish an ended worker's console
        # minutes late. Finished records are never read again.
        candidates = [item for item in instances if not _read_finished(state, item)]
        # First reads are the candidates that no read has seen ended. They are
        # selected as on the release that finished a record on its first final read:
        # live workers first, whose consoles still grow, then terminated ones, each in
        # provider order. A repeated read of an ended worker, whatever its
        # state now, takes only the capacity that the first reads leave, oldest
        # read first, so it never changes which first reads a run makes.
        first = [item for item in candidates if _ended_record(state, item) is None]
        first.sort(key=lambda item: _normalize_state(item.state) == "terminated")
        repeated = [item for item in candidates if _ended_record(state, item) is not None]
        repeated.sort(key=lambda item: state["instances"][item.instance_id]["seen"])
        live_first = sum(_normalize_state(item.state) != "terminated" for item in first)
        budget = max(MAX_CONSOLE_READS, live_first * 5 // 4)
        reading = first[:budget]
        if len(reading) > MAX_CONSOLE_READS:
            # So many reads can run out of time. In a new order on each run, no worker is
            # left out every time, and a few consoles that hang cannot stop every run.
            random.Random(current).shuffle(reading)
        # One call for each worker, so that a refused read costs only that worker.
        consoles, read, refused = {}, [], None
        phase_started = self.monotonic()
        # Inside the time of the first reads, so it does not make the longest run longer.
        self._read_router(summary)
        for item in reading:
            if self.monotonic() - phase_started >= FIRST_READ_SECONDS:
                break
            try:
                consoles.update(self.aws.console_output([item.instance_id]))
                read.append(item)
            except Refusal as refusal:
                refused = refusal
                print(f"export: read of {item.instance_id} failed: {refusal.reason}", file=sys.stderr)
                _mark_read_failed(state, item.instance_id, current)
        if refused is not None:
            if not read:
                # No read answered: refuse and write nothing, so the record ages and the outage shows.
                raise refused
            summary.notes.append("console_read_failed")
        # After the consoles and only in what is left of their time, so it costs no worker its read.
        self._read_prices(summary, phase_started)
        summary.observed = len(instances)
        for instance in instances:
            provider_state = _normalize_state(instance.state)
            summary.states[provider_state] = summary.states.get(provider_state, 0) + 1
        self._read_ledger(summary, current)
        summary.pause = read_pause(lambda: current)
        reads_before = state.get("console_reads", 0)
        paths = (events_file, metrics_file, state_file)
        unread = len(candidates) - len(read)
        # The first reads are published before any repeated read, as on the release
        # that made none: a repeated read that is refused or slow, or a run that the
        # unit stops while it makes them, can cost only the repeated reads.
        events = self._merge_reads(state, summary, instances, read, consoles, current)
        times = self._save(summary, state, events, unread, paths, times, current, started, reads_before)

        # Nothing after the first save changes the run's result: the repeated reads
        # are optional, so a failure among them is reported and the run ends as the
        # release without them would have ended.
        try:
            self._read_again(state, summary, instances, repeated[: budget - len(reading)],
                             unread, paths, times, current, started, reads_before)
        except Exception as error:  # noqa: BLE001 - optional work after the published run
            print(f"export: repeated reads stopped: {type(error).__name__}", file=sys.stderr)
            if "console_retry_failed" not in summary.notes:
                summary.notes.append("console_retry_failed")
        # Last, so that a slow channel delays none of the files above.
        failures = self._notify(summary, state_file)
        result = summary.as_dict()
        result["decision"] = "reported"
        if failures:
            result["notify_failures"] = failures
        return result

    def _notify(self, summary, state_file):
        """Send each change of state once to each channel, and return the failures."""
        if self.config.notify is None:
            return []
        failures = []
        try:
            path = Path(state_file).parent / NOTIFY_STATE_FILE
            try:
                delivered = notify.parse_record(_read_event_file(path, MAX_NOTIFY_STATE_BYTES))
            except OSError:
                delivered = {}
            remaining = summary.remaining_micros
            # The controller's admission arithmetic: no worst-case launch fits in what remains.
            used_up = None if remaining is None else remaining < CostModel.from_config(self.config).per_launch_micros()
            cheaper = summary.cheaper_types
            states = {
                "budget_used_up": used_up,
                "router_down": None if summary.router_running is None else not summary.router_running,
                "cheaper_type": None if cheaper is None else bool(cheaper),
            }
            types = ", ".join(entry["instance_type"] for entry in cheaper or ())
            failures, kept = notify.deliver(self.config.deployment, self.config.notify, states, delivered, types)
            for failure in failures:
                print(f"export: notification by {failure['channel']} failed: {failure['reason']}", file=sys.stderr)
            if kept != delivered:
                _write_atomic(path, json.dumps(kept, sort_keys=True) + "\n")
        except Exception as error:  # noqa: BLE001 - a message never fails the published run
            print(f"export: notification failed: {type(error).__name__}", file=sys.stderr)
            summary.notes.append("notify_failed")
        return failures

    def _read_again(self, state, summary, instances, queue, unread, paths, times, now, started, reads_before):
        """Read the queue one console at a time within ``REPEATED_READ_SECONDS``.

        Each attempt is published at once. A refused or abandoned attempt dates the
        record as a read would, so that worker goes to the back of the queue and a
        console that the provider keeps refusing, fast or slow, never starves the
        workers behind it.
        """
        phase_started = self.monotonic()
        for item in queue:
            left = REPEATED_READ_SECONDS - (self.monotonic() - phase_started)
            if left <= 0:
                break
            outcome = {}

            def read(instance_id=item.instance_id, outcome=outcome):
                try:
                    outcome["console"] = self.aws.console_output([instance_id])
                except Refusal as refusal:
                    outcome["refused"] = refusal.reason

            # A daemon thread bounds the read by the wall clock: the transport
            # timeouts bound each socket operation, not the whole read.
            reader = threading.Thread(target=read, name="ci-burst-repeated-read", daemon=True)
            reader.start()
            reader.join(left)
            if "console" in outcome:
                events = self._merge_reads(state, summary, instances, [item], outcome["console"], now)
                unread -= 1
            else:
                why = outcome.get("refused", "no answer in time")
                print(f"export: repeated read of {item.instance_id} failed: {why}", file=sys.stderr)
                _mark_read_failed(state, item.instance_id, now)
                if "console_retry_failed" not in summary.notes:
                    summary.notes.append("console_retry_failed")
                events = []
            times = self._save(summary, state, events, unread, paths, times, now, started, reads_before)
            if reader.is_alive():
                break

    def _merge_reads(self, state, summary, instances, reading, consoles, now):
        """Merge the consoles read into their records and return the new event lines."""
        read_ids = {item.instance_id for item in reading}
        events = []
        for instance in instances:
            if instance.instance_id not in read_ids:
                continue
            provider_state = _normalize_state(instance.state)
            facts = parse_console(consoles.get(instance.instance_id, ""))
            record, created = _record_for(state, instance.instance_id, now)
            if created:
                state["totals"]["launches"] = _increment(state["totals"]["launches"])
            _merge_record(record, instance, facts, now, provider_state)
            record["console"] = "read" if consoles.get(instance.instance_id) else "empty"
            if record["registered"] and not record.get("counted_registered"):
                record["counted_registered"] = True
                state["totals"]["registered"] = _increment(state["totals"]["registered"])
            # Not at the first final read: an empty console may only be late.
            if not record["registered"] and record["exit_code"] is not None:
                _count_unregistered(state, record)
            events.extend(_events_for(instance, record, now, self.config.deployment))
            summary.console_reads += 1
        return events

    def _save(self, summary, state, events, unread, paths, times, now, started, reads_before):
        """Publish the events, the record and the metrics of the reads merged so far.

        Returns the record's times after the save, which the next save of the run
        keeps until it has replaced the textfile.
        """
        events_file, metrics_file, state_file = paths
        # A partial run says so: the deferral is what stops a consumer from reading
        # it as complete observation.
        if unread and "console_read_deferred" not in summary.notes:
            summary.notes.append("console_read_deferred")
        if not unread and "console_read_deferred" in summary.notes:
            summary.notes.remove("console_read_deferred")
        summary.totals = dict(state["totals"])
        # Read on every save, with or without new events: an event file that exists
        # and cannot be read fails the run before it writes a file.
        if _append_events(events_file, events) and "event_tail_dropped" not in summary.notes:
            summary.notes.append("event_tail_dropped")
        summary.new_events += len(events)
        state["console_reads"] = min(reads_before + summary.console_reads, MAX_COUNTER)
        record_text = json.dumps(state, sort_keys=True, indent=2)
        summary.duration = self.clock() - started
        # The record is saved before the textfile and its modification time
        # advances after it: ``_publish`` has the order and the reason for it.
        return _publish(state_file, record_text, times, metrics_file, render_metrics(summary, now, state["console_reads"]))

    def _read_router(self, summary):
        """Say whether the configured router runs. A read that proves nothing leaves ``None`` and a note."""
        router = self.config.aws.router_instance_id
        if router is None:
            return
        try:
            # No instance in the answer means that the provider does not know the id: the router does not run.
            found = self.aws.instances([router])
            states = [_normalize_state(item.state) for item in found]
            if len(found) > 1 or "unknown" in states or any(item.instance_id != router for item in found):
                raise ProviderRefusal("AWS_INVENTORY_INCOMPLETE", "the answer does not give the state of the router")
            summary.router_running = states == ["running"]
        except Exception as error:  # noqa: BLE001 - auxiliary evidence, never the run
            reason = error.reason if isinstance(error, Refusal) else type(error).__name__
            print(f"export: router read failed: {reason}", file=sys.stderr)
            summary.notes.append("router_state_omitted")

    def _read_prices(self, summary, started):
        """Read the listed and watched prices once, within ``FIRST_READ_SECONDS`` of ``started``, or add a note."""
        settings = self.config.aws
        if not settings.watch_instance_types:
            return
        try:
            quotes = self.aws.spot_quotes(
                settings.instance_types + settings.watch_instance_types,
                [candidate.availability_zone for candidate in settings.zones],
                deadline=self.clock() + FIRST_READ_SECONDS - (self.monotonic() - started),
            )
            summary.spot_prices = [
                {
                    "instance_type": quote.instance_type,
                    "availability_zone": quote.availability_zone,
                    "use": "listed" if quote.instance_type in settings.instance_types else "watched",
                    "price_micros": quote.price_micros,
                }
                for quote in quotes
                if self.clock() - quote.observed_at <= settings.price_max_age_seconds
            ]
            summary.cheaper_types = _cheaper_types(
                summary.spot_prices, settings.instance_types, settings.watch_saving_percent
            )
        except Exception as error:  # noqa: BLE001 - auxiliary evidence, never the run
            reason = error.reason if isinstance(error, Refusal) else type(error).__name__
            print(f"export: spot price read failed: {reason}", file=sys.stderr)
            summary.notes.append("spot_prices_omitted")

    def _read_ledger(self, summary, now):
        """Attach budget series when the ledger can be read read-only."""
        ledger = self._ledger
        created = ledger is None
        if created:
            ledger = Ledger(self.config.state.database, clock=self.clock)
        try:
            if created:
                ledger.connect(create=False, read_only=True)
            window = current_window(now, self.config.budget.window_seconds)
            cost = CostModel.from_config(self.config)
            totals = ledger.window_totals(window, cost, now, self.config.budget.window_seconds)
            summary.spend_micros = totals["spend"]
            summary.committed_micros = totals["committed"]
            summary.allowance_micros = self.config.budget.allowance
            summary.remaining_micros = self.config.budget.allowance - totals["committed"]
            counts = {}
            for state, count in ledger.state_counts().items():
                # The ledger column is unrestricted text; only its own
                # vocabulary becomes a metric label.
                key = state if state in LEDGER_STATES else "invalid"
                counts[key] = counts.get(key, 0) + count
            summary.ledger_operations = counts
            if "invalid" in counts and "ledger_state_unknown" not in summary.notes:
                summary.notes.append("ledger_state_unknown")
            try:
                summary.apply_pass = _apply_pass(ledger.latest_apply_pass())
            except Exception:  # noqa: BLE001 - auxiliary evidence, never the run
                summary.apply_pass = None
            if summary.apply_pass is None and "apply_pass_omitted" not in summary.notes:
                summary.notes.append("apply_pass_omitted")
            try:
                fleet = ledger.latest_fleet_observation()
            except Exception:  # noqa: BLE001 - auxiliary evidence, never the run
                fleet = None
                if "fleet_omitted" not in summary.notes:
                    summary.notes.append("fleet_omitted")
            else:
                if fleet is None:
                    if "fleet_omitted" not in summary.notes:
                        summary.notes.append("fleet_omitted")
                else:
                    summary.fleet = fleet
                    summary.fleet_stale = now - fleet["observed_at"] > FLEET_STALE_SECONDS
                    if summary.fleet_stale and "fleet_stale" not in summary.notes:
                        summary.notes.append("fleet_stale")
        except Exception:  # noqa: BLE001 - an absent ledger must not fail the run
            summary.spend_micros = None
            summary.committed_micros = None
            summary.allowance_micros = None
            summary.remaining_micros = None
            summary.ledger_operations = {}
            summary.apply_pass = None
            for note in ("ledger_omitted", "fleet_omitted", "apply_pass_omitted"):
                if note not in summary.notes:
                    summary.notes.append(note)
        finally:
            if created:
                try:
                    ledger.close()
                except Exception:  # noqa: BLE001 - closing twice is harmless
                    pass


def _cheaper_types(prices, listed, percent):
    """Compare each watched type with the lowest listed price; ``None`` unless every listed type has a price."""
    lowest = {}
    for price in prices:
        name, micros = price["instance_type"], price["price_micros"]
        lowest[name] = min(micros, lowest.get(name, micros))
    if not set(listed) <= set(lowest):
        return None
    reference = min(lowest[name] for name in listed)
    return [
        {"instance_type": instance_type, "price_micros": micros, "reference_price_micros": reference}
        for instance_type, micros in lowest.items()
        if instance_type not in listed and micros * 100 <= reference * (100 - percent)
    ]


def _apply_pass(row):
    """Return the ledger's pass record in the closed label vocabulary, else ``None``."""
    finished_at = None if row is None else _number(row["finished_at"])
    if finished_at is None:
        return None
    decision, reason = row["decision"], row["reason"]
    return {
        "finished_at": finished_at,
        "decision": decision if decision in APPLY_DECISIONS else "other",
        "reason": "none" if reason is None else reason if reason in REASONS else "other",
        "unmet_demand": _counter(row["unmet_demand"]),
    }


def _operation_of(instance):
    """Return the ownership tag only when it is one this deployment wrote."""
    return _match(OPERATION_PATTERN, instance.tags.get("ci-burst:operation"))


def _record_for(state, instance_id, now):
    record = state["instances"].get(instance_id)
    if record is None:
        record = {
            "first_seen": now,
            "ended": None,
            "emitted": [],
            "steps": [],
            "errors": [],
            "registered": False,
            "exit_code": None,
            "job_process": None,
            "spot_interruption": None,
        }
        state["instances"][instance_id] = record
        return record, True
    return record, False


def _mark_read_failed(state, instance_id, now):
    """Date a record whose console read failed, as a read would. A worker that no read answered has none."""
    record = state["instances"].get(instance_id)
    if record is not None:
        record["seen"] = now
        record["console"] = "failed"


def _normalize_state(state):
    """Return a provider state this board can label, or ``unknown``."""
    return state if isinstance(state, str) and state in INSTANCE_STATES else "unknown"


def _merge_record(record, instance, facts, now, provider_state):
    """Merge this run's facts into the record without ever un-learning one.

    A console buffer scrolls, an instance ages out, and a provider read can come
    back empty. Evidence that was observed once stays observed: absence now is
    not proof that the marker never existed.
    """
    record["seen"] = now
    repeated = record.get("ended") is not None
    # Only the first final read writes ``ended``. After a backward clock step it can
    # be after the clock; the reader refuses such a file until the clock passes it,
    # as for a record dated after the clock. A changed end could reorder workers.
    if provider_state in CONSOLE_FINAL_STATES and record.get("ended") is None:
        record["ended"] = now
    # A worker that a read saw ended stays ended: a `stopped` one can later be read
    # `shutting-down`, and the brake classifies only an ended state.
    if record.get("ended") is None or provider_state in CONSOLE_FINAL_STATES:
        record["state"] = provider_state
    # A repeated read only adds evidence. The worker's description stays as the
    # first final read saw it, as on the release that never read it again: an
    # inventory that lost a tag must not unlink a worker from its operation.
    if not repeated:
        record["zone"] = _match(ZONE_PATTERN, instance.availability_zone)
        record["instance_type"] = _instance_type(instance.instance_type)
        record["operation"] = _operation_of(instance)
    for step in facts.steps:
        if step not in record["steps"]:
            record["steps"].append(step)
    for kind in facts.errors:
        if kind not in record["errors"] and len(record["errors"]) < MAX_ERROR_KINDS:
            record["errors"].append(kind)
    if facts.exit_code is not None and record.get("exit_code") is None:
        record["exit_code"] = facts.exit_code
    if facts.job_process is not None and record.get("job_process") is None:
        record["job_process"] = list(facts.job_process)
    if facts.spot_interruption is not None and record.get("spot_interruption") is None:
        record["spot_interruption"] = list(facts.spot_interruption)
    record["registered"] = bool(record.get("registered")) or facts.registered


def _count_unregistered(state, record):
    if not record.get("counted_unregistered"):
        record["counted_unregistered"] = True
        state["totals"]["unregistered"] = _increment(state["totals"]["unregistered"])


def _count_vanished(state, listed, now):
    """Count ended workers without a registration that the provider dropped.

    No read of such a worker can come any more. ``listed`` holds every instance
    the provider returned, so a worker whose read is deferred is not counted.
    """
    for instance_id, record in state["instances"].items():
        if (
            instance_id not in listed
            and record["ended"] is not None
            and not record["registered"]
            and now - record["seen"] > LISTED_AFTER_END_SECONDS
        ):
            _count_unregistered(state, record)


def _ended_record(state, instance):
    """Return the record when an earlier read observed a final state, else ``None``."""
    record = state["instances"].get(instance.instance_id)
    return record if record is not None and record["state"] in CONSOLE_FINAL_STATES else None


def _read_finished(state, instance):
    """True when this instance's console can no longer carry new evidence.

    It takes both facts. An exit marker alone means that the bootstrap finished,
    while the instance may still be running. A final provider state alone means
    that the worker ended, while the provider may not have published its console.
    A published exit marker counts too: the loader clears ``exit_code`` of a
    damaged or future-dated record, and such a record is no evidence, not a late
    console to read again.
    """
    record = _ended_record(state, instance)
    if record is None:
        return False
    return record["exit_code"] is not None or any(key.startswith("exit:") for key in record["emitted"])


def _events_for(instance, record, now, deployment):
    """Return the event lines for markers not emitted before, and mark them."""
    events = []
    base = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "deployment": deployment,
        "instance": instance.instance_id,
        # The record's description: a repeated read keeps what the first final read saw.
        "zone": record["zone"],
        "operation": record["operation"],
    }
    if record["instance_type"] is not None:
        base["instance_type"] = record["instance_type"]
    emitted = record["emitted"]

    def publish(marker, payload):
        key = marker
        if key in emitted:
            return
        emitted.append(key)
        event = dict(base)
        event["id"] = f"{instance.instance_id}:{marker}"
        event.update(payload)
        events.append(event)

    for step in record["steps"]:
        publish("step:" + step, {"event": "step", "step": step})
    if record.get("exit_code") is not None:
        publish(f"exit:{record['exit_code']}", {"event": "exit", "rc": record["exit_code"]})
    job_process = record.get("job_process")
    if job_process is not None:
        outcome, status = job_process
        publish(
            f"job-process:{outcome}:{status}",
            {"event": "job-process", "outcome": outcome, "rc": status},
        )
    for kind in record["errors"]:
        publish("error:" + kind, {"event": "error", "kind": kind})
    spot_interruption = record.get("spot_interruption")
    if spot_interruption is not None:
        action, host, runner = spot_interruption
        publish(
            f"spot-interruption:{action}:{host}:{runner or 'unknown'}",
            {
                "event": "spot-interruption",
                "reason": "spot_interruption",
                "action": action,
                "host": host,
                "runner": runner,
            },
        )
    return events


def refuse_outputs(config, outputs):
    """Refuse directories, protected inputs and files shared by output options.

    The directory of the ledger is not refused: the shipped unit writes there.
    """
    database = config.state.database
    history = Path(outputs["--state-file"]).parent / CONFIG_HISTORY_FILE
    inputs = [config.path] + [
        Path(f"{name}{suffix}")
        for name in (database, os.path.realpath(database))
        for suffix in ("", "-wal", "-shm", "-journal", ".lock")
    ]
    replaced = [history]
    if config.notify is not None:
        inputs += [path for files in config.notify.values() for path in files.values()]
        replaced.append(history.with_name(NOTIFY_STATE_FILE))
    # The run replaces these files. A symbolic link at the history path is left out, because it only
    # causes ``config_history_failed``, whatever it names.
    for path, other in itertools.product(replaced, inputs):
        if _same_file(path, other) and not (path == history and history.is_symlink()):
            raise Refusal("OUTPUT_REFUSED", f"{path.name} beside --state-file is a file that the run reads")
    inputs += replaced
    for option, path in outputs.items():
        if os.path.isdir(os.path.realpath(path)):
            raise Refusal("OUTPUT_REFUSED", f"{option} is a directory")
        if any(_same_file(path, other) for other in inputs):
            raise Refusal("OUTPUT_REFUSED", f"{option} is the configuration, a file of the ledger, the configuration history, or a file of a notification channel")
    for (first, path), (second, other) in itertools.combinations(outputs.items(), 2):
        if _same_file(path, other):
            raise Refusal("OUTPUT_REFUSED", f"{first} and {second} name the same file")


def _same_file(first, second):
    """Whether two paths name one file: by resolved name, or by identity for a hard link."""
    if os.path.realpath(first) == os.path.realpath(second):
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _config_snapshot(config):
    """Return what one record of the configuration history holds.

    Only the values named here are stored. Every other setting reaches the file
    as one digest, so a record never holds an address or a repository name. A
    zone candidate that follows the top-level template version adds no version
    to the digest, so moving that version does not also change the digest. An
    absent router key adds nothing either, so the digest is that of the releases
    before the key and an update of the program records no change. An absent
    ``token_file`` on either token source adds nothing either, so a ``token_env``
    configuration keeps the digest of earlier releases, and so does a
    deployment without ``[notify]``.
    """
    rest = asdict(config)
    del rest["path"]
    version = rest["aws"].pop("launch_template_version")
    if rest["aws"]["router_instance_id"] is None:
        del rest["aws"]["router_instance_id"]
    if rest["forgejo"]["token_file"] is None:
        del rest["forgejo"]["token_file"]
    if rest["registration_cleanup"] is not None and rest["registration_cleanup"]["token_file"] is None:
        del rest["registration_cleanup"]["token_file"]
    if rest["notify"] is None:
        del rest["notify"]
    for zone in rest["aws"]["zones"]:
        if zone["launch_template_version"] == version:
            zone["launch_template_version"] = None
    snapshot = {
        "controller.max_instances": rest["controller"].pop("max_instances"),
        "controller.min_queue_wait_seconds": rest["controller"].pop("min_queue_wait_seconds"),
        "budget.allowance": format_money(rest["budget"].pop("allowance")),
        "aws.max_spot_price": format_money(rest["aws"].pop("max_spot_price")),
        "aws.launch_template_version": version,
        "aws.instance_types": list(rest["aws"].pop("instance_types")),
    }
    # Named only when set, so an update of the program records no change.
    prefer_cheaper = rest["aws"].pop("prefer_cheaper_by_percent")
    if prefer_cheaper:
        snapshot["aws.prefer_cheaper_by_percent"] = prefer_cheaper
    watched = rest["aws"].pop("watch_instance_types")
    watch_saving = rest["aws"].pop("watch_saving_percent")
    if watched:
        snapshot["aws.watch_instance_types"] = list(watched)
        snapshot["aws.watch_saving_percent"] = watch_saving
    others = json.dumps(rest, sort_keys=True, default=str).encode("utf-8")
    snapshot["other_settings_sha256"] = hashlib.sha256(others).hexdigest()
    return snapshot


def _record_config(path, config, now):
    """Append the configuration to its history when it differs from the last record.

    Only the last line is compared, and one that does not decode counts as
    different. A line without its newline is closed first, so it never joins the
    new record.
    """
    content = _read_event_file(path, MAX_CONFIG_HISTORY_BYTES) or b""
    snapshot = _config_snapshot(config)
    lines = content.splitlines()
    try:
        last = json.loads(lines[-1]) if lines else None
    except (ValueError, RecursionError):
        last = None
    if isinstance(last, dict):
        last.pop("ts", None)
        if last == snapshot:
            return
    if content and not content.endswith(b"\n"):
        content += b"\n"
    record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), **snapshot}
    content += (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    _write_atomic(path, _newest_lines(content, MAX_CONFIG_HISTORY_BYTES))


def _newest_lines(content, limit):
    """Return ``content``, or its newest whole lines when it is above ``limit`` bytes."""
    if len(content) <= limit:
        return content
    tail = content[-limit:]
    return tail[tail.find(b"\n") + 1 :]


def _read_event_file(path, limit=None):
    """Return the bytes of the event file at ``path``, or ``None`` when there is none.

    The file is opened as the record is (``_open_for_reading``): without blocking,
    so a FIFO with no writer cannot stop a run that holds its locks, and without
    following a link. Only an open that raises ``FileNotFoundError`` is an
    absent file. A link, a directory, a FIFO, another entry that is not a regular
    file and any other error, an error after the open included, raise ``OSError``,
    and so does a read that would block: it returns no part of the file. A file
    above ``limit`` bytes raises ``OSError`` before any of it is read.
    """
    try:
        stream = open(path, "rb", buffering=0, opener=_open_for_reading)
    except FileNotFoundError:
        return None
    with stream:
        descriptor = stream.fileno()
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"the event path is not a regular file: {path}")
        if limit is not None and info.st_size > limit:
            raise OSError(f"the file is above its bound: {path}")
        return _read_to_end(descriptor)


#: Rotation keeps the newest lines well below the bound, so that the next
#: replacement is far away.
EVENT_TRIM_BYTES = MAX_EVENTS_BYTES // 2


def _append_events(path, events):
    """Publish new event lines, appending in place and rotating when outgrown.

    A run with no new event writes nothing: the file keeps its bytes and its inode,
    so a collector that reads it by path does not read the whole history again. A
    run with new events appends only its lines to the same file, after the earlier
    lines, which are this command's own output and are carried forward as they
    are. The file is replaced whole only when the new lines would pass
    ``MAX_EVENTS_BYTES``; the replacement keeps the newest whole lines up to
    ``EVENT_TRIM_BYTES``, so the next replacement is far away. A new file is
    created whole by the same replacement. The file is a bounded publication, not
    an unbounded WAL.

    An append is not atomic, so a crash in the middle of one can leave an
    incomplete last line. The next run that appends drops that tail before it
    appends and returns ``True``, so the run can note the repair; a run with no
    new event leaves the file untouched.

    The file is read on every run (``_read_event_file``). Only a missing file is
    an empty stream. Any other failure to read the file fails the run here, before
    it writes or replaces a file: a file that this run cannot read must not be
    appended to or replaced by the lines of this run alone.
    """
    path = Path(path)
    content = _read_event_file(path)
    if not events:
        return False
    dropped_tail = False
    if content and not content.endswith(b"\n"):
        content = content[: content.rfind(b"\n") + 1]
        dropped_tail = True
    lines = "".join(json.dumps(event, sort_keys=True) + "\n" for event in events).encode("utf-8")
    if content is None:
        if len(lines) > MAX_EVENTS_BYTES:
            _write_atomic(path, _newest_lines(lines, EVENT_TRIM_BYTES))
        else:
            _write_atomic(path, lines)
        return dropped_tail
    if len(content) + len(lines) > MAX_EVENTS_BYTES:
        _write_atomic(path, _newest_lines(content + lines, EVENT_TRIM_BYTES))
        return dropped_tail
    _append_in_place(path, len(content) if dropped_tail else None, lines)
    return dropped_tail


def _append_in_place(path, truncate_to, content):
    """Append ``content`` to the regular file at ``path`` without a link or a block.

    The open refuses a link and does not block on a FIFO; a descriptor that is not
    a regular file is refused before anything is written. ``truncate_to``, when
    not ``None``, drops an incomplete last line first. The data is synced to the
    file before the function returns.
    """
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(f"the event path is not a regular file: {path}")
        if truncate_to is not None:
            os.ftruncate(descriptor, truncate_to)
        remaining = memoryview(content)
        while remaining:
            written = os.write(descriptor, remaining)
            remaining = remaining[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_atomic(path, content, *, times=None, mode=0o600):
    """Replace a file atomically, in its own directory.

    A collector may read the file at any moment; a partial write would be a torn
    sample, so the content (text, or bytes that are written as they are) is
    written beside it and renamed into place. ``times``, an access time and a
    modification time in nanoseconds, is set on the new file before the rename,
    so that the file is never seen under another time; ``mode`` is set in the same
    way. The rename is synced to its
    directory before the function returns, so a later write cannot become durable
    ahead of it.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=".ci-burst-", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(content if isinstance(content, bytes) else content.encode("utf-8"))
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        if times is not None:
            os.utime(temporary, ns=times)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    # Outside the handler above: the rename has moved the temporary file, so a failed
    # sync has nothing to unlink, and the error still propagates.
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


@contextlib.contextmanager
def _directory_locks(*paths):
    """Hold an exclusive lock on the directory of each of ``paths`` while the block runs.

    A set of export files has one writer (``docs/observation.md``, "One writer").
    The locks are a guard that makes an accidental second run wait until the
    first releases them; they attach no guarantee. The lock is on the directory
    and not on a file, so a run creates no file for it and no output path can
    replace it. The directories are created first and opened, and each is locked
    once, in the order of its device and inode numbers, so two runs that reach
    one directory under different paths never wait for each other in a circle.
    The launch evidence reader takes no lock.
    """
    opened = {}
    try:
        for path in paths:
            directory = Path(path).parent
            directory.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            status = os.fstat(descriptor)
            identity = (status.st_dev, status.st_ino)
            if identity in opened:
                os.close(descriptor)
            else:
                opened[identity] = descriptor
        for identity in sorted(opened):
            fcntl.flock(opened[identity], fcntl.LOCK_EX)
        yield
    finally:
        for descriptor in opened.values():
            os.close(descriptor)


def _publish(state_file, record_text, times, metrics_file, metrics_text):
    """Save the record, replace the metrics textfile, then advance the record's time.

    The cumulative counters live in the record and the textfile publishes them.
    A collector must never read a total that a later run lowers, so the record is
    saved first: the textfile never carries a total that the record on disk
    lacks, whether a write fails or the process stops. The record is saved under
    ``times``, the times of the record that the run read, or the epoch when it read
    none, because the modification time is the launch evidence heartbeat: a run
    that fails must not advance it, and the reader takes a file with the epoch for
    ``stale``. It is advanced last, after the textfile is replaced.

    Returns the record's times after it advanced them. A later save of the same
    run passes those, so a save that fails never advances the time beyond the
    last complete one.

    A run that cannot replace the textfile leaves the record as it saved it, under
    those times. Its events were published before the record was saved, so the
    next run does not emit them again.
    """
    _write_atomic(state_file, record_text, times=times)
    _write_atomic(metrics_file, metrics_text)
    os.utime(state_file)
    status = os.stat(state_file)
    return (status.st_atime_ns, status.st_mtime_ns)


def render_metrics(summary, now, console_reads_total):
    """Render one Prometheus textfile. Every series names the deployment."""
    lines = []

    def emit(name, kind, help_text, samples):
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {kind}")
        for labels, value in samples:
            pairs = {"deployment": summary.deployment}
            pairs.update(labels)
            rendered = ",".join(f'{key}="{_label(val)}"' for key, val in pairs.items())
            lines.append(f"{name}{{{rendered}}} {value}")

    def total(name):
        value = summary.totals.get(name)
        return value if isinstance(value, int) else 0

    emit(
        "ci_burst_worker_instances",
        "gauge",
        "Owned worker instances by provider state.",
        [({"state": state}, count) for state, count in summary.states.items()],
    )
    emit(
        "ci_burst_worker_launches_total",
        "counter",
        "Owned worker instances observed since the observation record was created.",
        [({}, total("launches"))],
    )
    emit(
        "ci_burst_worker_registered_total",
        "counter",
        "Workers whose console has ever shown the registration step.",
        [({}, total("registered"))],
    )
    emit(
        "ci_burst_worker_unregistered_total",
        "counter",
        "Workers without the registration step that showed an exit marker, or that ended and that the provider no longer lists.",
        [({}, total("unregistered"))],
    )
    if summary.spend_micros is not None:
        emit(
            "ci_burst_spend_micros",
            "gauge",
            "Tracked cost of operations admitted in the current budget window, in micros.",
            [({}, summary.spend_micros)],
        )
        emit(
            "ci_burst_committed_micros",
            "gauge",
            "Tracked window cost plus the worst-case remaining life of every non-terminal operation.",
            [({}, summary.committed_micros)],
        )
        emit(
            "ci_burst_allowance_micros",
            "gauge",
            "Configured allowance of the current budget window, in micros.",
            [({}, summary.allowance_micros)],
        )
        emit(
            "ci_burst_remaining_micros",
            "gauge",
            "Allowance minus the current commitment; admission needs this to stay positive.",
            [({}, summary.remaining_micros)],
        )
        emit(
            "ci_burst_ledger_operations",
            "gauge",
            "Ledger operations by state.",
            [({"state": state}, count) for state, count in summary.ledger_operations.items()],
        )
    if summary.fleet is not None:
        emit(
            "ci_burst_fleet_observation_timestamp_seconds",
            "gauge",
            "Unix time of the newest controller fleet snapshot.",
            [({}, int(summary.fleet["observed_at"]))],
        )
        if not summary.fleet_stale:
            running = summary.fleet["running_attempts"]
            active = summary.fleet["active_registrations"]
            emit(
                "ci_burst_fleet_running_attempts",
                "gauge",
                "Running job attempts with labels the configured worker supports, from the newest fleet snapshot.",
                [({}, running)],
            )
            emit(
                "ci_burst_fleet_active_registrations",
                "gauge",
                "Active or idle ephemeral runner registrations in the newest fleet snapshot.",
                [({}, active)],
            )
            emit(
                "ci_burst_fleet_idle_registrations",
                "gauge",
                "Active or idle ephemeral registrations with no running attempt to account for; the endpoints are not atomic, so this is an estimate.",
                [({}, max(0, active - running))],
            )
    if summary.apply_pass is not None:
        emit(
            "ci_burst_apply_last_pass_timestamp_seconds",
            "gauge",
            "Unix time of the last finished apply pass.",
            [({}, int(summary.apply_pass["finished_at"]))],
        )
        emit(
            "ci_burst_apply_last_decision",
            "gauge",
            "Decision and first reason of the last finished apply pass; the value is always 1.",
            [({key: summary.apply_pass[key] for key in ("decision", "reason")}, 1)],
        )
        if summary.apply_pass["unmet_demand"] is not None:
            emit(
                "ci_burst_apply_unmet_demand",
                "gauge",
                "Waiting jobs that the last finished apply pass wanted to cover and did not.",
                [({}, summary.apply_pass["unmet_demand"])],
            )
    if summary.router_running is not None:
        emit(
            "ci_burst_router_running",
            "gauge",
            "1 while the provider reports the configured router as running, else 0; absent when that is not known.",
            [({}, int(summary.router_running))],
        )
    if summary.spot_prices:
        emit(
            "ci_burst_spot_price_micros",
            "gauge",
            "Spot price of one hour of a listed or watched instance type, in micros.",
            [({key: price[key] for key in ("instance_type", "availability_zone", "use")}, price["price_micros"])
             for price in summary.spot_prices],
        )
    watched = dict.fromkeys(price["instance_type"] for price in summary.spot_prices if price["use"] == "watched")
    if summary.cheaper_types is not None and watched:
        cheaper = {entry["instance_type"] for entry in summary.cheaper_types}
        emit(
            "ci_burst_cheaper_type_available",
            "gauge",
            "1 while a watched type, which is no candidate of a new launch, is cheaper than every listed type by the set percentage.",
            [({"instance_type": instance_type}, int(instance_type in cheaper)) for instance_type in watched],
        )
    emit(
        "ci_burst_pause_active",
        "gauge",
        "1 while the operator pause is in force, also when its state cannot be read; else 0.",
        [({}, int(summary.pause is not None))],
    )
    if summary.pause is not None and summary.pause.until is not None:
        emit(
            "ci_burst_pause_until_timestamp_seconds",
            "gauge",
            "Unix time at which the operator pause ends, with the reason that the operator gave.",
            [({"reason": summary.pause.text}, summary.pause.until)],
        )
    emit(
        "ci_burst_export_last_run_timestamp_seconds",
        "gauge",
        "Unix time of the last observation run that wrote this file.",
        [({}, int(now))],
    )
    emit(
        "ci_burst_export_duration_seconds",
        "gauge",
        "Wall-clock duration of the last observation run.",
        [({}, round(summary.duration, 3))],
    )
    emit(
        "ci_burst_export_console_reads_total",
        "counter",
        "Console reads performed since the observation record was created.",
        [({}, console_reads_total)],
    )
    return "\n".join(lines) + "\n"


def _label(value):
    """Escape one label value for the Prometheus text format."""
    if value is None:
        return ""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
