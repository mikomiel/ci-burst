import io
import contextlib
import dataclasses
import errno
import fcntl
import itertools
import json
import os
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import ci_burst.export as export_module
from ci_burst import pause
from ci_burst.aws import MAX_CONSOLE_BYTES, Aws, SpotQuote
from ci_burst.config import load
from ci_burst.errors import ConfigRefusal, ProviderRefusal
from ci_burst.export import (
    CONSOLE_FINAL_STATES,
    EVENT_TRIM_BYTES,
    MAX_CONSOLE_READS,
    MAX_EVENTS_BYTES,
    POST_REGISTRATION_STEPS,
    REPEATED_READ_SECONDS,
    STATE_VERSION,
    STEP_NAMES,
    UNREADABLE_RECORD,
    Exporter,
    _append_events,
    _config_snapshot,
    _publish,
    _read_record,
    default_record_path,
    load_state,
    parse_console,
    prune_state,
)
from ci_burst.launch_evidence import FUTILE, RECORD_FIELDS, REGISTERED, classify, read_launch_evidence
from ci_burst.report import build

from support import (
    FakeAws,
    futile_record,
    instance,
    ledger_holding,
    operation_hex,
    registered_record,
    write_config,
    write_observed,
)

NOW = 1_800_000_000.0

#: Stands for a key that a stored record lacks.
ABSENT = "(absent)"

CLEAN_BOOT = """\
[    9.7] cloud-init[400]: STEP mount-options
[   10.7] cloud-init[400]: STEP register
[   10.8] cloud-init[400]: runner: burst-ip-10-0-0-1, with version: v1, ephemeral: true, declared successfully
[   10.9] cloud-init[400]: STEP job
[   24.0] cloud-init[400]: bootstrap exiting rc=0
"""

#: A worker whose claim window passed with no job: the claim-timeout marker,
#: then the exit marker with status 0. No `STEP job` and no one-job marker,
#: because no job attempt happened.
IDLE_WORKER = """\
[    9.7] cloud-init[400]: STEP mount-options
[   10.7] cloud-init[400]: STEP register
[   10.8] cloud-init[400]: runner: burst-ip-10-0-0-1, with version: v1, ephemeral: true, declared successfully
[  311.0] cloud-init[400]: Error: no task received
[  311.1] cloud-init[400]: STEP claim-timeout
[  311.2] cloud-init[400]: bootstrap exiting rc=0
"""

FAILED_PING = """\
[   12.1] cloud-init[477]: level=error msg="Cannot ping the Forgejo instance server" error="deadline_exceeded: Post \\"https://forgejo.example/api\\": context deadline exceeded"
[   12.2] cloud-init[477]: bootstrap exiting rc=1
"""

SSM_TIMEOUT = """\
[    9.9] cloud-init[410]: level=error msg="Connect timeout on endpoint URL: \\"https://ssm.eu-central-1.amazonaws.com/\\""
"""

NOISE = """\
[    1.0] kernel: random line that matches nothing
[    1.1] kernel: another line
"""

ONE_JOB_COMPLETED = "cloud-init: bootstrap one-job completed rc=0\n"
ONE_JOB_FAILED = "cloud-init: bootstrap one-job failed rc=42\n"
ONE_JOB_TIMEOUT = "cloud-init: bootstrap one-job timeout rc=124\n"
ONE_JOB_UNSHIPPED = """\
cloud-init: bootstrap one-job cancelled rc=3
cloud-init: bootstrap one-job completed rc=1
cloud-init: bootstrap one-job timeout rc=9
cloud-init: bootstrap one-job failed rc=0
cloud-init: bootstrap one-job failed rc=124
"""

SPOT_NOTICE = """\
cloud-init: STEP job
cloud-init: bootstrap spot-interruption action=terminate host=ip-10-0-0-1 runner=0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b
cloud-init: bootstrap one-job failed rc=143
cloud-init: bootstrap exiting rc=143
"""


class ParseConsoleTests(unittest.TestCase):
    def test_clean_boot_yields_steps_and_clean_exit(self):
        facts = parse_console(CLEAN_BOOT)
        self.assertEqual(facts.steps, ("mount-options", "register", "job"))
        self.assertEqual(facts.exit_code, 0)
        self.assertEqual(facts.errors, ())
        self.assertTrue(facts.registered)
        self.assertIsNone(facts.job_process)

    def test_each_one_job_process_marker_keeps_its_outcome_and_status(self):
        for text, expected in (
            (ONE_JOB_COMPLETED, ("completed", 0)),
            (ONE_JOB_FAILED, ("failed", 42)),
            (ONE_JOB_TIMEOUT, ("timeout", 124)),
        ):
            with self.subTest(text=text.strip()):
                facts = parse_console(text)
                self.assertEqual(facts.job_process, expected)
                self.assertIsNone(facts.exit_code)
                self.assertEqual(facts.steps, ())

    def test_an_unshipped_one_job_outcome_is_ignored(self):
        # A closed vocabulary, not a pattern: a forged outcome or a status the
        # bootstrap cannot pair with it is not a marker.
        facts = parse_console(ONE_JOB_UNSHIPPED)
        self.assertIsNone(facts.job_process)
        self.assertIsNone(facts.exit_code)

    def test_the_process_marker_is_distinct_from_the_exit_marker(self):
        facts = parse_console(CLEAN_BOOT + ONE_JOB_FAILED)
        self.assertEqual(facts.exit_code, 0)
        self.assertEqual(facts.job_process, ("failed", 42))
        self.assertEqual(facts.steps.count("job"), 1)

    def test_a_spot_notice_keeps_its_action_worker_host_and_registration(self):
        facts = parse_console(SPOT_NOTICE)
        self.assertEqual(
            facts.spot_interruption, ("terminate", "ip-10-0-0-1", "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b")
        )
        # The notice is not a step: it says nothing about which job step ran.
        self.assertEqual(facts.steps, ("job",))

    def test_the_notice_action_host_and_runner_are_a_closed_vocabulary(self):
        runner = "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"
        for line, expected in (
            (
                f"bootstrap spot-interruption action=stop host=ip-10-0-0-1 runner={runner}",
                ("stop", "ip-10-0-0-1", runner),
            ),
            (
                f"bootstrap spot-interruption action=hibernate host=ip-10-0-0-1 runner={runner}",
                ("hibernate", "ip-10-0-0-1", runner),
            ),
            (
                # The shipped fallbacks: a notice with no documented action, and
                # one that arrives before the runner registered.
                f"bootstrap spot-interruption action=unknown host=ip-10-0-0-1 runner={runner}",
                ("unknown", "ip-10-0-0-1", runner),
            ),
            (
                "bootstrap spot-interruption action=terminate host=ip-10-0-0-1 runner=unknown",
                ("terminate", "ip-10-0-0-1", None),
            ),
        ):
            with self.subTest(line=line):
                self.assertEqual(parse_console(line).spot_interruption, expected)

    def test_an_unshipped_notice_value_is_not_a_marker(self):
        # Every published value is validated rather than trusted: a forged
        # action, an uppercase action, an empty or traversing host and a
        # malformed registration id are not markers, and the line contributes
        # nothing.
        for line in (
            "bootstrap spot-interruption action=evacuate host=ip-10-0-0-1 runner=unknown",
            "bootstrap spot-interruption action=TERMINATE host=ip-10-0-0-1 runner=unknown",
            "bootstrap spot-interruption action=terminate host= runner=unknown",
            "bootstrap spot-interruption action=terminate host=../../etc/passwd runner=unknown",
            "bootstrap spot-interruption action=terminate host=ip-10-0-0-1 runner=not-a-uuid",
            "bootstrap spot-interruption action=terminate host=ip-10-0-0-1",
            "bootstrap spot-interruption action=terminate",
        ):
            with self.subTest(line=line):
                facts = parse_console(line)
                self.assertIsNone(facts.spot_interruption)
                self.assertEqual(facts.steps, ())

    def test_duplicated_serial_stream_is_deduplicated(self):
        facts = parse_console(CLEAN_BOOT + CLEAN_BOOT)
        self.assertEqual(facts.steps.count("register"), 1)
        self.assertEqual(facts.exit_code, 0)

    #: One line per marker kind, and the fact that it sets.
    MARKERS = (
        ("STEP register up=12s", "steps", ("register",)),
        ("STEP register", "steps", ("register",)),
        ("bootstrap exiting rc=7", "exit_code", 7),
        ("bootstrap one-job failed rc=42", "job_process", ("failed", 42)),
        (
            "bootstrap spot-interruption action=stop host=ip-10-0-0-1 runner=unknown",
            "spot_interruption",
            ("stop", "ip-10-0-0-1", None),
        ),
    )

    def test_a_marker_counts_after_each_known_console_prefix(self):
        for prefix in (
            "",
            "cloud-init[400]: ",
            "[   10.7] cloud-init[400]: ",
            "ip-10-0-0-1 login: [   10.7] cloud-init[400]: ",
            "\x1b[6n\x1b[32766;32766H[   10.7] cloud-init[400]: ",
            # The other writer had not ended its line when cloud-init wrote its copy.
            "other te[   10.7] cloud-init[400]: ",
        ):
            for marker, field, value in self.MARKERS:
                with self.subTest(prefix=prefix, marker=marker):
                    self.assertEqual(getattr(parse_console(prefix + marker), field), value)

    def test_a_marker_counts_when_the_other_writer_continues_its_line(self):
        for marker, field, value in self.MARKERS:
            with self.subTest(marker=marker):
                facts = parse_console(f"{marker} [   10.7] cloud-init[400]: STEP job")
                self.assertEqual(getattr(facts, field), value)

    def test_marker_text_later_in_a_line_is_not_a_marker(self):
        for prefix in (
            "other text ",
            'time="2026-01-01T00:00:00Z" level=info msg="',
            "[   10.7] cloud-init[400]: other text ",
            "[   10.7] other[400]: ",
            "  | ",
            "[   10.7] cloud-init[400]:   | ",
            "  | [   10.7] cloud-init[400]: ",
        ):
            for marker, _, _ in self.MARKERS:
                with self.subTest(prefix=prefix, marker=marker):
                    self.assertEqual(parse_console(prefix + marker), parse_console(""))

    def test_only_a_line_feed_ends_a_line(self):
        for separator in "\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029":
            for marker, _, _ in self.MARKERS:
                with self.subTest(separator=separator, marker=marker):
                    text = f"  | job output{separator}{marker}\n"
                    self.assertEqual(parse_console(text), parse_console(""))
        for marker, field, value in self.MARKERS:
            with self.subTest(marker=marker):
                facts = parse_console(f"  | job output\r\n{marker}\r\n")
                self.assertEqual(getattr(facts, field), value)

    def test_a_failure_is_classified_anywhere_in_a_line(self):
        for prefix in ("", "  | ", "other text ", "[   10.7] cloud-init[400]: "):
            with self.subTest(prefix=prefix):
                facts = parse_console(f"{prefix}level=error msg=synthetic")
                self.assertEqual(facts.errors, ("runner_error",))

    def test_ping_failure_names_the_kind_and_publishes_no_line(self):
        facts = parse_console(FAILED_PING)
        self.assertEqual(facts.errors, ("forgejo_ping",))
        self.assertEqual(facts.exit_code, 1)
        self.assertFalse(facts.registered)

    def test_ssm_timeout_is_classified(self):
        self.assertEqual(parse_console(SSM_TIMEOUT).errors, ("ssm_timeout",))

    def test_unrelated_text_is_ignored(self):
        facts = parse_console(NOISE)
        self.assertEqual(facts.steps, ())
        self.assertEqual(facts.errors, ())
        self.assertIsNone(facts.exit_code)

    def test_an_unshipped_step_name_is_not_a_marker(self):
        # A closed set, not a pattern: an image cannot publish an arbitrary name.
        facts = parse_console("cloud-init: STEP credential=synthetic-value\n")
        self.assertEqual(facts.steps, ())
        self.assertFalse(facts.registered)

    def test_a_claim_timeout_is_a_known_step_and_not_a_failure(self):
        facts = parse_console(IDLE_WORKER)
        self.assertEqual(facts.steps, ("mount-options", "register", "claim-timeout"))
        self.assertTrue(facts.registered)
        self.assertEqual(facts.exit_code, 0)
        # The runner's no-task line is not a failure kind, and no job ran.
        self.assertEqual(facts.errors, ())
        self.assertIsNone(facts.job_process)

    def test_a_lookalike_of_the_claim_timeout_step_is_not_a_marker(self):
        facts = parse_console(
            "cloud-init: STEP claim-timeouts\ncloud-init: STEP claim-timeout-x\n"
        )
        self.assertEqual(facts.steps, ())

    def test_error_kinds_are_bounded_and_deduplicated(self):
        text = "\n".join(
            [
                "level=error msg=\"Cannot ping the Forgejo instance server\"",
                "level=error msg=\"Connect timeout on endpoint URL\"",
                "level=error msg=\"Unable to locate package wireguard-tools\"",
                "level=error msg=\"Failed to register runner\"",
                "level=error msg=\"something else\"",
                "level=error msg=\"Cannot ping the Forgejo instance server\"",
            ]
        )
        facts = parse_console(text)
        self.assertEqual(len(facts.errors), 3)
        self.assertEqual(len(set(facts.errors)), 3)

    def test_empty_console_has_no_facts(self):
        facts = parse_console("")
        self.assertEqual(facts.steps, ())
        self.assertEqual(facts.errors, ())
        self.assertIsNone(facts.exit_code)
        self.assertFalse(facts.registered)


class BackgroundRun:
    """One export run in a thread, with a handshake at its lock and after it.

    ``at_lock`` is set when the run calls ``flock``, and ``past_lock`` when it
    makes its first provider call, which comes after its locks. A paused run then
    waits for ``resume`` while it holds them. Use it inside
    ``ExportCase.watching_locks``, which sets ``at_lock``.
    """

    def __init__(self, case, exporter, *, pause=False, now=NOW, **paths):
        self.at_lock = threading.Event()
        self.past_lock = threading.Event()
        self.resume = threading.Event()
        if not pause:
            self.resume.set()
        self.outcome = []

        def provider_call():
            self.past_lock.set()
            self.resume.wait(10)

        exporter.aws.on_owned_instances = provider_call
        paths = {"events_file": case.events, "metrics_file": case.metrics, "state_file": case.state_file} | paths

        def target():
            case.runs[threading.get_ident()] = self
            try:
                self.outcome.append(exporter.run(now=now, **paths))
            except BaseException as error:  # noqa: BLE001 - reported to the test thread
                self.outcome.append(error)

        self.thread = threading.Thread(target=target, daemon=True)
        case.addCleanup(self.finish)

    def start(self):
        self.thread.start()
        return self

    def waits(self):
        """True when the run reached its lock and did not get past it."""
        return self.at_lock.wait(5) and not self.past_lock.wait(0.2)

    def finish(self):
        """Let the run go on, wait for it and return its result."""
        self.resume.set()
        if self.thread.is_alive():
            self.thread.join(10)
        return self.outcome[0] if self.outcome else None


class ExportCase(unittest.TestCase):
    @contextlib.contextmanager
    def watching_locks(self):
        """Set ``at_lock`` of a ``BackgroundRun`` when its thread calls ``flock``."""
        self.runs = {}
        real_flock = fcntl.flock

        def flock(descriptor, operation):
            run = self.runs.get(threading.get_ident())
            if run is not None:
                run.at_lock.set()
            return real_flock(descriptor, operation)

        with mock.patch("fcntl.flock", flock):
            yield

    @contextlib.contextmanager
    def holding(self, directory):
        """Hold the lock of ``directory`` as another run would."""
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.events = self.root / "state" / "export" / "worker-events.ndjson"
        self.metrics = self.root / "textfile" / "ci-burst.prom"
        self.state_file = self.root / "state" / "export" / "observed.json"

    def build(self, instances, consoles, ledger=None, max_instances=None):
        extra = {"controller": {"max_instances": max_instances}} if max_instances is not None else {}
        config = load(
            write_config(
                self.root,
                config={"state": {"database": str(self.root / "state" / "state.sqlite3")}} | extra,
            )
        )
        aws = FakeAws(instances=instances)
        aws.consoles = consoles
        exporter = Exporter(config, aws=aws, ledger=ledger, clock=lambda: NOW)
        # Elapsed time stands still, so host load cannot end the repeated reads.
        # The tests of that time budget set their own clock.
        exporter.monotonic = lambda: 0.0
        return exporter

    def console_read_calls(self, exporter):
        """Return the run's console reads as one list: first reads, then repeated reads."""
        reads = [identifier for call in exporter.aws.calls if call[0] == "console_output" for identifier in call[1]]
        return [reads] if reads else []

    def run_export(self, exporter, now=NOW):
        return exporter.run(
            events_file=self.events,
            metrics_file=self.metrics,
            state_file=self.state_file,
            now=now,
        )

    def events_read(self):
        return [json.loads(line) for line in self.events.read_text().splitlines() if line]


class ExporterTests(ExportCase):
    def test_first_run_emits_one_event_per_marker_with_a_stable_identity(self):
        exporter = self.build(
            [instance("i-0123456789abcdef0", zone="eu-central-1a"), instance("i-0123456789abcdef1", state="terminated", zone="eu-central-1b")],
            {"i-0123456789abcdef0": CLEAN_BOOT, "i-0123456789abcdef1": FAILED_PING},
        )
        result = self.run_export(exporter)
        self.assertEqual(result["decision"], "reported")
        events = self.events_read()
        identities = [event["id"] for event in events]
        self.assertIn("i-0123456789abcdef0:step:register", identities)
        self.assertIn("i-0123456789abcdef1:error:forgejo_ping", identities)
        self.assertEqual(len(identities), len(set(identities)))
        register = next(event for event in events if event.get("step") == "register")
        self.assertEqual(register["zone"], "eu-central-1a")
        self.assertEqual(result["events_emitted"], len(events))

    def test_a_zone_of_a_multi_segment_region_is_published(self):
        exporter = self.build(
            [instance("i-0123456789abcdef0", zone="us-gov-west-1a")], {"i-0123456789abcdef0": CLEAN_BOOT}
        )
        self.run_export(exporter)
        self.assertEqual({event["zone"] for event in self.events_read()}, {"us-gov-west-1a"})

    def test_an_instance_type_is_published_on_every_event_kind(self):
        typed = dataclasses.replace(
            instance("i-0123456789abcdef0", state="terminated", zone="eu-central-1a"),
            instance_type="m8g.xlarge",
        )
        failed = dataclasses.replace(
            instance("i-0123456789abcdef1", state="terminated", zone="eu-central-1b"),
            instance_type="m8g.xlarge",
        )
        exporter = self.build(
            [typed, failed],
            {"i-0123456789abcdef0": SPOT_NOTICE, "i-0123456789abcdef1": FAILED_PING},
        )
        self.run_export(exporter)
        events = self.events_read()
        self.assertEqual(
            {event["event"] for event in events}, {"step", "exit", "job-process", "error", "spot-interruption"}
        )
        for event in events:
            with self.subTest(event=event["id"]):
                self.assertEqual(event["instance_type"], "m8g.xlarge")
        record = json.loads(self.state_file.read_text())["instances"]["i-0123456789abcdef0"]
        self.assertEqual(record["instance_type"], "m8g.xlarge")

    def test_a_type_reported_after_the_events_were_emitted_adds_no_event(self):
        untyped = instance("i-0123456789abcdef0", zone="eu-central-1a")
        consoles = {"i-0123456789abcdef0": CLEAN_BOOT}
        self.run_export(self.build([untyped], consoles))
        before = self.events_read()
        self.assertTrue(before)
        self.assertTrue(all("instance_type" not in event for event in before))
        emitted = json.loads(self.state_file.read_text())["instances"]["i-0123456789abcdef0"]["emitted"]
        self.assertTrue(emitted)
        typed = dataclasses.replace(untyped, instance_type="m8g.xlarge")
        result = self.run_export(self.build([typed], consoles))
        self.assertEqual(result["events_emitted"], 0)
        self.assertEqual([event["id"] for event in self.events_read()], [event["id"] for event in before])
        record = json.loads(self.state_file.read_text())["instances"]["i-0123456789abcdef0"]
        self.assertEqual(record["emitted"], emitted)
        self.assertEqual(record["instance_type"], "m8g.xlarge")

    def test_every_configurable_instance_type_is_published_and_retained(self):
        for value in ("m7i.metal-24xl", "u-6tb1.112xlarge", "m8g.xlarge"):
            with self.subTest(value=value):
                self.setUp()
                typed = dataclasses.replace(instance("i-0123456789abcdef0"), instance_type=value)
                self.run_export(self.build([typed], {"i-0123456789abcdef0": CLEAN_BOOT}))
                events = self.events_read()
                self.assertTrue(events)
                self.assertTrue(all(event["instance_type"] == value for event in events))
                record = json.loads(self.state_file.read_text())["instances"]["i-0123456789abcdef0"]
                self.assertEqual(record["instance_type"], value)
                # A rerun carries the retained lines forward.
                self.run_export(self.build([typed], {"i-0123456789abcdef0": CLEAN_BOOT}))
                self.assertEqual(self.events_read(), events)

    def test_an_over_long_instance_type_is_not_published(self):
        value = "m" + "a" * 60 + ".xlarge"
        typed = dataclasses.replace(instance("i-0123456789abcdef0"), instance_type=value)
        self.run_export(self.build([typed], {"i-0123456789abcdef0": CLEAN_BOOT}))
        self.assertTrue(all("instance_type" not in event for event in self.events_read()))

    def test_an_instance_without_a_type_publishes_no_instance_type_key(self):
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        self.run_export(exporter)
        events = self.events_read()
        self.assertTrue(events)
        for event in events:
            self.assertNotIn("instance_type", event)
        record = json.loads(self.state_file.read_text())["instances"]["i-0123456789abcdef0"]
        self.assertIsNone(record["instance_type"])

    def test_a_malformed_instance_type_is_not_published(self):
        for value in ("SYNTHETIC-CONSOLE-SECRET-123", "m8g", "m8g.xlarge\n", "M8g.xlarge"):
            with self.subTest(value=value):
                bad = dataclasses.replace(instance("i-0123456789abcdef0"), instance_type=value)
                self.run_export(self.build([bad], {"i-0123456789abcdef0": CLEAN_BOOT}))
                for event in self.events_read():
                    self.assertNotIn("instance_type", event)
                self.assertNotIn("SYNTHETIC-CONSOLE-SECRET-123", self.events.read_text())
                self.events.unlink()
                self.state_file.unlink()

    def test_a_persisted_record_without_an_instance_type_loads_unchanged(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "console_reads": 1,
                    "totals": {"launches": 1, "registered": 1, "unregistered": 0},
                    "instances": {
                        "i-0123456789abcdef0": {
                            "first_seen": NOW,
                            "seen": NOW,
                            "state": "running",
                            "zone": None,
                            "operation": None,
                            "steps": ["register"],
                            "errors": [],
                            "exit_code": None,
                            "job_process": None,
                            "spot_interruption": None,
                            "registered": True,
                            "emitted": ["step:register"],
                            "counted_registered": True,
                            "counted_unregistered": False,
                        }
                    },
                }
            )
        )
        state, note = load_state(self.state_file)
        self.assertIsNone(note)
        self.assertIsNone(state["instances"]["i-0123456789abcdef0"]["instance_type"])

    def test_a_persisted_malformed_instance_type_is_dropped(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "console_reads": 0,
                    "totals": {"launches": 1, "registered": 0, "unregistered": 1},
                    "instances": {
                        "i-0123456789abcdef0": {
                            "seen": NOW,
                            "instance_type": "SYNTHETIC-CONSOLE-SECRET-123",
                            "emitted": [],
                        }
                    },
                }
            )
        )
        state, _ = load_state(self.state_file)
        self.assertIsNone(state["instances"]["i-0123456789abcdef0"]["instance_type"])
        self.assertNotIn("SYNTHETIC-CONSOLE-SECRET-123", json.dumps(state))

    def test_second_run_emits_nothing_new(self):
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        self.run_export(exporter)
        first = len(self.events_read())
        result = self.run_export(exporter)
        self.assertEqual(result["events_emitted"], 0)
        self.assertEqual(len(self.events_read()), first)

    def test_totals_distinguish_registered_from_unregistered(self):
        exporter = self.build(
            [instance("i-0123456789abcdef0"), instance("i-0123456789abcdef1", state="terminated")],
            {"i-0123456789abcdef0": CLEAN_BOOT, "i-0123456789abcdef1": FAILED_PING},
        )
        result = self.run_export(exporter)
        self.assertEqual(result["totals"], {"launches": 2, "registered": 1, "unregistered": 1})

    def test_a_later_empty_console_does_not_unlearn_registration(self):
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        self.run_export(exporter)
        ended = self.build([instance("i-0123456789abcdef0", state="terminated")], {"i-0123456789abcdef0": ""})
        result = self.run_export(ended)
        self.assertEqual(result["totals"]["registered"], 1)
        self.assertEqual(result["totals"]["unregistered"], 0)

    def test_counters_do_not_fall_when_records_are_pruned(self):
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        self.run_export(exporter)
        later = self.build([], {})
        result = self.run_export(later, now=NOW + 8 * 86400)
        self.assertEqual(result["totals"]["launches"], 1)
        self.assertEqual(result["totals"]["registered"], 1)
        self.assertIn("ci_burst_worker_registered_total", self.metrics.read_text())

    def test_metrics_textfile_names_the_deployment_and_is_complete(self):
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        self.run_export(exporter)
        text = self.metrics.read_text()
        self.assertIn("# TYPE ci_burst_worker_launches_total counter", text)
        self.assertIn("# TYPE ci_burst_worker_registered_total counter", text)
        self.assertIn('deployment="test-deployment"', text)
        self.assertIn("ci_burst_export_last_run_timestamp_seconds", text)
        self.assertFalse(list(self.metrics.parent.glob(".ci-burst-*")))

    def test_the_pause_series_follow_the_pause_state(self):
        path = self.root / "pause" / "pause.json"
        path.parent.mkdir()
        exporter = self.build([], {})
        now = int(NOW)
        state = {"version": 1, "since": now - 60, "until": now + 600, "reason": 'the "core" \\ router'}
        until = (
            'ci_burst_pause_until_timestamp_seconds{deployment="test-deployment",'
            f'reason="the \\"core\\" \\\\ router"}} {now + 600}'
        )
        cases = (
            ("none", None, 0, []),
            ("readable", json.dumps(state), 1, [until]),
            ("ended", json.dumps(state | {"until": now}), 0, []),
            ("unreadable", "{", 1, []),
        )
        for name, content, active, series in cases:
            with self.subTest(name), mock.patch.object(pause, "PAUSE_FILE", path):
                if content is not None:
                    path.write_text(content)
                self.run_export(exporter)
                lines = self.metrics.read_text().splitlines()
                self.assertIn(f'ci_burst_pause_active{{deployment="test-deployment"}} {active}', lines)
                self.assertEqual([line for line in lines if line.startswith("ci_burst_pause_until")], series)

    def test_ledger_series_appear_when_the_ledger_exists(self):
        from ci_burst.ledger import Ledger

        ledger = Ledger(self.root / "state" / "state.sqlite3", clock=lambda: NOW)
        ledger.connect()
        ledger.close()
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        self.assertEqual(result["spend_micros"], 0)
        self.assertEqual(result["committed_micros"], 0)
        self.assertIn("ci_burst_spend_micros", self.metrics.read_text())
        self.assertNotIn("ledger_omitted", result["notes"])

    def test_fleet_gauges_come_from_the_ledger_snapshot(self):
        from ci_burst.ledger import Ledger

        path = self.root / "state" / "state.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        ledger = Ledger(path, clock=lambda: NOW)
        ledger.connect()
        ledger.record_fleet_observation(
            observed_at=NOW,
            contract="forgejo-17.0.1-runners",
            running_attempts=2,
            active_registrations=3,
            offline_registrations=1,
        )
        ledger.close()
        exporter = self.build(
            [instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT}
        )
        result = self.run_export(exporter)
        self.assertEqual(result["fleet"]["active_registrations"], 3)
        self.assertEqual(result["fleet"]["running_attempts"], 2)
        self.assertNotIn("fleet_omitted", result["notes"])
        text = self.metrics.read_text()
        self.assertIn("ci_burst_fleet_observation_timestamp_seconds", text)
        self.assertIn('ci_burst_fleet_active_registrations{deployment="test-deployment"} 3', text)
        self.assertIn('ci_burst_fleet_running_attempts{deployment="test-deployment"} 2', text)
        self.assertIn('ci_burst_fleet_idle_registrations{deployment="test-deployment"} 1', text)

    def test_a_stale_fleet_snapshot_publishes_only_the_timestamp(self):
        from ci_burst.ledger import Ledger

        path = self.root / "state" / "state.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        ledger = Ledger(path, clock=lambda: NOW)
        ledger.connect()
        ledger.record_fleet_observation(
            observed_at=NOW - 901,
            contract="forgejo-17.0.1-runners",
            running_attempts=1,
            active_registrations=1,
            offline_registrations=0,
        )
        ledger.close()
        exporter = self.build(
            [instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT}
        )
        result = self.run_export(exporter)
        self.assertIn("fleet_stale", result["notes"])
        text = self.metrics.read_text()
        self.assertIn("ci_burst_fleet_observation_timestamp_seconds", text)
        self.assertNotIn("ci_burst_fleet_active_registrations", text)
        self.assertNotIn("ci_burst_fleet_running_attempts", text)
        self.assertNotIn("ci_burst_fleet_idle_registrations", text)

    def test_a_snapshot_exactly_fifteen_minutes_old_is_still_current(self):
        from ci_burst.ledger import Ledger

        path = self.root / "state" / "state.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        ledger = Ledger(path, clock=lambda: NOW)
        ledger.connect()
        ledger.record_fleet_observation(
            observed_at=NOW - 900,
            contract="forgejo-17.0.1-runners",
            running_attempts=0,
            active_registrations=1,
            offline_registrations=0,
        )
        ledger.close()
        exporter = self.build(
            [instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT}
        )
        result = self.run_export(exporter)
        self.assertNotIn("fleet_stale", result["notes"])
        self.assertIn("ci_burst_fleet_active_registrations", self.metrics.read_text())

    def test_an_unreadable_ledger_reports_both_omissions(self):
        path = self.root / "state" / "state.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"not a sqlite database")
        exporter = self.build(
            [instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT}
        )
        result = self.run_export(exporter)
        self.assertIn("ledger_omitted", result["notes"])
        self.assertIn("fleet_omitted", result["notes"])
        self.assertIn("ci_burst_worker_launches_total", self.metrics.read_text())

    def test_ledger_commitment_is_reported(self):
        from ci_burst.controller import _sha256
        from ci_burst.ledger import Ledger, current_window

        path = self.root / "state" / "state.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        ledger = Ledger(path, clock=lambda: NOW)
        ledger.acquire_writer()
        ledger.connect()
        with ledger.transaction():
            ledger.new_operation(
                operation_id="op-1",
                client_token="ci-burst-op-1",
                request={"seed": True},
                request_sha256=_sha256({"seed": True}),
                expires_at=NOW + 3600,
                reservation_micros=540_000,
                window_start=current_window(NOW, 86400),
                region="eu-central-1",
                account="111122223333",
                price_micros=20_000,
                admitted_lifetime_seconds=3600,
            )
        ledger.set_state("op-1", "running", instance_id="i-0123456789abcdef0")
        ledger.close()
        exporter = self.build(
            [instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT}
        )
        result = self.run_export(exporter, now=NOW + 600)
        # 600 seconds at the accepted 0.02 price; the commitment adds the
        # remaining life at the configured cap plus the buffer.
        self.assertEqual(result["spend_micros"], 3_334)
        self.assertGreater(result["committed_micros"], result["spend_micros"])
        self.assertEqual(result["allowance_micros"], 10_000_000)
        self.assertIn("ci_burst_committed_micros", self.metrics.read_text())

    def test_absent_ledger_is_reported_not_fatal(self):
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        self.assertIsNone(result["spend_micros"])
        self.assertIsNone(result["committed_micros"])
        self.assertIn("ledger_omitted", result["notes"])
        self.assertIn("fleet_omitted", result["notes"])
        text = self.metrics.read_text()
        self.assertNotIn("ci_burst_spend_micros", text)
        self.assertIn("ci_burst_worker_launches_total", text)

    def test_a_full_fleet_leaves_reads_for_ended_workers(self):
        live = [instance(f"i-0123456789abcdf{index:02x}") for index in range(16)]
        ended = [
            instance(f"i-0123456789abcde{index:02x}", state="terminated") for index in range(4)
        ]
        exporter = self.build(live + ended, {})
        self.run_export(exporter)
        read = self.console_read_calls(exporter)[0]
        self.assertLessEqual({worker.instance_id for worker in live + ended}, set(read))

    def test_turnover_beyond_the_read_budget_is_deferred_not_refused(self):
        owned = [
            instance(f"i-0123456789abcde{index:02x}", state="terminated")
            for index in range(MAX_CONSOLE_READS + 8)
        ]
        exporter = self.build(owned, {})
        result = self.run_export(exporter)
        self.assertEqual(result["decision"], "reported")
        self.assertIn("console_read_deferred", result["notes"])
        self.assertEqual(result["console_reads"], MAX_CONSOLE_READS)
        self.assertTrue(self.metrics.exists())
        self.assertEqual(len(self.console_read_calls(exporter)[0]), MAX_CONSOLE_READS)

    def test_a_deferred_record_is_read_on_the_next_run(self):
        owned = [
            instance(f"i-0123456789abcde{index:02x}", state="terminated")
            for index in range(MAX_CONSOLE_READS + 2)
        ]
        consoles = {item.instance_id: CLEAN_BOOT for item in owned}
        exporter = self.build(owned, consoles)
        self.assertEqual(self.run_export(exporter)["console_reads"], MAX_CONSOLE_READS)
        second = self.run_export(exporter)
        self.assertEqual(second["console_reads"], 2)
        self.assertNotIn("console_read_deferred", second["notes"])
        self.assertEqual(second["totals"]["launches"], MAX_CONSOLE_READS + 2)

    def test_a_record_that_left_the_live_states_is_not_read_again(self):
        exporter = self.build(
            [instance("i-0123456789abcdef0", state="terminated")],
            {"i-0123456789abcdef0": CLEAN_BOOT},
        )
        self.assertEqual(self.run_export(exporter)["console_reads"], 1)
        again = self.build(
            [instance("i-0123456789abcdef0", state="terminated")],
            {"i-0123456789abcdef0": CLEAN_BOOT},
        )
        result = self.run_export(again)
        self.assertEqual(result["console_reads"], 0)
        self.assertEqual(self.console_read_calls(again), [])
        self.assertEqual(result["events_emitted"], 0)

    def test_a_terminating_worker_is_read_until_a_final_state_is_observed(self):
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": NOISE})
        self.run_export(exporter)
        # Terminating is not finished: the console and the lifecycle carry on.
        for _ in range(2):
            ending = self.build(
                [instance("i-0123456789abcdef0", state="shutting-down")],
                {"i-0123456789abcdef0": CLEAN_BOOT},
            )
            self.assertEqual(self.run_export(ending)["console_reads"], 1)
        final = self.build(
            [instance("i-0123456789abcdef0", state="terminated")],
            {"i-0123456789abcdef0": CLEAN_BOOT},
        )
        result = self.run_export(final)
        self.assertEqual(result["console_reads"], 1)
        self.assertEqual(result["totals"]["registered"], 1)
        settled = self.build(
            [instance("i-0123456789abcdef0", state="terminated")],
            {"i-0123456789abcdef0": CLEAN_BOOT},
        )
        self.assertEqual(self.run_export(settled)["console_reads"], 0)

    def test_an_exit_marker_while_running_does_not_finish_the_record(self):
        running = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": FAILED_PING})
        self.assertEqual(self.run_export(running)["console_reads"], 1)
        still_running = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": FAILED_PING})
        self.assertEqual(self.run_export(still_running)["console_reads"], 1)
        final = self.build(
            [instance("i-0123456789abcdef0", state="terminated")],
            {"i-0123456789abcdef0": FAILED_PING},
        )
        self.assertEqual(self.run_export(final)["console_reads"], 1)

    def test_a_claim_timeout_marker_does_not_finish_the_record(self):
        running = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": IDLE_WORKER})
        self.assertEqual(self.run_export(running)["console_reads"], 1)
        # The marker is what the worker printed, not the end of the instance: the
        # provider still reports it live, so the record stays a candidate.
        still_running = self.build(
            [instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": IDLE_WORKER}
        )
        self.assertEqual(self.run_export(still_running)["console_reads"], 1)
        final = self.build(
            [instance("i-0123456789abcdef0", state="terminated")],
            {"i-0123456789abcdef0": IDLE_WORKER},
        )
        self.assertEqual(self.run_export(final)["console_reads"], 1)
        settled = self.build(
            [instance("i-0123456789abcdef0", state="terminated")],
            {"i-0123456789abcdef0": IDLE_WORKER},
        )
        self.assertEqual(self.run_export(settled)["console_reads"], 0)

    def test_a_claim_timeout_is_one_step_event_with_no_console_text(self):
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": IDLE_WORKER})
        self.run_export(exporter)
        events = self.events_read()
        timeouts = [event for event in events if event.get("step") == "claim-timeout"]
        self.assertEqual(len(timeouts), 1)
        self.assertEqual(timeouts[0]["id"], "i-0123456789abcdef0:step:claim-timeout")
        self.assertEqual(timeouts[0]["event"], "step")
        self.assertEqual(
            set(timeouts[0]),
            {"id", "ts", "deployment", "instance", "zone", "operation", "event", "step"},
        )
        # The worker exited with status 0, and nothing in the stream reads as a
        # failure or as a job result.
        self.assertEqual([event["rc"] for event in events if event["event"] == "exit"], [0])
        self.assertEqual([event for event in events if event["event"] in ("error", "job-process")], [])
        for text in ("no task received", "declared successfully", "burst-ip"):
            self.assertNotIn(text, self.events.read_text())
        self.assertEqual(self.run_export(exporter)["events_emitted"], 0)

    def test_a_worker_that_registered_and_timed_out_is_registered_once(self):
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": IDLE_WORKER})
        expected = {"launches": 1, "registered": 1, "unregistered": 0}
        self.assertEqual(self.run_export(exporter)["totals"], expected)
        self.assertEqual(self.run_export(exporter)["totals"], expected)
        ended = self.build(
            [instance("i-0123456789abcdef0", state="terminated")],
            {"i-0123456789abcdef0": IDLE_WORKER},
        )
        self.assertEqual(self.run_export(ended)["totals"], expected)

    def test_a_persisted_record_holding_claim_timeout_survives_sanitising(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "console_reads": 1,
                    "totals": {"launches": 1, "registered": 1, "unregistered": 0},
                    "instances": {
                        "i-0123456789abcdef0": {
                            "first_seen": NOW,
                            "seen": NOW,
                            "state": "running",
                            "zone": None,
                            "operation": None,
                            "steps": ["register", "claim-timeout"],
                            "errors": [],
                            "exit_code": 0,
                            "job_process": None,
                            "spot_interruption": None,
                            "registered": True,
                            "emitted": ["step:register", "step:claim-timeout", "exit:0"],
                            "counted_registered": True,
                            "counted_unregistered": False,
                        }
                    },
                }
            )
        )
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": NOISE})
        result = self.run_export(exporter)
        self.assertNotIn("state_rebuilt", result["notes"])
        record = json.loads(self.state_file.read_text())["instances"]["i-0123456789abcdef0"]
        self.assertEqual(record["steps"], ["register", "claim-timeout"])
        self.assertIn("step:claim-timeout", record["emitted"])
        # The marker was already published, so nothing is published twice.
        self.assertEqual(result["events_emitted"], 0)

    def test_a_persisted_lookalike_of_claim_timeout_is_dropped(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "console_reads": 1,
                    "totals": {"launches": 1, "registered": 1, "unregistered": 0},
                    "instances": {
                        "i-0123456789abcdef0": {
                            "seen": NOW,
                            "steps": ["register", "claim-timeouts"],
                            "errors": [],
                            "exit_code": None,
                            "registered": True,
                            "emitted": ["step:register", "step:claim-timeouts"],
                        }
                    },
                }
            )
        )
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": NOISE})
        result = self.run_export(exporter)
        self.assertIn("state_rebuilt", result["notes"])
        self.assertNotIn("claim-timeouts", self.state_file.read_text())
        if self.events.exists():
            self.assertNotIn("claim-timeouts", self.events.read_text())

    def test_a_shutting_down_worker_counts_toward_the_configured_limit(self):
        owned = [
            instance("i-0123456789abcdef0"),
            instance("i-0123456789abcdef1", state="shutting-down"),
        ]
        exporter = self.build(owned, {}, max_instances=1)
        result = self.run_export(exporter)
        self.assertEqual(result["decision"], "reported")
        self.assertIn("above_configured_limit", result["notes"])
        self.assertEqual(result["console_reads"], 2)

    def test_a_mixed_inventory_reads_every_live_worker_before_history(self):
        live = [instance(f"i-0123456789abc0{index:02x}") for index in range(12)]
        history = [instance(f"i-0123456789abc1{index:02x}", state="terminated") for index in range(16)]
        exporter = self.build(live + history, {}, max_instances=12)
        result = self.run_export(exporter)
        self.assertEqual(result["console_reads"], MAX_CONSOLE_READS)
        read = set(self.console_read_calls(exporter)[0])
        self.assertEqual(read & {item.instance_id for item in live}, {item.instance_id for item in live})
        self.assertIn("console_read_deferred", result["notes"])

    def test_structurally_corrupt_records_are_rebuilt_and_reported(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "console_reads": 3,
                    "totals": {"launches": 1, "registered": 0, "unregistered": 0},
                    "instances": {"i-0123456789abcdef0": {"emitted": None, "steps": None, "seen": NOW}},
                }
            )
        )
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        self.assertIn("state_rebuilt", result["notes"])
        self.assertTrue(self.events.exists())
        # Three steps and one exit, re-emitted because the record was repaired.
        self.assertEqual(result["events_emitted"], 4)

    def test_undecodable_state_file_is_rebuilt(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_bytes(b"\xff\xfe\x00broken")
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        self.assertIn("state_rebuilt", result["notes"])

    def test_earlier_event_lines_are_carried_forward_byte_for_byte(self):
        # The file is this command's own output, replaced whole, so no line of it is checked again.
        self.events.parent.mkdir(parents=True, exist_ok=True)
        earlier = b'{"event": "step", "key-of-a-later-release": 1}\n'
        self.events.write_bytes(earlier)
        result = self.run_export(
            self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": "STEP register\n"})
        )
        self.assertTrue(self.events.read_bytes().startswith(earlier))
        self.assertEqual(len(self.events.read_bytes().splitlines()), 2)
        self.assertNotIn("events_pruned", result["notes"])

    def test_a_run_with_no_new_events_leaves_the_event_file_untouched(self):
        # The collector reads the file by path. A run with nothing to add must not
        # replace it, or the collector reads the whole bounded history again.
        owned = [instance("i-0123456789abcdef0")]
        consoles = {"i-0123456789abcdef0": CLEAN_BOOT}
        self.run_export(self.build(owned, consoles))
        status = os.stat(self.events)
        before = (self.events.read_bytes(), status.st_mtime_ns, status.st_ino)
        result = self.run_export(self.build(owned, consoles), now=NOW + 60)
        self.assertEqual(result["events_emitted"], 0)
        status = os.stat(self.events)
        self.assertEqual((self.events.read_bytes(), status.st_mtime_ns, status.st_ino), before)

    def test_a_run_with_new_events_appends_to_the_same_file(self):
        # New lines are added to the same file, after the earlier bytes, so the
        # collector sees one growing file and not a new inode.
        self.run_export(self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT}))
        earlier = self.events.read_bytes()
        inode = os.stat(self.events).st_ino
        owned = [
            instance("i-0123456789abcdef0"),
            instance("i-0123456789abcdef1", state="terminated", operation=operation_hex(2)),
        ]
        consoles = {"i-0123456789abcdef0": CLEAN_BOOT, "i-0123456789abcdef1": CLEAN_BOOT}
        result = self.run_export(self.build(owned, consoles), now=NOW + 60)
        self.assertGreater(result["events_emitted"], 0)
        self.assertEqual(os.stat(self.events).st_ino, inode)
        body = self.events.read_bytes()
        self.assertTrue(body.startswith(earlier))
        self.assertTrue(body.endswith(b"\n"))
        self.assertEqual(len(body.splitlines()), len(earlier.splitlines()) + result["events_emitted"])

    def test_an_incomplete_last_line_is_dropped_before_the_next_append(self):
        # An interrupted append can leave a partial last line. A run with no new
        # event leaves the file alone; the next run that appends drops the tail
        # first, so the file holds whole lines only, and notes the repair.
        owned = [instance("i-0123456789abcdef0")]
        consoles = {"i-0123456789abcdef0": CLEAN_BOOT}
        self.run_export(self.build(owned, consoles))
        earlier = self.events.read_bytes()
        torn = earlier + b'{"event": "step", "id": "i-0123'
        self.events.write_bytes(torn)
        untouched = self.run_export(self.build(owned, consoles), now=NOW + 60)
        self.assertEqual(untouched["events_emitted"], 0)
        self.assertEqual(self.events.read_bytes(), torn)
        later = owned + [instance("i-0123456789abcdef1", state="terminated", operation=operation_hex(2))]
        consoles["i-0123456789abcdef1"] = CLEAN_BOOT
        result = self.run_export(self.build(later, consoles), now=NOW + 120)
        self.assertIn("event_tail_dropped", result["notes"])
        self.assertTrue(self.events.read_bytes().startswith(earlier))
        self.assertEqual(
            len(self.events.read_bytes().splitlines()),
            len(earlier.splitlines()) + result["events_emitted"],
        )
        for line in self.events.read_bytes().splitlines():
            json.loads(line)

    def test_events_file_is_rotated_at_its_bound(self):
        self.events.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(
            {
                "id": "i-0123456789abcdef1:step:register",
                "ts": "2026-11-11T00:00:00Z",
                "deployment": "test-deployment",
                "instance": "i-0123456789abcdef1",
                "zone": "eu-central-1a",
                "operation": None,
                "event": "step",
                "step": "register",
            },
            sort_keys=True,
        )
        count = MAX_EVENTS_BYTES // len(line) + 200
        self.events.write_text((line + "\n") * count)
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        self.run_export(exporter)
        self.assertLessEqual(self.events.stat().st_size, MAX_EVENTS_BYTES)
        self.assertLessEqual(self.events.stat().st_size, EVENT_TRIM_BYTES)
        body = self.events.read_text()
        self.assertIn('"instance": "i-0123456789abcdef0"', body)
        self.assertLess(body.count(line), count)
        # The cut falls between lines, so a collector never reads part of one.
        self.assertTrue(body.startswith("{"))
        self.assertTrue(body.endswith("\n"))

    def test_a_lost_record_repeats_events_with_the_same_identity(self):
        # At-least-once: a crash between publishing an event and persisting the
        # record repeats the event, and its identity is what lets a consumer
        # drop the repeat.
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        self.run_export(exporter)
        first = {event["id"] for event in self.events_read()}
        self.state_file.unlink()
        self.run_export(exporter)
        events = self.events_read()
        self.assertGreater(len(events), len(first))
        self.assertEqual({event["id"] for event in events}, first)

    def test_prune_drops_records_past_retention_and_keeps_totals(self):
        state = {
            "version": 2,
            "console_reads": 0,
            "totals": {"launches": 2, "registered": 1, "unregistered": 0},
            "instances": {
                "i-0123456789abcdefa": {"seen": NOW - 8 * 86400, "emitted": []},
                "i-0123456789abcdefb": {"seen": NOW - 60, "emitted": []},
            },
        }
        pruned = prune_state(state, NOW)
        self.assertNotIn("i-0123456789abcdefa", pruned["instances"])
        self.assertIn("i-0123456789abcdefb", pruned["instances"])
        self.assertEqual(pruned["totals"]["launches"], 2)


    def test_persisted_state_is_validated_against_the_closed_vocabulary(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "console_reads": 1,
                    "totals": {"launches": True, "registered": 0, "unregistered": 0},
                    "instances": {
                        "i-0123456789abcdef0": {
                            "seen": NOW,
                            "emitted": ["step:secret-step", "error:arbitrary"],
                            "steps": ["secret-step"],
                            "errors": ["arbitrary"],
                            "exit_code": "boom",
                            "registered": False,
                        }
                    },
                }
            )
        )
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        self.assertIn("state_rebuilt", result["notes"])
        published = self.events.read_text()
        self.assertNotIn("secret-step", published)
        self.assertNotIn("arbitrary", published)
        metrics = self.metrics.read_text()
        self.assertIn('ci_burst_worker_launches_total{deployment="test-deployment"}', metrics)
        self.assertNotIn("True", metrics)

    def test_error_kind_limit_holds_across_runs(self):
        first = "\n".join(
            [
                "level=error msg=\"Cannot ping the Forgejo instance server\"",
                "level=error msg=\"Connect timeout on endpoint URL\"",
                "level=error msg=\"Unable to locate package wireguard-tools\"",
            ]
        )
        second = "\n".join(
            ["level=error msg=\"Failed to register runner\"", "level=error msg=\"something else\""]
        )
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": first})
        self.run_export(exporter)
        later = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": second})
        self.run_export(later)
        error_events = [event for event in self.events_read() if event["event"] == "error"]
        self.assertEqual(len(error_events), 3)

    def test_a_poisoned_record_reaches_no_output(self):
        secret = "SYNTHETIC-CONSOLE-SECRET-123"
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "console_reads": True,
                    "totals": {
                        "launches": 0,
                        "registered": 0,
                        "unregistered": 0,
                        "detail": secret,
                    },
                    "instances": {
                        "i-0123456789abcdef0": {
                            "seen": NOW,
                            "emitted": ["step:register", "step:secret-step", f"error:{secret}"],
                            "steps": ["register", "secret-step"],
                            "errors": ["arbitrary"],
                            "exit_code": "boom",
                            "registered": True,
                            "detail": secret,
                        }
                    },
                }
            )
        )
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        self.assertEqual(set(result["totals"]), {"launches", "registered", "unregistered"})
        for surface, text in (
            ("events", self.events.read_text()),
            ("metrics", self.metrics.read_text()),
            ("result", json.dumps(result)),
            ("state", self.state_file.read_text()),
        ):
            with self.subTest(surface=surface):
                self.assertNotIn(secret, text)
                self.assertNotIn("secret-step", text)
                self.assertNotIn("arbitrary", text)

    def test_no_console_text_reaches_any_output(self):
        secret = "SYNTHETIC-CONSOLE-SECRET-123"
        console = f"level=error token={secret} msg=\"Cannot ping the Forgejo instance server\"\nSTEP {secret}\n"
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": console})
        result = self.run_export(exporter)
        for surface, text in (
            ("events", self.events.read_text()),
            ("metrics", self.metrics.read_text()),
            ("result", json.dumps(result)),
            ("state", self.state_file.read_text()),
        ):
            with self.subTest(surface=surface):
                self.assertNotIn(secret, text)

    def test_persisted_metadata_and_foreign_keys_reach_no_output(self):
        secret = "SYNTHETIC-CONSOLE-SECRET-123"
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "console_reads": 0,
                    "totals": {"launches": 1, "registered": 0, "unregistered": 0},
                    "instances": {
                        secret: {"seen": NOW, "state": secret, "zone": secret, "operation": secret},
                        "i-0123456789abcdef0": {
                            "seen": NOW,
                            "state": secret,
                            "zone": secret,
                            "operation": secret,
                            "emitted": [],
                        },
                    },
                }
            )
        )
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        self.assertIn("state_rebuilt", result["notes"])
        for surface, body in (
            ("events", self.events.read_text()),
            ("metrics", self.metrics.read_text()),
            ("result", json.dumps(result)),
            ("state", self.state_file.read_text()),
        ):
            with self.subTest(surface=surface):
                self.assertNotIn(secret, body)

    def test_malformed_exit_identities_are_dropped_not_fatal(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "console_reads": 0,
                    "totals": {"launches": 1, "registered": 0, "unregistered": 0},
                    "instances": {
                        "i-0123456789abcdef0": {
                            "seen": NOW,
                            "emitted": ["exit:\u00b2", "exit:9999", "exit:000", "exit:0"],
                            "steps": [],
                            "errors": [],
                            "state": "running",
                            "exit_code": None,
                            "registered": False,
                        }
                    },
                }
            )
        )
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        self.assertIn("state_rebuilt", result["notes"])
        persisted = json.loads(self.state_file.read_text())["instances"]["i-0123456789abcdef0"]
        # Only the canonical identity the parser would generate survives.
        self.assertIn("exit:0", persisted["emitted"])
        self.assertNotIn("exit:000", persisted["emitted"])
        for event in self.events_read():
            self.assertNotIn(":exit:000", event["id"])

    def test_a_one_job_process_status_is_published_without_a_job_verdict(self):
        console = "STEP job\nbootstrap one-job failed rc=42\nbootstrap exiting rc=42\n"
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": console})
        result = self.run_export(exporter)
        process = [event for event in self.events_read() if event["event"] == "job-process"]
        self.assertEqual(len(process), 1)
        event = process[0]
        self.assertEqual(event["id"], "i-0123456789abcdef0:job-process:failed:42")
        # The shape is exact: the marker names the worker process outcome and
        # its status, and carries no console text, job verdict or success field.
        self.assertEqual(
            set(event),
            {"id", "ts", "deployment", "instance", "zone", "operation", "event", "outcome", "rc"},
        )
        self.assertEqual(event["outcome"], "failed")
        self.assertEqual(event["rc"], 42)
        for forbidden in ("success", "verdict", "job_result", "conclusion"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, json.dumps(event))
                self.assertNotIn(forbidden, self.metrics.read_text())
                self.assertNotIn(forbidden, json.dumps(result))
        self.assertNotIn("job_process", self.metrics.read_text())
        # The marker is deduplicated by its stable identity like any other.
        self.assertEqual(self.run_export(exporter)["events_emitted"], 0)

    def test_a_spot_interruption_publishes_the_worker_identity_and_no_job_verdict(self):
        exporter = self.build(
            [instance("i-0123456789abcdef0", state="terminated")],
            {"i-0123456789abcdef0": SPOT_NOTICE},
        )
        result = self.run_export(exporter)
        notices = [event for event in self.events_read() if event["event"] == "spot-interruption"]
        self.assertEqual(len(notices), 1)
        event = notices[0]
        self.assertEqual(
            event["id"],
            "i-0123456789abcdef0:spot-interruption:terminate:ip-10-0-0-1:0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b",
        )
        self.assertEqual(
            set(event),
            {
                "id",
                "ts",
                "deployment",
                "instance",
                "zone",
                "operation",
                "event",
                "reason",
                "action",
                "host",
                "runner",
            },
        )
        # reason is the stable value a consumer filters on; event names the
        # stream kind, and the notice's own action stays separate.
        self.assertEqual(event["reason"], "spot_interruption")
        self.assertEqual(event["action"], "terminate")
        self.assertEqual(event["host"], "ip-10-0-0-1")
        self.assertEqual(event["runner"], "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b")
        self.assertEqual(event["instance"], "i-0123456789abcdef0")
        # The marker records the observed notice and the signal attempt; it is
        # never a job verdict or proof that the job ended.
        for forbidden in ("success", "verdict", "job_result", "conclusion"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, json.dumps(event))
                self.assertNotIn(forbidden, self.metrics.read_text())
                self.assertNotIn(forbidden, json.dumps(result))
        self.assertEqual(self.run_export(exporter)["events_emitted"], 0)

    def test_a_persisted_runner_value_is_normalised_to_the_published_schema(self):
        # "" and the console spelling "unknown" are not registration ids this
        # command publishes; a rewrite drops them rather than carrying them on.
        for stored in ("", "unknown"):
            with self.subTest(stored=stored):
                self.state_file.parent.mkdir(parents=True, exist_ok=True)
                self.state_file.write_text(
                    json.dumps(
                        {
                            "version": 2,
                            "console_reads": 1,
                            "totals": {"launches": 1, "registered": 1, "unregistered": 0},
                            "instances": {
                                "i-0123456789abcdef0": {
                                    "seen": NOW,
                                    "emitted": [
                                        "spot-interruption:terminate:ip-10-0-0-1:unknown"
                                    ],
                                    "steps": [],
                                    "errors": [],
                                    "exit_code": None,
                                    "job_process": None,
                                    "spot_interruption": ["terminate", "ip-10-0-0-1", stored],
                                    "registered": True,
                                }
                            },
                        }
                    )
                )
                exporter = self.build(
                    [instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": NOISE}
                )
                result = self.run_export(exporter)
                self.assertIn("state_rebuilt", result["notes"])
                record = json.loads(self.state_file.read_text())["instances"][
                    "i-0123456789abcdef0"
                ]
                self.assertEqual(
                    record["spot_interruption"], ["terminate", "ip-10-0-0-1", None]
                )

    def test_a_persisted_spot_record_is_validated_against_the_closed_vocabulary(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "console_reads": 1,
                    "totals": {"launches": 1, "registered": 1, "unregistered": 0},
                    "instances": {
                        "i-0123456789abcdef0": {
                            "seen": NOW,
                            "emitted": ["spot-interruption:evacuate:ip-10-0-0-1"],
                            "steps": [],
                            "errors": [],
                            "exit_code": None,
                            "job_process": None,
                            "spot_interruption": ["evacuate", "../../etc/passwd", "not-a-uuid"],
                            "registered": True,
                        }
                    },
                }
            )
        )
        exporter = self.build(
            [instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": NOISE}
        )
        result = self.run_export(exporter)
        self.assertIn("state_rebuilt", result["notes"])
        self.assertNotIn("passwd", self.state_file.read_text())
        self.assertNotIn("evacuate", self.state_file.read_text())
        if self.events.exists():
            self.assertNotIn("evacuate", self.events.read_text())

    def test_a_foreign_operation_tag_is_not_published(self):
        secret = "SYNTHETIC-CONSOLE-SECRET-123"
        poisoned = instance("i-0123456789abcdef0", **{"ci-burst:operation": secret})
        exporter = self.build([poisoned], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        for surface, body in (
            ("events", self.events.read_text()),
            ("result", json.dumps(result)),
            ("state", self.state_file.read_text()),
        ):
            with self.subTest(surface=surface):
                self.assertNotIn(secret, body)

    def test_a_foreign_ledger_state_is_bucketed_not_published(self):
        import sqlite3

        from ci_burst.ledger import Ledger

        secret = "SYNTHETIC-CONSOLE-SECRET-123"
        database = self.root / "state" / "state.sqlite3"
        ledger = Ledger(database, clock=lambda: NOW)
        ledger.connect()
        ledger.new_operation(
            operation_id="a" * 32,
            client_token="token-1",
            request={"MinCount": 1},
            request_sha256="0" * 64,
            expires_at=NOW + 3600,
            reservation_micros=1000,
            window_start=0.0,
            region="eu-central-1",
            account="111122223333",
            admitted_lifetime_seconds=3600,
        )
        ledger.close()
        connection = sqlite3.connect(database)
        connection.execute("UPDATE operations SET state = ?", (secret,))
        connection.commit()
        connection.close()
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        self.assertIn("ledger_state_unknown", result["notes"])
        self.assertEqual(result["ledger_operations"], {"invalid": 1})
        self.assertNotIn(secret, json.dumps(result))
        self.assertNotIn(secret, self.metrics.read_text())

    def test_malformed_nested_values_degrade_instead_of_failing(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "console_reads": 0,
                    "totals": {"launches": 1, "registered": 0, "unregistered": 0},
                    "instances": {
                        "i-0123456789abcdef0": {"seen": NOW, "state": [], "zone": [], "operation": [], "emitted": []}
                    },
                }
            )
        )
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        self.assertIn("state_rebuilt", result["notes"])

    def test_a_non_finite_timestamp_is_dropped_for_an_absent_instance(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            '{"version": 2, "console_reads": 0, "totals": {"launches": 1, "registered": 0, "unregistered": 0},'
            ' "instances": {"i-0123456789abcdef9": {"seen": 1e309, "emitted": []}}}'
        )
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        self.assertIn("state_rebuilt", result["notes"])
        state = json.loads(self.state_file.read_text())
        self.assertNotIn("i-0123456789abcdef9", state["instances"])
        self.assertNotIn("Infinity", self.state_file.read_text())

    def test_an_unknown_provider_state_is_normalized(self):
        exporter = self.build([instance("i-0123456789abcdef0", state="synthetic-state")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        self.assertEqual(result["worker_states"], {"unknown": 1})
        self.assertIn('state="unknown"', self.metrics.read_text())


    def test_an_oversized_persisted_counter_is_reset(self):
        huge = "9" * 4300
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            '{"version": 2, "console_reads": ' + huge + ","
            ' "totals": {"launches": ' + huge + ', "registered": 0, "unregistered": 0},'
            ' "instances": {}}'
        )
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        self.assertIn("state_rebuilt", result["notes"])
        self.assertEqual(result["totals"]["launches"], 1)
        self.assertTrue(self.metrics.exists())
        self.assertLess(len(self.state_file.read_text()), 4096)

    def test_an_oversized_integer_timestamp_is_dropped(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            '{"version": 2, "console_reads": 0, "totals": {"launches": 1, "registered": 0, "unregistered": 0},'
            ' "instances": {"i-0123456789abcdef9": {"seen": ' + str(10**400) + ', "emitted": []}}}'
        )
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        self.assertIn("state_rebuilt", result["notes"])
        self.assertNotIn("i-0123456789abcdef9", json.loads(self.state_file.read_text())["instances"])

    def test_deeply_nested_json_degrades_instead_of_raising(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text("[" * 2000 + "0" + "]" * 2000)
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        self.assertIn("state_rebuilt", result["notes"])


    def test_a_trailing_newline_in_a_persisted_key_is_rejected(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "console_reads": 0,
                    "totals": {"launches": 1, "registered": 0, "unregistered": 0},
                    "instances": {
                        "i-0123456789abcdef0\n": {"seen": NOW, "state": "running", "emitted": []},
                    },
                }
            )
        )
        exporter = self.build([], {})
        result = self.run_export(exporter)
        self.assertIn("state_rebuilt", result["notes"])
        # Compare against the parsed state: JSON would escape a newline even if
        # the key survived, so a substring check on the file proves nothing.
        self.assertEqual(json.loads(self.state_file.read_text())["instances"], {})

    def test_one_unusable_counter_keeps_the_other_two(self):
        huge = "9" * 4300
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            '{"version": 2, "console_reads": 0, "totals": {"launches": 7, "registered": 5, "unregistered": ' + huge + '},'
            ' "instances": {}}'
        )
        exporter = self.build([], {})
        result = self.run_export(exporter)
        self.assertIn("state_rebuilt", result["notes"])
        self.assertEqual(result["totals"], {"launches": 7, "registered": 5, "unregistered": 0})

    def test_counters_saturate_at_their_bound(self):
        from ci_burst.export import MAX_COUNTER

        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "console_reads": MAX_COUNTER,
                    "totals": {"launches": MAX_COUNTER, "registered": MAX_COUNTER, "unregistered": MAX_COUNTER},
                    "instances": {},
                }
            )
        )
        exporter = self.build(
            [instance("i-0123456789abcdef0"), instance("i-0123456789abcdef1", state="terminated")],
            {"i-0123456789abcdef0": CLEAN_BOOT, "i-0123456789abcdef1": FAILED_PING},
        )
        result = self.run_export(exporter)
        # Every increment path is exercised: launch, registration and the
        # ended-unregistered counter.
        self.assertEqual(
            result["totals"],
            {"launches": MAX_COUNTER, "registered": MAX_COUNTER, "unregistered": MAX_COUNTER},
        )
        state = json.loads(self.state_file.read_text())
        self.assertEqual(state["console_reads"], MAX_COUNTER)

    def test_missing_state_starts_empty_without_a_note(self):
        state, note = load_state(self.state_file)
        self.assertIsNone(note)
        self.assertEqual(state["instances"], {})
        self.assertEqual(state["totals"], {"launches": 0, "registered": 0, "unregistered": 0})


class ObservationRefusesOnlyWhenOwnedInstancesExceedTheLimitTests(ExportCase):
    def test_two_live_workers_above_a_lowered_limit_are_reported_with_evidence(self):
        owned = [instance("i-0123456789abcdef0"), instance("i-0123456789abcdef1")]
        exporter = self.build(
            owned, {item.instance_id: CLEAN_BOOT for item in owned}, max_instances=1
        )
        result = self.run_export(exporter)
        self.assertEqual(result["decision"], "reported")
        self.assertEqual(result["console_reads"], 2)
        self.assertIn("above_configured_limit", result["notes"])
        self.assertNotIn("console_read_deferred", result["notes"])
        self.assertEqual(len(self.console_read_calls(exporter)[0]), 2)
        self.assertEqual(result["totals"]["registered"], 2)
        self.assertTrue(self.events.exists())
        self.assertTrue(self.metrics.exists())
        self.assertIn("ci_burst_export_last_run_timestamp_seconds", self.metrics.read_text())

    def test_every_live_worker_of_a_large_fleet_is_read(self):
        live = [instance(f"i-0123456789abcde{index:02x}") for index in range(40)]
        ended = [instance(f"i-0123456789abcdf{index:02x}", state="terminated") for index in range(12)]
        exporter = self.build(live + ended, {}, max_instances=1)
        result = self.run_export(exporter)
        self.assertEqual(result["decision"], "reported")
        self.assertEqual(set(self.console_read_calls(exporter)[0]), {item.instance_id for item in live + ended[:10]})
        self.assertIn("above_configured_limit", result["notes"])
        self.assertIn("console_read_deferred", result["notes"])

    def test_twelve_live_workers_at_their_limit_are_unchanged(self):
        owned = [instance(f"i-0123456789abc0{index:02x}") for index in range(12)]
        exporter = self.build(owned, {}, max_instances=12)
        result = self.run_export(exporter)
        self.assertEqual(result["decision"], "reported")
        self.assertEqual(result["console_reads"], 12)
        self.assertNotIn("above_configured_limit", result["notes"])
        self.assertNotIn("console_read_deferred", result["notes"])

    def test_deferred_terminal_history_still_reports_the_deferral(self):
        live = [instance(f"i-0123456789abc0{index:02x}") for index in range(2)]
        history = [
            instance(f"i-0123456789abc1{index:02x}", state="terminated")
            for index in range(MAX_CONSOLE_READS + 4)
        ]
        exporter = self.build(live + history, {}, max_instances=2)
        result = self.run_export(exporter)
        self.assertEqual(result["decision"], "reported")
        self.assertEqual(result["console_reads"], MAX_CONSOLE_READS)
        self.assertIn("console_read_deferred", result["notes"])
        self.assertNotIn("above_configured_limit", result["notes"])
        read = set(self.console_read_calls(exporter)[0])
        self.assertEqual(read & {item.instance_id for item in live}, {item.instance_id for item in live})


class EndedWorkerConsoleTests(ExportCase):
    """The provider publishes the console of a short worker minutes after its end."""

    WORKER = "i-0123456789abcdef0"
    MINUTE = 60.0

    def run_worker(self, state, console="", minute=0):
        """One run that lists the worker in `state`, or lists nothing for None."""
        owned = [] if state is None else [instance(self.WORKER, state=state)]
        return self.run_export(self.build(owned, {self.WORKER: console}), now=NOW + minute * self.MINUTE)

    def record(self):
        return json.loads(self.state_file.read_text())["instances"][self.WORKER]

    def run_many(self, owned, consoles, minute):
        exporter = self.build(owned, consoles, max_instances=12)
        result = self.run_export(exporter, now=NOW + minute * self.MINUTE)
        calls = self.console_read_calls(exporter)
        return result, (calls[0] if calls else [])

    def test_a_console_published_after_the_end_is_read_and_counted_registered(self):
        for minute in range(7):
            result = self.run_worker("terminated", minute=minute)
            self.assertEqual(result["console_reads"], 1)
            self.assertEqual(result["events_emitted"], 0)
            self.assertEqual(result["totals"], {"launches": 1, "registered": 0, "unregistered": 0})
        late = CLEAN_BOOT + ONE_JOB_COMPLETED
        result = self.run_worker("terminated", late, minute=7)
        self.assertEqual(result["totals"], {"launches": 1, "registered": 1, "unregistered": 0})
        self.assertEqual(
            sorted(event["id"].partition(":")[2] for event in self.events_read()),
            ["exit:0", "job-process:completed:0", "step:job", "step:mount-options", "step:register"],
        )
        # The exit marker finishes the record: no further read, event or count,
        # also after the provider stops listing the worker.
        for minute, state in ((8, "terminated"), (9, "terminated"), (70, None), (71, None)):
            result = self.run_worker(state, late, minute=minute)
            self.assertEqual(result["console_reads"], 0)
            self.assertEqual(result["events_emitted"], 0)
            self.assertEqual(result["totals"], {"launches": 1, "registered": 1, "unregistered": 0})
        self.assertEqual(len(self.events_read()), 5)

    def test_an_empty_reread_changes_only_the_read_time(self):
        self.run_worker("running", "STEP mount-options\n")
        self.run_worker("terminated", minute=1)
        before = self.record()
        events = self.events.read_text()
        self.run_worker("terminated", minute=2)
        result = self.run_worker("terminated", minute=3)
        self.assertEqual(result["console_reads"], 1)
        self.assertNotIn("state_rebuilt", result["notes"])
        self.assertEqual(result["events_emitted"], 0)
        self.assertEqual(self.events.read_text(), events)
        self.assertEqual(self.record(), dict(before, seen=NOW + 3 * self.MINUTE))
        self.assertEqual(result["totals"], {"launches": 1, "registered": 0, "unregistered": 0})

    def test_a_repeated_read_never_rewrites_the_worker_description(self):
        first = instance(self.WORKER, state="terminated", operation="a" * 32, zone="eu-west-1a")
        self.run_export(self.build([first], {self.WORKER: ""}), now=NOW)
        self.run_export(self.build([first], {self.WORKER: ""}), now=NOW + 1)
        before = self.record()
        self.assertEqual((before["operation"], before["zone"]), ("a" * 32, "eu-west-1a"))
        relisted = instance(self.WORKER, state="terminated", operation=None, zone="eu-west-1b")
        self.run_export(self.build([relisted], {self.WORKER: ""}), now=NOW + self.MINUTE)
        self.assertEqual(self.record(), dict(before, seen=NOW + self.MINUTE))
        # A late console's events carry the description of the record too.
        self.run_export(self.build([relisted], {self.WORKER: "STEP mount-options\n"}), now=NOW + 2 * self.MINUTE)
        (event,) = self.events_read()
        self.assertEqual((event["operation"], event["zone"]), ("a" * 32, "eu-west-1a"))

    def test_the_end_is_set_once_and_the_record_stays_ended(self):
        # The invariant that keeps the brake's ranking and classification equal to
        # the earlier release, where ``seen`` froze at the first final read: only that
        # read writes ``ended``, and a record with ``ended`` keeps a final state.
        # Re-reads, a backward and a forward clock step, an inventory gap and the
        # stopped, shutting-down, terminated sequence must not change either.
        self.run_worker("running", "STEP mount-options\n", minute=0)
        self.assertIsNone(self.record()["ended"])
        first_end = NOW + 2 * self.MINUTE
        steps = (
            (2, "stopped", ""),
            (3, "stopped", ""),
            (4, "shutting-down", ""),
            (1, "terminated", ""),
            (5, None, ""),
            (90, "terminated", ""),
            (91, "terminated", FAILED_PING),
        )
        for minute, state, console in steps:
            with self.subTest(minute=minute, state=state):
                self.run_worker(state, console, minute=minute)
                record = self.record()
                self.assertEqual(record["ended"], first_end)
                self.assertIn(record["state"], CONSOLE_FINAL_STATES)
        self.assertEqual(self.record()["exit_code"], 1)

    def test_a_clock_step_back_keeps_the_end_and_opens_the_hold_until_the_clock_passes_it(self):
        self.run_worker("terminated", minute=60)
        self.run_worker("terminated", minute=0)
        record = self.record()
        self.assertEqual((record["ended"], record["seen"]), (NOW + 3600, NOW))
        # The worker is gone, so no later read moves ``seen``: the clock alone ends it.
        self.run_worker(None, minute=1)
        for now, state in ((NOW + 3599, "malformed"), (NOW + 3600, "fresh")):
            os.utime(self.state_file, (now, now))
            self.assertEqual(read_launch_evidence(self.state_file, now, {}).state, state)

    def test_a_worker_read_stopped_then_shutting_down_is_counted_after_it_vanishes(self):
        self.run_worker("stopped", minute=0)
        self.run_worker("shutting-down", minute=1)
        self.assertEqual(self.run_worker(None, minute=60)["totals"]["unregistered"], 0)
        self.assertEqual(self.run_worker(None, minute=70)["totals"]["unregistered"], 1)

    def test_a_console_that_never_appears_is_counted_once_after_the_provider_drops_it(self):
        for minute, state in enumerate(("running", "shutting-down", "terminated", "terminated")):
            result = self.run_worker(state, minute=minute)
            self.assertEqual(result["totals"]["unregistered"], 0)
        # The last read is at minute 3: no count until the provider's hour is over.
        for minute, counted in ((4, 0), (63, 0), (64, 1), (65, 1), (500, 1)):
            result = self.run_worker(None, minute=minute)
            self.assertEqual(result["totals"], {"launches": 1, "registered": 0, "unregistered": counted})
        # The count stays when the record expires, seven days after the last read.
        result = self.run_worker(None, minute=8 * 24 * 60)
        self.assertEqual(result["totals"]["unregistered"], 1)
        self.assertEqual(json.loads(self.state_file.read_text())["instances"], {})

    def test_an_expired_record_is_counted_before_it_is_pruned(self):
        self.assertEqual(self.run_worker("terminated")["totals"]["unregistered"], 0)
        self.assertEqual(self.run_worker(None, minute=8 * 24 * 60)["totals"]["unregistered"], 1)
        self.assertEqual(json.loads(self.state_file.read_text())["instances"], {})

    def test_an_exit_marker_without_a_registration_is_counted_at_once(self):
        result = self.run_worker("terminated", minute=0)
        self.assertEqual(result["totals"]["unregistered"], 0)
        result = self.run_worker("terminated", FAILED_PING, minute=1)
        self.assertEqual(result["totals"]["unregistered"], 1)
        for minute, state in ((2, "terminated"), (70, None)):
            result = self.run_worker(state, FAILED_PING, minute=minute)
            self.assertEqual(result["console_reads"], 0)
            self.assertEqual(result["totals"]["unregistered"], 1)

    def test_a_registered_worker_without_an_exit_marker_is_never_unregistered(self):
        # A reclaimed worker prints no exit marker: it stays a candidate while
        # the provider lists it, and its disappearance is not a failure.
        for minute in range(3):
            result = self.run_worker("terminated", "STEP register\nSTEP job\n", minute=minute)
            self.assertEqual(result["console_reads"], 1)
        result = self.run_worker(None, minute=70)
        self.assertEqual(result["totals"], {"launches": 1, "registered": 1, "unregistered": 0})

    def test_a_spot_marker_that_appears_late_is_published_once(self):
        # A live read already showed the registration; only the notice is late.
        self.run_worker("running", "STEP register\nSTEP job\n")
        for minute in (1, 2, 3):
            self.run_worker("terminated", "STEP register\nSTEP job\n", minute=minute)
        for minute in (4, 5):
            self.run_worker("terminated", SPOT_NOTICE, minute=minute)
        notices = [event for event in self.events_read() if event["event"] == "spot-interruption"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(self.record()["spot_interruption"][0], "terminate")

    def test_a_worker_that_vanished_in_a_live_state_is_not_counted(self):
        for state in ("running", "shutting-down"):
            with self.subTest(state=state):
                self.setUp()
                self.run_worker(state)
                self.assertEqual(self.run_worker(None, minute=70)["totals"]["unregistered"], 0)

    def test_a_failed_or_refused_run_counts_nothing_as_vanished(self):
        self.assertEqual(self.run_worker("terminated")["totals"]["unregistered"], 0)
        before = self.state_file.read_bytes()
        failure = ProviderRefusal("AWS_UNCERTAIN", "synthetic", uncertain=True)
        unlisted = self.build([], {})
        unlisted.aws.owned_instances_error = failure
        unread = self.build([instance("i-0123456789abcdef1")], {})
        unread.aws.console_output = mock.Mock(side_effect=failure)
        for exporter in (unlisted, unread):
            with self.assertRaises(ProviderRefusal):
                self.run_export(exporter, now=NOW + 70 * self.MINUTE)
            self.assertEqual(self.state_file.read_bytes(), before)
        self.assertEqual(self.run_worker(None, minute=71)["totals"]["unregistered"], 1)

    def test_a_worker_missing_from_one_list_is_not_counted_as_unregistered(self):
        # The provider inventory is eventually consistent: an empty list is a
        # valid answer, and the console can still appear after it.
        self.run_worker("terminated")
        for minute, state in ((1, None), (2, "terminated"), (3, None), (4, "terminated"), (5, None)):
            result = self.run_worker(state, minute=minute)
            self.assertEqual(result["totals"], {"launches": 1, "registered": 0, "unregistered": 0})
        for minute, state in ((6, "terminated"), (7, "terminated"), (8, None), (90, None)):
            result = self.run_worker(state, CLEAN_BOOT, minute=minute)
            self.assertEqual(result["totals"], {"launches": 1, "registered": 1, "unregistered": 0})

    def test_a_vanished_worker_that_is_listed_again_is_not_counted_twice(self):
        self.assertEqual(self.run_worker("terminated")["totals"]["unregistered"], 0)
        for minute, state in ((70, None), (71, "terminated"), (140, None), (141, "terminated"), (250, None)):
            result = self.run_worker(state, minute=minute)
            self.assertEqual(result["totals"], {"launches": 1, "registered": 0, "unregistered": 1})

    def test_a_record_an_older_version_counted_is_read_again(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.run_worker("terminated")
        state = json.loads(self.state_file.read_text())
        state["instances"][self.WORKER]["counted_unregistered"] = True
        state["totals"]["unregistered"] = 1
        self.state_file.write_text(json.dumps(state))
        result = self.run_worker("terminated", CLEAN_BOOT, minute=1)
        self.assertNotIn("state_rebuilt", result["notes"])
        # A counter cannot go down; the registration is counted as well, once.
        self.assertEqual(result["totals"], {"launches": 1, "registered": 1, "unregistered": 1})
        self.assertEqual(self.run_worker(None, minute=70)["totals"], result["totals"])

    def test_terminal_candidates_do_not_starve_each_other(self):
        live = [instance(f"i-0123456789abc0{index:02x}") for index in range(MAX_CONSOLE_READS - 4)]
        ended = [instance(f"i-0123456789abc1{index:02x}", state="terminated") for index in range(8)]
        live_ids = {item.instance_id for item in live}
        ended_ids = [item.instance_id for item in ended]
        read = []
        for minute in range(4):
            result, calls = self.run_many(live + ended, {}, minute)
            self.assertEqual(len(calls), MAX_CONSOLE_READS)
            self.assertLessEqual(live_ids, set(calls))
            self.assertIn("console_read_deferred", result["notes"])
            read.extend(identifier for identifier in calls if identifier not in live_ids)
        # Four reads per run: two full rounds, the oldest read first.
        self.assertEqual(read, ended_ids + ended_ids)
        # A worker that no run has read yet goes before every repeated read.
        fresh = instance("i-0123456789abc2ff", state="terminated")
        _, calls = self.run_many(live + ended + [fresh], {}, 4)
        self.assertEqual(
            [identifier for identifier in calls if identifier not in live_ids],
            [fresh.instance_id] + ended_ids[:3],
        )

    def test_a_deferred_worker_is_listed_and_not_counted_as_vanished(self):
        ended = [
            instance(f"i-0123456789abc1{index:02x}", state="terminated")
            for index in range(MAX_CONSOLE_READS + 4)
        ]
        for minute in range(6):
            result, calls = self.run_many(ended, {}, minute)
            self.assertEqual(len(calls), MAX_CONSOLE_READS)
            self.assertIn("console_read_deferred", result["notes"])
            self.assertEqual(result["totals"]["unregistered"], 0)
        for minute in (70, 71):
            result, _ = self.run_many([], {}, minute)
            self.assertEqual(
                result["totals"], {"launches": len(ended), "registered": 0, "unregistered": len(ended)}
            )

    def test_a_stopped_worker_that_was_read_waits_behind_live_workers(self):
        # The provider lists a stopped worker without a time limit. A repeated
        # read of one must not take a live worker's place or refuse the run.
        stopped = [instance(f"i-0123456789abc1{index:02x}", state="stopped") for index in range(8)]
        live = [instance(f"i-0123456789abc0{index:02x}") for index in range(MAX_CONSOLE_READS - 4)]
        self.run_many(stopped, {}, 0)
        result, calls = self.run_many(stopped + live, {}, 1)
        self.assertEqual(result["decision"], "reported")
        self.assertIn("console_read_deferred", result["notes"])
        self.assertLessEqual({item.instance_id for item in live}, set(calls))
        self.assertEqual(len(calls), MAX_CONSOLE_READS)
        self.assertEqual(result["totals"]["unregistered"], 0)
        # A listed worker has not vanished, also when its last read is hours old.
        result, _ = self.run_many(stopped, {}, 500)
        self.assertEqual(result["totals"]["unregistered"], 0)


def object_text(members):
    """Return the JSON text of an object from ``(name, value)`` pairs, where a name may occur twice.

    ``json.dumps`` writes a dictionary, which holds a key once, so it cannot write
    a repeated member. That is also why ``export`` cannot.
    """
    return "{" + ", ".join(f"{json.dumps(name)}: {json.dumps(value)}" for name, value in members) + "}"


class LaunchEvidenceContractTests(ExportCase):
    """The record that ``export`` writes is the one the launch evidence reader reads.

    These tests run the real exporter. A change to the record version, to a
    field the reader takes or to the write cadence fails here.
    """

    FUTILE_ID = "i-0123456789abcdea0"
    REGISTERED_ID = "i-0123456789abcdea1"
    KILLED_ID = "i-0123456789abcdea2"
    EMPTY_ID = "i-0123456789abcdea3"
    UNLABELLED_ID = "i-0123456789abcdea4"

    #: The three finished workers of the loader tests. The record says that none
    #: of them registered, and the provider lists all three as terminated. The
    #: console of the first shows registration and the other two never register.
    WORKER_IDS = ("i-0123456789abcdea0", "i-0123456789abcdea1", "i-0123456789abcdea2")

    def owned(self, instance_id, index, state="terminated"):
        return instance(instance_id, state=state, operation=operation_hex(index), zone="eu-central-1a")

    def records(self):
        return json.loads(self.state_file.read_text())["instances"]

    def test_the_default_record_path_is_the_one_beside_the_ledger(self):
        exporter = self.build([], {})
        self.assertEqual(default_record_path(exporter.config.state.database), self.state_file)

    def test_the_post_registration_steps_are_shipped_steps_after_the_register_step(self):
        self.assertTrue(POST_REGISTRATION_STEPS)
        self.assertLessEqual(POST_REGISTRATION_STEPS, STEP_NAMES)
        self.assertNotIn("register", POST_REGISTRATION_STEPS)

    def test_an_invalid_end_date_makes_the_file_malformed(self):
        for ended in ("x", True, float("nan"), NOW + 50):
            with self.subTest(ended=ended):
                self.write_workers([futile_record(NOW - 60 - index, index=index + 1, ended=ended) for index in range(3)])
                evidence = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
                self.assertEqual(evidence.state, "malformed")

    def test_the_loader_dates_the_end_of_an_older_record(self):
        record = futile_record(NOW - 60, index=1)
        del record["ended"]
        self.write_workers([record], ids=self.WORKER_IDS[:1])
        self.run_export(self.build([], {}))
        self.assertEqual(self.records()[self.WORKER_IDS[0]]["ended"], NOW - 60)

    def test_a_reread_of_an_ended_registered_worker_keeps_the_hold(self):
        # An older worker registered and was killed before its exit marker; three newer
        # workers are futile and hold admission. The provider still lists all four, and
        # their consoles are empty. The registered worker is read again for a late
        # console, which moves its ``seen``; the brake ranks by ``ended``, so the hold
        # stays. The registration is the step itself or only a later step, and the
        # record either predates ``ended`` or carries it.
        ids = [f"i-0123456789abcf{index:03x}" for index in range(4)]
        register = {"emitted": ["step:mount-options", "step:register"]}
        job_only = {
            "steps": ["mount-options", "job"],
            "registered": False,
            "counted_registered": False,
            "emitted": ["step:mount-options", "step:job"],
        }
        for name, shown in (("register", register), ("job only", job_only)):
            for dated in (False, True):
                with self.subTest(registration=name, dated=dated):
                    killed = registered_record(NOW - 600, index=1, exit_code=None, job_process=None, **shown)
                    if not dated:
                        del killed["ended"]
                    futile = [futile_record(NOW - 300 + index, index=index + 2) for index in range(3)]
                    self.write_workers([killed, *futile], ids=ids)
                    holding = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
                    self.assertTrue(holding.holds)
                    for minute in (1, 2):
                        now = NOW + minute * 60
                        exporter = self.build([self.owned(worker, index + 1) for index, worker in enumerate(ids)], {})
                        self.run_export(exporter, now=now)
                        self.assertEqual(self.console_read_calls(exporter), [[ids[0]]])
                        record = self.records()[ids[0]]
                        self.assertEqual((record["seen"], record["ended"]), (now, NOW - 600))
                        os.utime(self.state_file, (now, now))
                        evidence = read_launch_evidence(self.state_file, now, ledger_holding(self.state_file))
                        self.assertEqual(evidence.as_dict(), holding.as_dict())

    def test_a_stopped_registered_worker_read_later_as_shutting_down_keeps_the_gate_open(self):
        # Three older futile workers and a newer registered one that a read saw
        # `stopped`; the next read sees it `shutting-down`. The registration still counts.
        ids = [f"i-0123456789abcf{index:03x}" for index in range(4)]
        futile = [futile_record(NOW - 600 + index, index=index + 2) for index in range(3)]
        stopped = registered_record(
            NOW - 300, index=1, state="stopped", exit_code=None, job_process=None,
            emitted=["step:mount-options", "step:register"],
        )
        self.write_workers([stopped, *futile], ids=ids)
        before = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
        self.assertFalse(before.holds)
        listed = [self.owned(ids[0], 1, state="shutting-down")] + [
            self.owned(worker, index + 2) for index, worker in enumerate(ids[1:])
        ]
        self.run_export(self.build(listed, {}), now=NOW + 60)
        self.assertEqual(self.records()[ids[0]]["state"], "stopped")
        os.utime(self.state_file, (NOW + 60, NOW + 60))
        after = read_launch_evidence(self.state_file, NOW + 60, ledger_holding(self.state_file))
        self.assertEqual(after.as_dict(), before.as_dict())
        self.assertFalse(after.holds)

    def first_read_case(self, registered_state="running", live_count=None, terminated_count=5):
        """Write one registered worker and list it after the live workers and before never-read ended ones."""
        worker = "i-0123456789abcf000"
        registered = registered_record(
            NOW - 200, index=1, state=registered_state, exit_code=None, job_process=None,
            emitted=["step:mount-options", "step:register"],
        )
        self.write_workers([registered], ids=[worker])
        live_count = MAX_CONSOLE_READS - terminated_count if live_count is None else live_count
        live = [
            self.owned(f"i-0123456789abce{index:03x}", index + 20, state="running")
            for index in range(live_count)
        ]
        ended = [
            self.owned(f"i-0123456789abcd{index:03x}", index + 40)
            for index in range(terminated_count)
        ]
        return worker, live, ended

    def test_first_reads_keep_the_provider_order_of_the_earlier_release(self):
        # The earlier release read terminated first reads in provider order. A
        # worker read while running and listed first is read, also when never-read
        # workers follow it and the budget has room for only some of them.
        worker, live, ended = self.first_read_case(terminated_count=6, live_count=MAX_CONSOLE_READS - 5)
        exporter = self.build(live + [self.owned(worker, 1)] + ended, {})
        self.run_export(exporter, now=NOW + 60)
        self.assertEqual(self.records()[worker]["ended"], NOW + 60)
        self.assertNotIn(ended[-1].instance_id, self.console_read_calls(exporter)[0])

    def test_a_repeated_read_in_another_state_never_takes_a_first_read_slot(self):
        # A worker read `stopped` is now `shutting-down`. Its repeated read waits
        # behind every first read, as the earlier release did not read it at all.
        worker, live, ended = self.first_read_case(
            registered_state="stopped", live_count=MAX_CONSOLE_READS - 6, terminated_count=6
        )
        exporter = self.build([self.owned(worker, 1, state="shutting-down")] + live + ended, {})
        result = self.run_export(exporter, now=NOW + 60)
        read = self.console_read_calls(exporter)[0]
        self.assertEqual(set(read), {item.instance_id for item in live + ended})
        self.assertIn("console_read_deferred", result["notes"])
        self.assertEqual(self.records()[worker]["seen"], NOW - 200)

    def test_a_failed_repeated_read_keeps_the_first_reads(self):
        worker, _, _ = self.first_read_case()
        retry = "i-0123456789abcf001"
        state = json.loads(self.state_file.read_text())
        state["instances"][retry] = futile_record(NOW - 4000, index=2, exit_code=None, emitted=[])
        self.state_file.write_text(json.dumps(state))
        exporter = self.build([self.owned(worker, 1), self.owned(retry, 2)], {})
        reads = []

        def fail_the_repeated_read():
            reads.append(1)
            if len(reads) == 2:
                raise ProviderRefusal("AWS_UNCERTAIN", "synthetic", uncertain=True)

        exporter.aws.on_console_output = fail_the_repeated_read
        result = self.run_export(exporter, now=NOW + 60)
        self.assertEqual(len(reads), 2)
        self.assertIn("console_retry_failed", result["notes"])
        self.assertIn("console_read_deferred", result["notes"])
        records = self.records()
        self.assertEqual(records[worker]["ended"], NOW + 60)
        self.assertEqual((records[retry]["seen"], records[retry]["console"]), (NOW + 60, "failed"))

    def retry_after(self, *elapsed, hook=None, consoles=None):
        # A first read, then one repeated read for each value: the monotonic seconds
        # since the repeated reads began when that read would start. Returns each read time.
        worker, _, _ = self.first_read_case()
        retries = [f"i-0123456789abcf{index + 1:03x}" for index in range(len(elapsed))]
        state = json.loads(self.state_file.read_text())
        for index, retry in enumerate(retries):
            state["instances"][retry] = futile_record(NOW - 4000 + index, index=index + 2, exit_code=None, emitted=[])
        self.state_file.write_text(json.dumps(state))
        self.reads_before = state.get("console_reads", 0)
        owned = [self.owned(worker, 1)] + [self.owned(retry, index + 2) for index, retry in enumerate(retries)]
        exporter = self.build(owned, consoles or {})
        ticks = [0.0, 0.0, 0.0, *elapsed]  # the first two are the start of the one first read and its check
        exporter.monotonic = lambda: ticks.pop(0) if len(ticks) > 1 else ticks[0]
        exporter.aws.on_console_output = None if hook is None else (lambda: hook(exporter))
        result = self.run_export(exporter, now=NOW + 60)
        records = self.records()
        self.assertEqual(records[worker]["ended"], NOW + 60)
        return result, [records[retry]["seen"] for retry in retries]

    def test_repeated_reads_stop_at_their_time_budget(self):
        # The first reads keep the time of the earlier release; a repeated read
        # starts only while the run has time left to publish them.
        result, seen = self.retry_after(REPEATED_READ_SECONDS)
        self.assertEqual(seen, [NOW - 4000])
        self.assertNotIn("console_retry_failed", result["notes"])
        self.assertIn("console_read_deferred", result["notes"])

    def test_repeated_reads_run_within_their_time_budget(self):
        result, seen = self.retry_after(REPEATED_READ_SECONDS - 1)
        self.assertEqual(seen, [NOW + 60])
        self.assertNotIn("console_read_deferred", result["notes"])

    def test_a_refused_repeated_read_keeps_those_read_before_it(self):
        calls = []

        def refuse_the_second_repeated_read(_):
            calls.append(1)
            if len(calls) == 3:
                raise ProviderRefusal("AWS_UNCERTAIN", "synthetic", uncertain=True)

        result, seen = self.retry_after(0, 0, hook=refuse_the_second_repeated_read)
        self.assertEqual(seen, [NOW + 60, NOW + 60])
        self.assertIn("console_retry_failed", result["notes"])
        self.assertIn("console_read_deferred", result["notes"])

    def test_a_refused_repeated_read_never_starves_a_later_one(self):
        # The provider refuses the console of the oldest ended worker on every run,
        # slowly: the refusal uses the run's time for repeated reads. The worker goes
        # to the back of the queue, so the next run reads the later one first.
        oldest, later = "i-0123456789abcf001", "i-0123456789abcf002"

        def refuse_the_oldest(exporter):
            if exporter.aws.calls[-1][1] == [oldest]:
                raise ProviderRefusal("AWS_UNCERTAIN", "synthetic", uncertain=True)

        result, seen = self.retry_after(0, REPEATED_READ_SECONDS, hook=refuse_the_oldest)
        self.assertEqual(seen, [NOW + 60, NOW - 3999])
        self.assertIn("console_retry_failed", result["notes"])
        self.assertIn("console_read_deferred", result["notes"])
        owned = [self.owned("i-0123456789abcf000", 1), self.owned(oldest, 2), self.owned(later, 3)]
        exporter = self.build(owned, {})
        ticks = [0.0, 0.0, 0.0, REPEATED_READ_SECONDS]  # this run has no first read, only the start of that phase
        exporter.monotonic = lambda: ticks.pop(0) if len(ticks) > 1 else ticks[0]
        exporter.aws.on_console_output = lambda: refuse_the_oldest(exporter)
        self.run_export(exporter, now=NOW + 120)
        self.assertEqual(self.records()[later]["seen"], NOW + 120)

    def test_each_read_is_saved_before_the_next_repeated_read(self):
        # A run that the unit stops during its repeated reads has already published
        # the first reads, as the release without repeated reads would have, and
        # every repeated read made before the one in progress.
        saved = []

        def look_at_the_records(exporter):
            requested = exporter.aws.calls[-1][1]
            if requested == ["i-0123456789abcf001"]:
                saved.append(self.records()["i-0123456789abcf000"].get("ended"))
            if requested == ["i-0123456789abcf002"]:
                saved.append(self.records()["i-0123456789abcf001"]["seen"])

        self.retry_after(0, 0, hook=look_at_the_records)
        self.assertEqual(saved, [NOW + 60, NOW + 60])

    def test_a_repeated_read_never_aborts_the_run(self):
        # Any refusal, also one of the client setup when no first read built the
        # client, gives a note: the earlier release made no such call at all.
        def refuse_the_setup(exporter):
            if exporter.aws.calls[-1][1] == ["i-0123456789abcf001"]:
                raise ConfigRefusal("AWS_SDK_MISSING", "synthetic")

        result, seen = self.retry_after(0, hook=refuse_the_setup)
        self.assertEqual(result["decision"], "reported")
        self.assertIn("console_retry_failed", result["notes"])

    def test_a_failed_later_save_keeps_the_record_time_of_the_last_complete_one(self):
        # The record time is the launch evidence heartbeat: a save whose textfile
        # write fails must not advance it past the last save that completed.
        real = export_module._write_atomic
        seen_times, metrics_writes = [], []

        def fail_the_second_textfile(path, content, **keywords):
            if Path(path) == self.metrics:
                metrics_writes.append(path)
                if len(metrics_writes) == 2:
                    raise OSError("injected")
            return real(path, content, **keywords)

        def note_the_record_time(exporter):
            if exporter.aws.calls[-1][1] == ["i-0123456789abcf001"]:
                seen_times.append(os.stat(self.state_file).st_mtime_ns)

        with mock.patch.object(export_module, "_write_atomic", fail_the_second_textfile):
            result, _ = self.retry_after(0, hook=note_the_record_time)
        # The failure is optional work after the published run: it is noted, and the
        # run reports as the release without repeated reads would have.
        self.assertEqual(result["decision"], "reported")
        self.assertIn("console_retry_failed", result["notes"])
        self.assertEqual(os.stat(self.state_file).st_mtime_ns, seen_times[0])

    def test_a_repeated_read_that_does_not_answer_is_abandoned_at_the_bound(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def block_the_repeated_read(exporter):
            if exporter.aws.calls[-1][1] == ["i-0123456789abcf001"]:
                release.wait(30)

        began = time.monotonic()
        with mock.patch.object(export_module, "REPEATED_READ_SECONDS", 0.5):
            result, seen = self.retry_after(0, hook=block_the_repeated_read)
        self.assertLess(time.monotonic() - began, 10)
        self.assertEqual(result["decision"], "reported")
        self.assertIn("console_retry_failed", result["notes"])
        self.assertEqual(seen, [NOW + 60])

    def test_the_counters_add_up_over_the_saves_of_one_run(self):
        consoles = {"i-0123456789abcf000": "STEP job\n", "i-0123456789abcf001": "STEP mount-options\n"}
        result, _ = self.retry_after(0, consoles=consoles)
        emitted = [event["id"] for event in self.events_read()]
        self.assertIn("i-0123456789abcf000:step:job", emitted)
        self.assertIn("i-0123456789abcf001:step:mount-options", emitted)
        self.assertEqual((result["console_reads"], result["events_emitted"]), (2, len(emitted)))
        self.assertEqual(json.loads(self.state_file.read_text())["console_reads"], self.reads_before + 2)

    def test_a_repeated_read_out_of_time_keeps_those_read_before_it(self):
        result, seen = self.retry_after(0, REPEATED_READ_SECONDS)
        self.assertEqual(seen, [NOW + 60, NOW - 3999])
        self.assertIn("console_read_deferred", result["notes"])

    def test_repeated_reads_never_defer_the_first_read_of_an_end(self):
        # Live workers and five older repeated reads fill the budget. A registered
        # worker last read running is now terminated: its first final read must not
        # wait behind them, or three older futile workers keep the hold.
        retry_count = 5
        ids = [f"i-0123456789abcf{index:03x}" for index in range(4 + retry_count)]
        registered = registered_record(
            NOW - 200, index=1, state="running", exit_code=None, job_process=None,
            emitted=["step:mount-options", "step:register"],
        )
        futile = [futile_record(NOW - 600 + index, index=index + 2) for index in range(3)]
        retries = [
            futile_record(NOW - 4000, index=index + 5, exit_code=None, emitted=[])
            for index in range(retry_count)
        ]
        self.write_workers([registered, *futile, *retries], ids=ids)
        before = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
        self.assertTrue(before.holds)
        live = [
            self.owned(f"i-0123456789abce{index:03x}", index + 20, state="running")
            for index in range(MAX_CONSOLE_READS - retry_count)
        ]
        listed = live + [self.owned(worker, index + 1) for index, worker in enumerate(ids)]
        self.run_export(self.build(listed, {}), now=NOW + 60)
        self.assertEqual(self.records()[ids[0]]["ended"], NOW + 60)
        os.utime(self.state_file, (NOW + 60, NOW + 60))
        after = read_launch_evidence(self.state_file, NOW + 60, ledger_holding(self.state_file))
        self.assertFalse(after.holds)

    def test_a_late_console_holds_only_once_the_provider_publishes_it(self):
        # Three short workers ended before the provider published their consoles. The
        # empty reads are no evidence; the later reads show the exit marker without a
        # registration and make the three futile; after that no console is read again.
        owned = [self.owned(worker, index) for index, worker in enumerate(self.WORKER_IDS, start=1)]
        for minute, console, holds, reads in ((0, "", False, 1), (1, FAILED_PING, True, 1), (2, FAILED_PING, True, 0)):
            now = NOW + minute * 60
            exporter = self.build(owned, {worker: console for worker in self.WORKER_IDS})
            self.run_export(exporter, now=now)
            self.assertEqual(len(self.console_read_calls(exporter)), reads)
            os.utime(self.state_file, (now, now))
            evidence = read_launch_evidence(self.state_file, now, ledger_holding(self.state_file))
            self.assertEqual(evidence.holds, holds, minute)

    def test_the_reader_classifies_what_the_exporter_writes(self):
        never_registered = (
            "cloud-init: STEP mount-options\n"
            "cloud-init: level=error msg=\"failed to register runner\"\n"
            "cloud-init: bootstrap exiting rc=1\n"
        )
        killed = "cloud-init: STEP mount-options\ncloud-init: STEP register\n"
        owned = [
            self.owned(self.FUTILE_ID, 1),
            self.owned(self.REGISTERED_ID, 2),
            self.owned(self.KILLED_ID, 3),
            self.owned(self.EMPTY_ID, 4),
            self.owned(self.UNLABELLED_ID, 5, state="rebooting"),
        ]
        consoles = {
            self.FUTILE_ID: never_registered,
            self.REGISTERED_ID: CLEAN_BOOT,
            self.KILLED_ID: killed,
            self.EMPTY_ID: "",
            self.UNLABELLED_ID: CLEAN_BOOT,
        }
        # Wall time, so that the exporter's own write is the heartbeat the
        # reader judges, with no modification time set by the test.
        self.run_export(self.build(owned, consoles), now=time.time())
        records = self.records()
        self.assertEqual(records[self.UNLABELLED_ID]["state"], "unknown")
        verdicts = {key: classify(record) for key, record in records.items()}
        self.assertEqual(
            verdicts,
            {
                self.FUTILE_ID: FUTILE,
                self.REGISTERED_ID: REGISTERED,
                self.KILLED_ID: REGISTERED,
                self.EMPTY_ID: None,
                self.UNLABELLED_ID: None,
            },
        )
        evidence = read_launch_evidence(self.state_file, time.time(), ledger_holding(self.state_file))
        self.assertEqual(evidence.as_dict(), {"state": "fresh", "considered": 3, "futile": 1})

        # Age the file, then run again with the unlabelled instance gone from
        # the provider. The run rewrites the record, so it is fresh again, and
        # the unlabelled state is now null.
        old = time.time() - 3600
        os.utime(self.state_file, (old, old))
        self.run_export(self.build(owned[:4], consoles), now=time.time())
        self.assertGreater(os.stat(self.state_file).st_mtime, old)
        records = self.records()
        self.assertIsNone(records[self.UNLABELLED_ID]["state"])
        self.assertIsNone(classify(records[self.UNLABELLED_ID]))
        evidence = read_launch_evidence(self.state_file, time.time(), ledger_holding(self.state_file))
        self.assertEqual(evidence.as_dict(), {"state": "fresh", "considered": 3, "futile": 1})

    def test_three_workers_that_never_registered_hold(self):
        console = "cloud-init: STEP mount-options\ncloud-init: bootstrap exiting rc=1\n"
        owned = [self.owned(f"i-0123456789abcdeb{index}", index) for index in range(3)]
        self.run_export(self.build(owned, {item.instance_id: console for item in owned}), now=time.time())
        evidence = read_launch_evidence(self.state_file, time.time(), ledger_holding(self.state_file))
        self.assertEqual(evidence.as_dict(), {"state": "fresh", "considered": 3, "futile": 3})
        self.assertTrue(evidence.holds)

    def test_a_link_at_the_record_path_is_no_evidence_after_a_failed_run(self):
        # The reader refuses a link at the record path. The exporter must not
        # turn one into a regular file that carries the target's records or its
        # modification time, even when the run then fails at its textfile.
        wall = time.time()
        target = self.root / "elsewhere" / "observed.json"
        write_observed(target, [futile_record(wall - 60, index=index) for index in (1, 2, 3)], mtime=wall)
        recorded = ledger_holding(target)
        self.assertTrue(read_launch_evidence(target, wall, recorded).holds)
        before = (target.read_bytes(), os.stat(target).st_mtime_ns)
        self.state_file.parent.mkdir(parents=True)
        self.state_file.symlink_to(target)
        self.metrics.mkdir(parents=True)
        with self.assertRaises(OSError):
            self.run_export(self.build([], {}), now=wall)
        self.assertTrue(stat.S_ISREG(os.lstat(self.state_file).st_mode))
        self.assertEqual(self.records(), {})
        self.assertEqual(os.stat(self.state_file).st_mtime_ns, 0)
        evidence = read_launch_evidence(self.state_file, time.time(), recorded)
        self.assertEqual(evidence.state, "stale")
        self.assertFalse(evidence.holds)
        # The target of the link is not written.
        self.assertEqual((target.read_bytes(), os.stat(target).st_mtime_ns), before)

    def test_the_reader_accepts_every_marker_the_exporter_writes(self):
        # A reader that is stricter than the writer would switch the gate off
        # without any test that refuses a record noticing it.
        runner = "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"
        notice = "cloud-init: bootstrap spot-interruption action={} host=ip-10-0-0-1 runner={}\n"
        consoles = {
            "i-0123456789abcdec0": notice.format("terminate", runner),
            "i-0123456789abcdec1": notice.format("stop", "unknown"),
            "i-0123456789abcdec2": ONE_JOB_COMPLETED,
            "i-0123456789abcdec3": ONE_JOB_FAILED,
            "i-0123456789abcdec4": ONE_JOB_TIMEOUT,
        }
        owned = [self.owned(key, index) for index, key in enumerate(consoles, start=1)]
        self.run_export(self.build(owned, consoles), now=time.time())
        records = self.records()
        self.assertEqual(
            [records[key]["spot_interruption"] for key in list(consoles)[:2]],
            [["terminate", "ip-10-0-0-1", runner], ["stop", "ip-10-0-0-1", None]],
        )
        self.assertEqual(
            [records[key]["job_process"] for key in list(consoles)[2:]],
            [["completed", 0], ["failed", 42], ["timeout", 124]],
        )
        evidence = read_launch_evidence(self.state_file, time.time(), ledger_holding(self.state_file))
        # The workers share one read time, so all five are considered.
        self.assertEqual(evidence.as_dict(), {"state": "fresh", "considered": 5, "futile": 0})

    def test_the_reader_accepts_exactly_what_the_loader_keeps(self):
        # The exporter's own loader repairs or drops a record that it did not write. The
        # reader must refuse the same keys and the same marker values, so both
        # sides are asked about one file.
        runner = "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"
        valid = "i-0123456789abcdef0"
        cases = (
            (valid, "job_process", None, True),
            (valid, "job_process", ["completed", 0], True),
            (valid, "job_process", ["failed", 42], True),
            (valid, "job_process", ["timeout", 137], True),
            (valid, "job_process", [], False),
            (valid, "job_process", ["completed", 1], False),
            (valid, "job_process", [["completed"], 0], False),
            (valid, "spot_interruption", None, True),
            (valid, "spot_interruption", ["terminate", "ip-10-0-0-1", runner], True),
            (valid, "spot_interruption", ["terminate", "ip-10-0-0-1", None], True),
            (valid, "spot_interruption", ["terminate", "ip-10-0-0-1", "unknown"], False),
            (valid, "spot_interruption", ["terminate", "ip-10-0-0-1", ""], False),
            (valid, "spot_interruption", [], False),
            ("i-01234567", "job_process", None, True),
            ("i-0123456789abcdef01", "job_process", None, False),
            ("not-an-instance", "job_process", None, False),
        )
        for key, field, value, accepted in cases:
            with self.subTest(key=key, field=field, value=value):
                write_observed(
                    self.state_file,
                    mtime=NOW,
                    payload={
                        "version": STATE_VERSION,
                        "console_reads": 1,
                        "totals": {"launches": 1, "registered": 0, "unregistered": 1},
                        "instances": {key: futile_record(NOW - 60, **{field: value})},
                    },
                )
                _, note = load_state(self.state_file)
                self.assertEqual(note is None, accepted)
                evidence = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
                self.assertEqual(evidence.state == "fresh", accepted)

    def test_a_value_that_the_loader_drops_never_makes_the_reader_hold_alone(self):
        # ``state``, ``operation`` and ``steps`` are read leniently. A value of
        # the right type that ``export`` drops is no evidence to the reader, as
        # it is to the loader, and a value of the wrong type drops the file. So
        # the reader holds only where the record that ``export`` rewrites holds.
        older = {
            f"i-0123456789abcde{index:02x}": futile_record(NOW - 600 + 100 * index, index=index)
            for index in range(3)
        }
        bases = (
            lambda: futile_record(NOW - 50, index=9),
            lambda: registered_record(NOW - 50, index=9),
            lambda: registered_record(
                NOW - 50, index=9, job_process=None, registered=False, steps=["mount-options", "register"]
            ),
        )
        overrides = (
            ("steps", ["bogus"]),
            ("steps", ["Register"]),
            ("steps", ["register", "bogus"]),
            ("steps", ["mount-options", 5]),
            ("steps", "register"),
            ("state", "Terminated"),
            ("state", "running"),
            ("state", ""),
            ("state", ["terminated"]),
            ("operation", "x"),
            ("operation", operation_hex(9).upper()),
            ("operation", None),
            ("operation", 5),
        )
        for position, make in enumerate(bases):
            for field, value in overrides:
                with self.subTest(base=position, field=field, value=value):
                    record = make()
                    record[field] = value
                    write_observed(
                        self.state_file,
                        mtime=NOW,
                        payload={
                            "version": STATE_VERSION,
                            "console_reads": 4,
                            "totals": {"launches": 4, "registered": 0, "unregistered": 0},
                            "instances": {**older, "i-0123456789abcdef9": record},
                        },
                    )
                    raw = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
                    kept, _ = load_state(self.state_file)
                    write_observed(self.state_file, mtime=NOW, payload=kept)
                    rewritten = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
                    if raw.state == "fresh":
                        self.assertEqual(raw.as_dict(), rewritten.as_dict())
                    else:
                        self.assertEqual(raw.as_dict(), {"state": "malformed", "considered": 0, "futile": 0})

    def finished_workers(self, now, *, repeated):
        """Write the record of three finished workers and return its text and an exporter.

        The record says that none of them registered, and the exporter lists the
        same three as terminated. The console of the first shows registration, so a
        run that reads it again finds a worker that registered. When ``repeated``
        is true that worker is filed under its key twice, registered first and
        futile last, and ``json`` keeps the last.
        """
        first, second, third = self.WORKER_IDS
        members = [
            (first, futile_record(now - 300, index=1)),
            (second, futile_record(now - 240, index=2)),
            (third, futile_record(now - 180, index=3)),
        ]
        if repeated:
            members.insert(0, (first, registered_record(now - 300, index=1)))
        totals = json.dumps({"launches": 3, "registered": 1, "unregistered": 2})
        raw = (
            '{"version": %d, "console_reads": 3, "totals": %s, "instances": %s}'
            % (STATE_VERSION, totals, object_text(members))
        ).encode("utf-8")
        write_observed(self.state_file, raw=raw, mtime=now)
        never_registered = "cloud-init: STEP mount-options\ncloud-init: bootstrap exiting rc=1\n"
        owned = [self.owned(instance_id, index) for index, instance_id in enumerate(self.WORKER_IDS, start=1)]
        consoles = {first: CLEAN_BOOT, second: never_registered, third: never_registered}
        return raw, self.build(owned, consoles)

    def test_the_same_records_without_a_repeated_key_are_kept_and_hold(self):
        # The control of the next test: its file differs from this one by the
        # repeat only. The loader keeps finished records and does not read them
        # again, so the hold rests on the file.
        now = time.time()
        _, exporter = self.finished_workers(now, repeated=False)
        self.assertTrue(read_launch_evidence(self.state_file, now, ledger_holding(self.state_file)).holds)
        result = self.run_export(exporter, now=now)
        self.assertNotIn("state_rebuilt", result["notes"])
        self.assertEqual(result["console_reads"], 0)
        evidence = read_launch_evidence(self.state_file, time.time(), ledger_holding(self.state_file))
        self.assertEqual(evidence.as_dict(), {"state": "fresh", "considered": 3, "futile": 3})
        self.assertTrue(evidence.holds)

    def test_a_repeated_instance_key_cannot_turn_a_registered_worker_into_a_hold(self):
        # ``json`` keeps the last value of a repeated member. A loader that did so
        # would keep the futile record, skip the finished worker whose console
        # shows registration, and rewrite the file with a fresh heartbeat, so the
        # next pass would hold on evidence that nobody read. The loader refuses
        # the repeat as the reader does, so it cannot load the file, and the run
        # reads the three finished workers again.
        now = time.time()
        raw, exporter = self.finished_workers(now, repeated=True)
        first = self.WORKER_IDS[0]
        self.assertEqual(raw.count(f'"{first}":'.encode("ascii")), 2)
        self.assertFalse(json.loads(raw)["instances"][first]["registered"], "the last value is the futile one")
        self.assertEqual(read_launch_evidence(self.state_file, now, ledger_holding(self.state_file)).state, "malformed")

        result = self.run_export(exporter, now=now)

        # What the next pass sees: the worker registered, so nothing holds.
        evidence = read_launch_evidence(self.state_file, time.time(), ledger_holding(self.state_file))
        self.assertEqual(evidence.as_dict(), {"state": "fresh", "considered": 3, "futile": 2})
        self.assertFalse(evidence.holds)
        # Why: the file was not loaded, so every worker was read again.
        self.assertIn("state_rebuilt", result["notes"])
        self.assertEqual([set(call) for call in self.console_read_calls(exporter)], [set(self.WORKER_IDS)])
        self.assertEqual(result["console_reads"], 3)
        self.assertTrue(self.records()[first]["registered"])

    def test_a_nonstandard_json_constant_is_not_kept_and_rewritten_clean(self):
        # ``json`` accepts ``NaN``, ``Infinity`` and ``-Infinity``, but they are not
        # JSON and ``export`` never writes them. Each one sits in a field that the
        # loader drops, so a loader that accepted the word would keep the three
        # finished futile records and rewrite a clean file with a fresh heartbeat,
        # and the consoles, which show registration, would never be read.
        now = time.time()
        owned = [self.owned(instance_id, index) for index, instance_id in enumerate(self.WORKER_IDS, start=1)]
        consoles = {instance_id: CLEAN_BOOT for instance_id in self.WORKER_IDS}
        for word, constant in (("NaN", float("nan")), ("Infinity", float("inf")), ("-Infinity", float("-inf"))):
            for place in ("a field of a record", "a field of the top level"):
                with self.subTest(constant=word, place=place):
                    instances = {
                        instance_id: futile_record(now - 300 + 60 * index, index=index)
                        for index, instance_id in enumerate(self.WORKER_IDS, start=1)
                    }
                    payload = {
                        "version": STATE_VERSION,
                        "console_reads": 3,
                        "totals": {"launches": 3, "registered": 0, "unregistered": 3},
                        "instances": instances,
                    }
                    if place == "a field of the top level":
                        payload["console_reads"] = constant
                    else:
                        instances[self.WORKER_IDS[0]]["first_seen"] = constant
                    write_observed(self.state_file, mtime=now, payload=payload)
                    self.assertIn(word.encode("ascii"), self.state_file.read_bytes())
                    evidence = read_launch_evidence(self.state_file, now, ledger_holding(self.state_file))
                    self.assertEqual(evidence.state, "malformed")

                    result = self.run_export(self.build(owned, consoles), now=now)

                    evidence = read_launch_evidence(self.state_file, time.time(), ledger_holding(self.state_file))
                    self.assertEqual(evidence.as_dict(), {"state": "fresh", "considered": 3, "futile": 0})
                    self.assertFalse(evidence.holds)
                    self.assertIn("state_rebuilt", result["notes"])
                    self.assertEqual(result["console_reads"], 3)

    def test_the_loader_drops_a_record_that_names_a_member_twice_whole(self):
        # The loader takes the branch it takes for a file that is not JSON: it
        # returns an empty record and ``state_rebuilt``, whatever level repeats
        # and whatever the two values are. The reader calls the same file
        # ``malformed``, so neither side reads what the other refuses. Each file
        # is otherwise one that the loader keeps without a note.
        first = self.WORKER_IDS[0]
        record = futile_record(NOW - 60, index=1)
        totals = json.dumps({"launches": 1, "registered": 0, "unregistered": 1})
        instance_twice = object_text([(first, registered_record(NOW - 60, index=1)), (first, record)])
        zone_twice = object_text([*record.items(), ("zone", "eu-central-1b")])
        control = '{"version": %d, "console_reads": 1, "totals": %s, "instances": {"%s": %s}}'
        cases = (
            (
                "a member at the top level",
                '{"version": %d, "version": %d, "console_reads": 1, "totals": %s, "instances": {}}'
                % (STATE_VERSION, STATE_VERSION, totals),
            ),
            (
                "an instance key",
                '{"version": %d, "console_reads": 1, "totals": %s, "instances": %s}'
                % (STATE_VERSION, totals, instance_twice),
            ),
            ("a member of a record", control % (STATE_VERSION, totals, first, zone_twice)),
        )
        clean = control % (STATE_VERSION, totals, first, json.dumps(record))
        write_observed(self.state_file, raw=clean.encode("utf-8"), mtime=NOW)
        _, note = load_state(self.state_file)
        self.assertIsNone(note, "without a repeat the loader keeps the file as it is")
        empty = {
            "version": STATE_VERSION,
            "console_reads": 0,
            "totals": {"launches": 0, "registered": 0, "unregistered": 0},
            "instances": {},
        }
        for name, text in cases:
            with self.subTest(name):
                write_observed(self.state_file, raw=text.encode("utf-8"), mtime=NOW)
                self.assertEqual(load_state(self.state_file), (empty, "state_rebuilt"))
                evidence = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
                self.assertEqual(evidence.state, "malformed")

    # -- a stored value that bears on registration -------------------------------------
    #: Each value is a damaged form of registration evidence: the field is present
    #: and the loader cannot keep it. The first worker of each record may have read as
    #: registered while the field was intact, and as futile once the loader replaced it.
    DAMAGED_EVIDENCE = (
        ("job_process", ["completed", 1]),
        ("job_process", ["completed", "0"]),
        ("job_process", ["unknown", 0]),
        ("job_process", [["completed"], 0]),
        ("job_process", []),
        ("job_process", "completed"),
        ("job_process", 0),
        ("spot_interruption", ["evacuate", "../../etc/passwd", "not-a-uuid"]),
        ("spot_interruption", ["terminate", "ip-10-0-0-1", 5]),
        ("spot_interruption", []),
        ("spot_interruption", "terminate"),
        ("steps", None),
        ("steps", "register"),
        ("steps", [5]),
        ("steps", ["register", 5]),
        ("steps", ["register", None]),
        ("registered", None),
        ("registered", 1),
        ("registered", "true"),
    )

    #: The fields that show whether a worker registered. The reader requires each of them.
    REGISTRATION_FIELDS = ("registered", "steps", "job_process", "spot_interruption")

    #: Every damage: a value that the loader cannot keep, and a key that the record lacks.
    DAMAGES = (*DAMAGED_EVIDENCE, *((field, ABSENT) for field in REGISTRATION_FIELDS))

    #: What the loader makes of a damaged value when that is not the default. Each one
    #: still shows registration.
    REPAIRED = (
        ("steps", ["register", 5], ["register"]),
        ("steps", ["register", None], ["register"]),
        ("registered", 1, True),
        ("registered", "true", True),
    )
    DEFAULTS = {"registered": False, "steps": [], "job_process": None, "spot_interruption": None}

    def damaged(self, record, field, value):
        """Return ``record`` with one damage, what the loader makes of the field, and the verdict then."""
        if value is ABSENT:
            del record[field]
        else:
            record[field] = value
        for damaged_field, damaged_value, repaired in self.REPAIRED:
            if (field, value) == (damaged_field, damaged_value):
                return record, repaired, REGISTERED
        return record, self.DEFAULTS[field], None

    def totals(self):
        return json.loads(self.state_file.read_text())["totals"]

    def write_workers(self, records, *, ids=None, mtime=NOW):
        """Write a record of ended workers, filed under ``ids`` (``WORKER_IDS``) by position."""
        ids = self.WORKER_IDS if ids is None else ids
        write_observed(
            self.state_file,
            mtime=mtime,
            payload={
                "version": STATE_VERSION,
                "console_reads": len(records),
                "totals": {"launches": len(records), "registered": 0, "unregistered": len(records)},
                "instances": dict(zip(ids, records)),
            },
        )

    def test_a_damaged_record_is_kept_and_is_never_futile(self):
        # The reader refuses such a file whole, so the gate is open. An ended worker is
        # never read again, so a record kept with its exit marker would be written back
        # under a fresh heartbeat as a futile launch that nobody observed. The loader
        # keeps every other value, the bookkeeping included, and it keeps the exit marker
        # when the repaired value still shows registration.
        first = self.WORKER_IDS[0]
        for field, value in self.DAMAGES:
            for listed in (True, False):
                with self.subTest(field=field, value=value, listed=listed):
                    stored = futile_record(
                        NOW - 60, index=1, emitted=["step:mount-options", "error:register_failed", "exit:1"]
                    )
                    record, repaired, verdict = self.damaged(dict(stored), field, value)
                    self.write_workers(
                        [record, futile_record(NOW - 120, index=2), futile_record(NOW - 180, index=3)]
                    )
                    totals = self.totals()
                    evidence = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
                    self.assertEqual(evidence.state, "malformed")

                    state, note = load_state(self.state_file)

                    # The removal of an element that is not text is not noted by itself.
                    self.assertEqual(note, None if repaired == ["register"] else "state_rebuilt")
                    self.assertEqual(sorted(state["instances"]), sorted(self.WORKER_IDS))
                    expected = {**stored, field: repaired, "exit_code": 1 if verdict else None}
                    # A kept ``register`` step is the flag's own evidence.
                    expected["registered"] = expected["registered"] or "register" in expected["steps"]
                    self.assertEqual(state["instances"][first], expected)
                    owned = [self.owned(first, 1)] if listed else []
                    result = self.run_export(self.build(owned, {first: FAILED_PING}))
                    self.assertEqual((result["console_reads"], result["events_emitted"]), (0, 0))
                    self.assertEqual(self.totals(), totals)
                    self.assertEqual(classify(self.records()[first]), verdict)
                    os.utime(self.state_file, (NOW, NOW))
                    evidence = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
                    considered = 3 if verdict else 2
                    self.assertEqual(
                        evidence.as_dict(), {"state": "fresh", "considered": considered, "futile": 2}
                    )
                    self.assertFalse(evidence.holds)

    def test_registration_evidence_that_survives_a_damage_keeps_the_worker_registered(self):
        # A lost registration would let three futile workers hold. The console of each
        # worker holds only an exit marker, so the stored record alone shows it. That
        # marker has another status, so a run that cleared the stored one would publish
        # it. Both counted flags are set, so a run that lost one would count the worker.
        # Every record has one date, so the reader considers all of them.
        evidence_of = (
            ("registered", True, []),
            ("steps", ["mount-options", "register"], ["step:register"]),
            ("steps", ["mount-options", "job"], ["step:job"]),
            ("steps", ["mount-options", "claim-timeout"], ["step:claim-timeout"]),
            ("job_process", ["failed", 42], ["job-process:failed:42"]),
            (
                "spot_interruption",
                ["terminate", "ip-10-0-0-1", None],
                ["spot-interruption:terminate:ip-10-0-0-1:unknown"],
            ),
        )
        for field, value in self.DAMAGES:
            with self.subTest(field=field, value=value):
                workers = {}
                for shown, shown_value, markers in evidence_of:
                    for state in ("terminated", "running"):
                        # The damage of a field loses the evidence in that field.
                        if shown == field:
                            continue
                        index = len(workers) + 1
                        record = futile_record(
                            NOW,
                            index=index,
                            state=state,
                            exit_code=0,
                            errors=[],
                            emitted=["step:mount-options", "step:register", "exit:0", *markers],
                            counted_registered=True,
                            **{shown: shown_value},
                        )
                        workers[f"i-0123456789abcf{index:03x}"] = self.damaged(record, field, value)[0]
                futile = [futile_record(NOW, index=index) for index in (91, 92, 93)]
                self.write_workers([*workers.values(), *futile], ids=[*workers, *self.WORKER_IDS])
                totals = self.totals()
                owned = [self.owned(worker, index) for index, worker in enumerate(workers, start=1)]
                exporter = self.build(owned, dict.fromkeys(workers, "cloud-init: bootstrap exiting rc=1\n"))

                result = self.run_export(exporter)

                self.assertEqual(result["console_reads"], len(workers) // 2)
                kept = self.records()
                self.assertEqual({classify(kept[worker]) for worker in workers}, {REGISTERED})
                self.assertEqual({kept[worker]["exit_code"] for worker in workers}, {0})
                self.assertEqual(result["events_emitted"], 0)
                self.assertEqual(self.totals(), totals)
                os.utime(self.state_file, (NOW, NOW))
                evidence = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
                self.assertEqual(
                    evidence.as_dict(), {"state": "fresh", "considered": len(workers) + 3, "futile": 3}
                )
                self.assertFalse(evidence.holds)

    def test_an_ended_worker_with_only_a_job_outcome_keeps_its_record_and_its_history(self):
        # The console of the worker kept the job outcome and not the register step, and
        # an older version wrote the record without ``spot_interruption``. A loader that
        # dropped the record would let the three older workers hold when the provider no
        # longer lists the instance, and would count and emit it again when it does.
        ids = ("i-0123456789abcdea3", *self.WORKER_IDS)
        record = futile_record(
            NOW - 60,
            index=4,
            exit_code=0,
            errors=[],
            job_process=["completed", 0],
            emitted=["step:mount-options", "exit:0", "job-process:completed:0"],
        )
        del record["spot_interruption"]
        older = [futile_record(NOW - 60 - 60 * index, index=index) for index in (1, 2, 3)]
        console = "cloud-init: STEP mount-options\n" + ONE_JOB_COMPLETED + "cloud-init: bootstrap exiting rc=0\n"
        for listed in (True, False):
            with self.subTest(listed=listed):
                self.write_workers([record, *older], ids=ids)
                totals = self.totals()
                owned = [self.owned(ids[0], 4)] if listed else []

                result = self.run_export(self.build(owned, {ids[0]: console}))

                os.utime(self.state_file, (NOW, NOW))
                evidence = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
                self.assertEqual(evidence.as_dict(), {"state": "fresh", "considered": 3, "futile": 2})
                self.assertFalse(evidence.holds)
                self.assertEqual(self.totals(), totals)
                self.assertEqual(result["events_emitted"], 0)

    def test_an_exit_marker_that_a_live_record_learns_again_is_not_published_again(self):
        # The loader clears the exit marker when no registration evidence survives, and
        # the console of the live worker still shows it. Its identity is in the emitted
        # history, so no event repeats.
        first = self.WORKER_IDS[0]
        for field, value in self.DAMAGES:
            with self.subTest(field=field, value=value):
                record, _, verdict = self.damaged(
                    futile_record(NOW - 60, index=1, state="running"), field, value
                )
                # A trace of a registration would be restored, so only a record that shows one holds it.
                registered = ["step:register"] if verdict else []
                emitted = ["step:mount-options", *registered, "error:register_failed", "exit:1"]
                record |= {"emitted": emitted, "counted_registered": verdict is not None}
                self.write_workers([record])
                totals = self.totals()
                loaded = load_state(self.state_file)[0]["instances"][first]
                self.assertEqual(loaded["exit_code"], 1 if verdict else None)

                result = self.run_export(
                    self.build(
                        [self.owned(first, 1, state="running")], {first: "cloud-init: bootstrap exiting rc=1\n"}
                    )
                )

                self.assertEqual((result["console_reads"], result["events_emitted"]), (1, 0))
                self.assertEqual(self.records()[first]["exit_code"], 1)
                self.assertEqual(self.records()[first]["emitted"], emitted)
                self.assertEqual(self.totals(), totals)

    def test_a_value_that_the_loader_keeps_with_its_evidence_is_no_damage(self):
        # The loader still repairs a value that it can keep without losing what the
        # reader decides from. A Spot notice is normalised, and a step that is not in
        # the vocabulary is dropped, as before. A field that gates a verdict is
        # replaced by null, which never gives the record a futile verdict.
        cases = (
            ("spot_interruption", ["terminate", "ip-10-0-0-1", ""], REGISTERED),
            ("spot_interruption", ["terminate", "ip-10-0-0-1", "unknown"], REGISTERED),
            ("steps", ["register", "bogus"], REGISTERED),
            ("steps", ["bogus"], FUTILE),
            ("exit_code", 300, None),
            ("exit_code", "1", None),
            ("exit_code", 1.5, None),
            ("state", "Terminated", None),
            ("operation", "not-an-operation", None),
        )
        for field, value, verdict in cases:
            with self.subTest(field=field, value=value):
                self.write_workers([futile_record(NOW - 60, index=1, **{field: value})])

                state, note = load_state(self.state_file)

                self.assertEqual(note, "state_rebuilt")
                record = state["instances"][self.WORKER_IDS[0]]
                self.assertEqual(classify(record), verdict)
                self.assertEqual(record["exit_code"], None if field == "exit_code" else 1)

    def test_a_record_of_a_worker_that_has_not_ended_may_lack_a_registration_field(self):
        # The loader keeps the record. While the provider lists the worker, the run
        # reads its console again, and the console fills the field. Before that the
        # reader never counts the record, as it counts only a worker that ended.
        first = self.WORKER_IDS[0]
        runner = "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"
        console = (
            "cloud-init: STEP mount-options\n"
            "cloud-init: STEP register\n"
            "cloud-init: STEP job\n"
            "cloud-init: bootstrap one-job completed rc=0\n"
            f"cloud-init: bootstrap spot-interruption action=terminate host=ip-10-0-0-1 runner={runner}\n"
        )
        shown = {
            "registered": True,
            "steps": ["mount-options", "register", "job"],
            "job_process": ["completed", 0],
            "spot_interruption": ["terminate", "ip-10-0-0-1", runner],
        }
        for field in self.REGISTRATION_FIELDS:
            with self.subTest(field=field):
                record = futile_record(NOW - 60, index=1, state="running", exit_code=None)
                del record[field]
                self.write_workers([record])

                state, _ = load_state(self.state_file)

                self.assertEqual(sorted(state["instances"]), sorted(self.WORKER_IDS[:1]))
                self.assertIsNone(classify(state["instances"][first]))
                result = self.run_export(self.build([self.owned(first, 1, state="running")], {first: console}))
                self.assertEqual(result["console_reads"], 1)
                self.assertEqual(self.records()[first][field], shown[field])

    def test_a_damaged_record_is_not_futile_on_an_inherited_exit_marker(self):
        # The worker had not ended, and the damaged value may have shown that it
        # registered. The provider now lists it as ended and its console reads empty,
        # so a kept exit marker would pair with the damage into a futile launch that
        # no read observed.
        first = self.WORKER_IDS[0]
        now = time.time()
        for field, value in self.DAMAGES:
            with self.subTest(field=field, value=value):
                record = futile_record(now - 60, index=1, state="shutting-down", exit_code=1)
                record, _, verdict = self.damaged(record, field, value)
                self.write_workers([record], mtime=now)

                result = self.run_export(self.build([self.owned(first, 1)], {first: ""}), now=now)

                self.assertEqual(result["console_reads"], 1)
                self.assertEqual(self.records()[first]["state"], "terminated")
                evidence = read_launch_evidence(self.state_file, time.time(), ledger_holding(self.state_file))
                considered = 1 if verdict else 0
                self.assertEqual(evidence.as_dict(), {"state": "fresh", "considered": considered, "futile": 0})

    def test_a_record_that_lacks_a_field_the_reader_requires_is_never_loaded_as_futile(self):
        # The fields come from the reader, so a field that it starts to require is
        # covered here. The reader refuses a record that lacks one of them, and no
        # default that the loader gives may turn the refused record into a futile
        # launch. Only a record without a usable ``seen`` is dropped. In every other
        # one the reader finds no evidence.
        for field in RECORD_FIELDS:
            with self.subTest(field=field):
                record = futile_record(NOW - 60, index=1)
                del record[field]
                self.write_workers([record])
                evidence = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
                self.assertEqual(evidence.state, "malformed")

                state, _ = load_state(self.state_file)

                kept = state["instances"].get(self.WORKER_IDS[0])
                self.assertEqual(kept is None, field == "seen")
                self.assertIsNone(None if kept is None else classify(kept))

    def test_a_registration_that_the_exporter_wrote_survives_the_loss_of_its_fields(self):
        # The exporter writes the record of a registered worker. Then up to two of its
        # values are lost, and three older futile workers must not hold after the next
        # run. An ended worker keeps them from holding before that run too.
        worker = "i-0123456789abcf000"
        others = [f"i-0123456789abcf{index:03x}" for index in (1, 2, 3)]
        fields = (*self.REGISTRATION_FIELDS, "emitted")
        for name, console in {
            "full": CLEAN_BOOT,
            "job outcome only": "cloud-init: bootstrap one-job completed rc=0\ncloud-init: bootstrap exiting rc=0\n",
            "spot notice": SPOT_NOTICE,
        }.items():
            for state in ("terminated", "running"):
                self.run_export(self.build([self.owned(worker, 1, state=state)], {worker: console}))
                written = self.records()[worker]
                holding = {key for key in fields if written[key]}
                self.assertGreater(len(holding), 1)
                for lost in (set(pair) for size in (1, 2) for pair in itertools.combinations(fields, size)):
                    if holding <= lost:
                        # Nothing is left to show it. ``test_lost_evidence_is_not_recovered`` covers it.
                        continue
                    for value in (ABSENT, None, 5) if len(lost) == 1 else (ABSENT,):
                        with self.subTest(console=name, state=state, lost=sorted(lost), value=value):
                            record = json.loads(json.dumps(written)) | {"seen": NOW - 60}
                            for key in lost:
                                if value is ABSENT:
                                    del record[key]
                                else:
                                    record[key] = value
                            older = [futile_record(NOW - 120 - index, index=index + 2) for index in range(3)]
                            self.write_workers([record, *older], ids=[worker, *others])
                            totals = self.totals()
                            if state == "terminated":
                                before = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
                                self.assertFalse(before.holds)
                            # The worker has ended now, and its console reads as before.
                            self.run_export(self.build([self.owned(worker, 1)], {worker: console}))
                            self.assertEqual(classify(self.records()[worker]), REGISTERED)
                            if written.get("counted_registered") and "emitted" not in lost:
                                self.assertEqual(self.totals(), totals)
                            os.utime(self.state_file, (NOW, NOW))
                            evidence = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
                            self.assertEqual(evidence.as_dict(), {"state": "fresh", "considered": 3, "futile": 2})
                for path in (self.state_file, self.events, self.metrics):
                    path.unlink(missing_ok=True)

    def test_damaged_published_markers_are_no_futile_launch(self):
        # The lost list may have named the marker that showed the registration.
        for value in (ABSENT, None, 5, {}, ["exit:1", 5]):
            with self.subTest(value=value):
                record = futile_record(NOW - 60, index=1)
                record["emitted"] = value
                if value is ABSENT:
                    del record["emitted"]
                self.write_workers([record])
                before = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
                self.assertEqual(before.state, "malformed")
                self.run_export(self.build([], {}))
                self.assertIsNone(classify(self.records()[self.WORKER_IDS[0]]))

    def test_a_published_registration_is_not_counted_again(self):
        # The console of the live worker still shows the registration.
        worker = self.WORKER_IDS[0]
        live = [self.owned(worker, 1, state="running")]
        self.run_export(self.build(live, {worker: CLEAN_BOOT}))
        payload = json.loads(self.state_file.read_text())
        for key in ("registered", "counted_registered"):
            del payload["instances"][worker][key]
        write_observed(self.state_file, mtime=NOW, payload=payload)
        result = self.run_export(self.build(live, {worker: CLEAN_BOOT}))
        self.assertEqual((result["events_emitted"], self.totals()), (0, payload["totals"]))

    def test_a_counted_flag_is_no_registration_evidence(self):
        record = futile_record(NOW - 60, index=1, counted_registered="false")
        del record["job_process"]
        self.write_workers([record])
        self.run_export(self.build([], {}))
        kept = self.records()[self.WORKER_IDS[0]]
        self.assertEqual((kept["registered"], classify(kept)), (False, None))

    def test_an_invalid_published_marker_is_damage(self):
        # A job outcome was the only registration evidence, and its published marker
        # was changed to an identity that the command never produces.
        record = futile_record(NOW - 60, index=1, emitted=["job-process:completed:1", "exit:1"])
        self.write_workers([record])
        evidence = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
        self.assertEqual(evidence.state, "malformed")
        self.run_export(self.build([], {}))
        self.assertIsNone(classify(self.records()[self.WORKER_IDS[0]]))

    def test_a_kept_register_step_is_not_counted_unregistered(self):
        # The flag and the published markers are lost, the step and the counted flag stay,
        # and the next read sees the worker ended with an empty console.
        worker = self.WORKER_IDS[0]
        self.run_export(self.build([self.owned(worker, 1, state="running")], {worker: CLEAN_BOOT}))
        payload = json.loads(self.state_file.read_text())
        for key in ("registered", "emitted"):
            del payload["instances"][worker][key]
        write_observed(self.state_file, mtime=NOW, payload=payload)
        self.run_export(self.build([self.owned(worker, 1)], {worker: ""}))
        self.assertEqual(self.totals(), payload["totals"])

    def test_lost_evidence_is_not_recovered(self):
        # The limit: the damaged value was the only registration marker, so the record is
        # no evidence and takes no place among the newest three.
        ids = [f"i-0123456789abcf{index:03x}" for index in range(4)]
        for listed in (True, False):
            with self.subTest(listed=listed):
                lost = futile_record(NOW - 60, index=1, job_process=["completed", 1])
                older = [futile_record(NOW - 120 - index, index=index + 2) for index in range(3)]
                self.write_workers([lost, *older], ids=ids)
                self.run_export(self.build([self.owned(ids[0], 1)] if listed else [], {ids[0]: FAILED_PING}))
                self.assertIsNone(classify(self.records()[ids[0]]))
                os.utime(self.state_file, (NOW, NOW))
                evidence = read_launch_evidence(self.state_file, NOW, ledger_holding(self.state_file))
                self.assertEqual(evidence.as_dict(), {"state": "fresh", "considered": 3, "futile": 3})
                self.assertTrue(evidence.holds)

    def test_a_damaged_record_that_the_run_does_not_read_is_kept_and_is_no_evidence(self):
        # The run never reads an ended worker again, and it reads at most
        # ``MAX_CONSOLE_READS`` consoles of the workers that the record holds as not
        # ended. Every other record stays, and it is no evidence.
        count = MAX_CONSOLE_READS + 4
        ids = [f"i-0123456789abcf{index:03x}" for index in range(count)]
        for state, reads in (("terminated", 0), ("shutting-down", MAX_CONSOLE_READS)):
            with self.subTest(state=state):
                self.write_workers(
                    [
                        futile_record(NOW - 60, index=index + 1, state=state, job_process=["completed", 1])
                        for index in range(count)
                    ],
                    ids=ids,
                )
                launches = self.totals()["launches"]
                owned = [self.owned(instance_id, index + 1) for index, instance_id in enumerate(ids)]

                result = self.run_export(self.build(owned, {instance_id: CLEAN_BOOT for instance_id in ids}))

                self.assertEqual(result["console_reads"], reads)
                self.assertEqual("console_read_deferred" in result["notes"], reads > 0)
                self.assertIn("state_rebuilt", result["notes"])
                self.assertEqual(self.totals()["launches"], launches)
                verdicts = [classify(self.records()[instance_id]) for instance_id in ids]
                self.assertEqual(verdicts, [REGISTERED] * reads + [None] * (count - reads))

    # -- a record dated after the clock -----------------------------------------------------
    def test_a_registered_record_dated_after_the_clock_is_kept(self):
        # The console buffer of the ended worker holds only the exit marker, so the
        # stored record alone shows that the worker registered.
        worker = self.WORKER_IDS[0]
        stored = futile_record(
            NOW + 3600,
            state="running",
            exit_code=None,
            errors=[],
            steps=["mount-options", "register"],
            registered=True,
            emitted=["step:mount-options", "step:register"],
            counted_registered=True,
            counted_unregistered=False,
        )
        self.write_workers([stored], ids=[worker])
        before = json.loads(self.state_file.read_text())["totals"]

        result = self.run_export(self.build([self.owned(worker, 1)], {worker: "cloud-init: bootstrap exiting rc=0\n"}))

        record = self.records()[worker]
        self.assertTrue(record["registered"])
        self.assertEqual(record["seen"], NOW)
        self.assertEqual(classify(record), REGISTERED)
        self.assertEqual(json.loads(self.state_file.read_text())["totals"], before)
        self.assertEqual([event["id"] for event in self.events_read()], [f"{worker}:exit:0"])
        self.assertNotIn("state_rebuilt", result["notes"])

    def test_a_finished_record_dated_after_the_clock_is_no_evidence_at_that_date(self):
        # A finished record is not read again, so it keeps its date. It loses its exit marker: at that date it would
        # outrank a worker that registered before it.
        ahead = NOW + 3600
        records = [futile_record(ahead - age, index=age + 1) for age in range(3)]
        self.write_workers(records)
        listed = [self.owned(worker, index) for index, worker in enumerate(self.WORKER_IDS, start=1)]
        exporter = self.build(listed, {})

        self.run_export(exporter)

        self.assertEqual(self.console_read_calls(exporter), [])
        kept = [{**record, "exit_code": None} for record in records]
        self.assertEqual([self.records()[worker] for worker in self.WORKER_IDS], kept)
        for now, state, holds in ((NOW, "malformed", False), (ahead - 1, "malformed", False), (ahead, "fresh", False)):
            os.utime(self.state_file, (now, now))
            evidence = read_launch_evidence(self.state_file, now, ledger_holding(self.state_file))
            self.assertEqual((evidence.state, evidence.holds), (state, holds))


class RecordCadenceTests(ExportCase):
    """The reader takes the record's modification time as a heartbeat."""

    def owned(self):
        return [instance("i-0123456789abcdef0", state="terminated", operation=operation_hex(1))]

    def test_a_run_with_nothing_new_still_rewrites_the_record(self):
        consoles = {"i-0123456789abcdef0": CLEAN_BOOT}
        self.run_export(self.build(self.owned(), consoles))
        # The file system stamps wall time, which the fake clock is not.
        old = time.time() - 3600
        os.utime(self.state_file, (old, old))
        result = self.run_export(self.build(self.owned(), consoles), now=NOW + 60)
        self.assertEqual(result["events_emitted"], 0)
        self.assertEqual(result["console_reads"], 0)
        self.assertGreater(os.stat(self.state_file).st_mtime, old)

    def test_a_refused_run_leaves_the_record_alone(self):
        self.run_export(self.build(self.owned(), {"i-0123456789abcdef0": CLEAN_BOOT}))
        old = NOW - 3600
        os.utime(self.state_file, (old, old))
        before = self.state_file.read_bytes()
        unread = self.build([instance("i-0123456789abcdef1")], {})
        unread.aws.console_output = mock.Mock(side_effect=ProviderRefusal("AWS_UNCERTAIN", "synthetic", uncertain=True))
        with self.assertRaises(ProviderRefusal):
            self.run_export(unread, now=NOW + 60)
        self.assertEqual(self.state_file.read_bytes(), before)
        self.assertEqual(os.stat(self.state_file).st_mtime, old)

    def fail_the_textfile(self, consoles):
        """Write a record, age it, and return a run that cannot write its textfile.

        A directory where the textfile belongs cannot be replaced by a file. The
        second worker is new evidence, so the record that the run saves differs
        from the one on disk.
        """
        self.run_export(self.build(self.owned(), consoles))
        old = time.time() - 3600
        os.utime(self.state_file, (old, old))
        self.metrics.unlink()
        self.metrics.mkdir()
        consoles["i-0123456789abcdef1"] = CLEAN_BOOT
        owned = self.owned() + [
            instance("i-0123456789abcdef1", state="terminated", operation=operation_hex(2))
        ]
        return old, self.build(owned, consoles)

    def test_a_run_that_cannot_write_its_textfile_does_not_refresh_the_record(self):
        # The record's modification time is the launch evidence heartbeat, and
        # a run that fails must not refresh it. The record stays as the run saved
        # it, under the time that it had.
        old, exporter = self.fail_the_textfile({"i-0123456789abcdef0": CLEAN_BOOT})
        with self.assertRaises(OSError):
            self.run_export(exporter, now=NOW + 60)
        self.assertIn("i-0123456789abcdef1", json.loads(self.state_file.read_text())["instances"])
        self.assertEqual(os.stat(self.state_file).st_mtime, old)
        # The failed replacement leaves no temporary file behind.
        self.assertEqual(os.listdir(self.metrics.parent), [self.metrics.name])
        self.assertEqual(
            sorted(os.listdir(self.state_file.parent)),
            ["config-history.ndjson", "observed.json", "worker-events.ndjson"],
        )

    def test_the_events_of_a_run_that_failed_are_not_emitted_again(self):
        # A run publishes its events before it saves the record, and a run that
        # cannot write its textfile keeps the record that it saved, so the next
        # run does not emit those markers again.
        old, exporter = self.fail_the_textfile({"i-0123456789abcdef0": CLEAN_BOOT})
        with self.assertRaises(OSError):
            self.run_export(exporter, now=NOW + 60)
        published = [event["id"] for event in self.events_read()]
        self.assertTrue(any(key.startswith("i-0123456789abcdef1:") for key in published))
        self.metrics.rmdir()
        result = self.run_export(exporter, now=NOW + 120)
        self.assertEqual(result["events_emitted"], 0)
        self.assertEqual([event["id"] for event in self.events_read()], published)
        self.assertGreater(os.stat(self.state_file).st_mtime, old)

    def test_the_events_of_a_run_that_could_not_save_its_record_repeat_under_the_same_identities(self):
        # A run publishes its events before it saves the record, so a run that
        # cannot save it has published events that no record holds. Delivery stays
        # at least once: the next run emits again the markers that it still finds,
        # under the same identities, and a consumer can drop the repeat.
        consoles = {"i-0123456789abcdef0": CLEAN_BOOT, "i-0123456789abcdef1": CLEAN_BOOT}
        self.run_export(self.build(self.owned(), consoles))
        owned = self.owned() + [instance("i-0123456789abcdef1", state="terminated", operation=operation_hex(2))]
        real_replace = os.replace

        def fail_the_record(source, target, *arguments, **options):
            if Path(target) == self.state_file:
                raise OSError("injected")
            return real_replace(source, target, *arguments, **options)

        with mock.patch("os.replace", fail_the_record), self.assertRaises(OSError):
            self.run_export(self.build(owned, consoles), now=NOW + 60)
        published = [event["id"] for event in self.events_read()]
        self.assertTrue(any(key.startswith("i-0123456789abcdef1:") for key in published))
        self.run_export(self.build(owned, consoles), now=NOW + 120)
        repeated = [event["id"] for event in self.events_read()]
        self.assertEqual(set(repeated), set(published))
        self.assertGreater(len(repeated), len(published))

    def test_an_event_file_that_cannot_be_read_fails_the_run_before_any_write(self):
        # Only a missing event file is an empty stream. A file that exists and
        # cannot be read, such as one that another user owns, would otherwise be
        # replaced by the lines of this run alone, and every earlier line would be
        # lost. The run fails before it replaces any of its three files.
        consoles = {"i-0123456789abcdef0": CLEAN_BOOT, "i-0123456789abcdef1": CLEAN_BOOT}
        self.run_export(self.build(self.owned(), consoles))
        files = (self.events, self.state_file, self.metrics)
        before = [(path.read_bytes(), os.stat(path).st_mtime_ns) for path in files]
        owned = self.owned() + [instance("i-0123456789abcdef1", state="terminated", operation=operation_hex(2))]
        real_open = io.open

        def refuse_the_event_file(file, *arguments, **options):
            if isinstance(file, (str, os.PathLike)) and os.fspath(file) == str(self.events):
                raise PermissionError(13, "injected read", str(file))
            return real_open(file, *arguments, **options)

        with mock.patch("builtins.open", refuse_the_event_file), mock.patch("io.open", refuse_the_event_file):
            with self.assertRaises(PermissionError):
                self.run_export(self.build(owned, consoles), now=NOW + 60)
        self.assertEqual([(path.read_bytes(), os.stat(path).st_mtime_ns) for path in files], before)

    def outputs(self):
        """The bytes and the modification time of the record and the textfile."""
        return [(path.read_bytes(), os.stat(path).st_mtime_ns) for path in (self.state_file, self.metrics)]

    def test_a_fifo_at_the_event_path_fails_a_run_with_no_new_events_without_waiting(self):
        # The worker is finished after the first run, so the second run has no
        # new event. It still reads the event file, without blocking: a FIFO with
        # no writer would otherwise stop the run while it holds its locks.
        self.run_export(self.build(self.owned(), {"i-0123456789abcdef0": CLEAN_BOOT}))
        before = self.outputs()
        self.events.unlink()
        os.mkfifo(self.events)

        def release_a_blocked_reader():
            try:
                os.close(os.open(self.events, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass

        self.addCleanup(release_a_blocked_reader)
        outcome = []

        def run():
            try:
                outcome.append(self.run_export(self.build(self.owned(), {}), now=NOW + 60))
            except BaseException as error:  # noqa: BLE001 - reported to the test thread
                outcome.append(error)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive(), "the run blocked on the FIFO")
        self.assertIsInstance(outcome[0], OSError)
        self.assertEqual(self.outputs(), before)
        self.assertTrue(stat.S_ISFIFO(os.lstat(self.events).st_mode))

    def test_a_run_with_no_new_events_fails_when_the_event_file_cannot_be_read(self):
        # The event file exists, and neither its status nor its content can be
        # read, as for a run without access to it. The run must not take that for
        # a missing stream and go on: it fails before it replaces a file.
        self.run_export(self.build(self.owned(), {"i-0123456789abcdef0": CLEAN_BOOT}))
        before = self.outputs()
        events = (self.events.read_bytes(), os.stat(self.events).st_mtime_ns)
        target = str(self.events)
        real_stat, real_os_open, real_open = os.stat, os.open, io.open

        def refused(path):
            return isinstance(path, (str, os.PathLike)) and os.fspath(path) == target

        def stat_refusing(path, *arguments, **options):
            if refused(path):
                raise PermissionError(13, "injected stat", target)
            return real_stat(path, *arguments, **options)

        def os_open_refusing(path, *arguments, **options):
            if refused(path):
                raise PermissionError(13, "injected open", target)
            return real_os_open(path, *arguments, **options)

        def open_refusing(file, *arguments, **options):
            if refused(file):
                raise PermissionError(13, "injected open", target)
            return real_open(file, *arguments, **options)

        with (
            mock.patch("os.stat", stat_refusing),
            mock.patch("os.open", os_open_refusing),
            mock.patch("builtins.open", open_refusing),
            mock.patch("io.open", open_refusing),
            self.assertRaises(PermissionError),
        ):
            self.run_export(self.build(self.owned(), {}), now=NOW + 60)
        self.assertEqual(self.outputs(), before)
        self.assertEqual((self.events.read_bytes(), os.stat(self.events).st_mtime_ns), events)

    @contextlib.contextmanager
    def _reads_raising(self, target, error, *arguments, after=0):
        """Make ``os.read`` of ``target`` raise ``error(*arguments)`` once ``after`` reads of it have worked.

        The code opens ``target`` as it does. The file is known by the device and
        inode of the descriptor that is read, and every other descriptor reads as
        usual.
        """
        real_read = os.read
        status = os.stat(target)
        identity = (status.st_dev, status.st_ino)
        worked = 0

        def read(descriptor, length):
            nonlocal worked
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino) == identity:
                if worked >= after:
                    raise error(*arguments)
                worked += 1
            return real_read(descriptor, length)

        with mock.patch("os.read", read):
            yield

    @contextlib.contextmanager
    def failing_read_after_open(self, target):
        """Let the code open ``target`` as it does, then make ``os.read`` of it raise ``FileNotFoundError``."""
        with self._reads_raising(target, FileNotFoundError, 2, "injected read", str(target)):
            yield

    @contextlib.contextmanager
    def reads_that_would_block(self, target, *, after=0):
        """Make ``os.read`` of ``target`` raise ``BlockingIOError`` once ``after`` reads of it have worked.

        A file system that cannot serve a read yet does this to a non-blocking
        descriptor.
        """
        with self._reads_raising(target, BlockingIOError, errno.EAGAIN, "injected read", after=after):
            yield

    def test_an_event_file_whose_read_fails_after_its_open_fails_the_run(self):
        # The open found the file, so a later error is not a missing stream.
        self.run_export(self.build(self.owned(), {"i-0123456789abcdef0": CLEAN_BOOT}))
        before = self.outputs()
        events = (self.events.read_bytes(), os.stat(self.events).st_mtime_ns)
        with self.failing_read_after_open(self.events), self.assertRaises(FileNotFoundError):
            self.run_export(self.build(self.owned(), {}), now=NOW + 60)
        self.assertEqual(self.outputs(), before)
        self.assertEqual((self.events.read_bytes(), os.stat(self.events).st_mtime_ns), events)

    def test_a_record_whose_read_fails_after_its_open_is_rebuilt(self):
        # The open found the record, so a later error is an unreadable record,
        # which restarts the counters with a note, and not an absent one.
        self.run_export(self.build(self.owned(), {"i-0123456789abcdef0": CLEAN_BOOT}))
        with self.failing_read_after_open(self.state_file):
            result = self.run_export(self.build(self.owned(), {}), now=NOW + 60)
        self.assertIn("state_rebuilt", result["notes"])

    def test_an_event_file_whose_read_would_block_fails_before_it_is_replaced(self):
        # A read that would block stops short of the end of the file. The lines read
        # before it, or none, must not be taken for the whole history and written
        # back over it as a run that succeeded.
        self.run_export(self.build(self.owned(), {"i-0123456789abcdef0": CLEAN_BOOT}))
        history = self.events_read()
        register = next(event for event in history if event.get("step") == "register")
        later = dict(register, id="i-0123456789abcdef1:step:register", instance="i-0123456789abcdef1")
        before = (self.events.read_bytes(), os.stat(self.events).st_mtime_ns)
        for worked in (0, 1):
            with self.subTest(reads_that_worked=worked):
                with self.reads_that_would_block(self.events, after=worked), self.assertRaises(BlockingIOError):
                    _append_events(self.events, [later])
                self.assertEqual((self.events.read_bytes(), os.stat(self.events).st_mtime_ns), before)
        # The same call keeps the history and adds the line when the read works.
        _append_events(self.events, [later])
        self.assertEqual(
            [event["id"] for event in self.events_read()],
            [event["id"] for event in history] + [later["id"]],
        )

    def test_a_record_whose_read_would_block_is_unreadable_and_is_rebuilt(self):
        # A read that would block is a read that failed, as an error after the open
        # is. It must not give the part of the record that was read, or none: the run
        # would read a cut or an absent record, and save its own under the time of
        # the file that it read and not under the epoch.
        self.run_export(self.build(self.owned(), {"i-0123456789abcdef0": CLEAN_BOOT}))
        content, times = _read_record(self.state_file)
        self.assertIsInstance(content, bytes)
        self.assertNotEqual(times, (0, 0))
        for worked in (0, 1):
            with self.subTest(reads_that_worked=worked), self.reads_that_would_block(self.state_file, after=worked):
                content, times = _read_record(self.state_file)
                self.assertIs(content, UNREADABLE_RECORD)
                self.assertEqual(times, (0, 0))
        with self.reads_that_would_block(self.state_file):
            result = self.run_export(self.build(self.owned(), {}), now=NOW + 60)
        self.assertIn("state_rebuilt", result["notes"])

    def test_a_deleted_record_is_rebuilt_with_the_rebuilding_run_time(self):
        consoles = {"i-0123456789abcdef0": CLEAN_BOOT}
        self.run_export(self.build(self.owned(), consoles))
        self.assertEqual(json.loads(self.state_file.read_text())["instances"]["i-0123456789abcdef0"]["seen"], NOW)
        self.state_file.unlink()
        self.run_export(self.build(self.owned(), consoles), now=NOW + 500)
        record = json.loads(self.state_file.read_text())["instances"]["i-0123456789abcdef0"]
        self.assertEqual(record["seen"], NOW + 500)
        self.assertEqual(record["first_seen"], NOW + 500)


class PublishedCounterTests(ExportCase):
    """The textfile never carries a total that the record on disk lacks.

    A collector that read a counter must not read a lower one in a later run, so
    a run saves its totals before it publishes them, whatever a write does. The
    record keeps the modification time that it had until the run is over. A record
    that a run cannot read restarts the counters, as a deleted one does.
    """

    #: Each counter of the textfile, with the place in the record that holds its total.
    COUNTERS = (
        ("ci_burst_worker_launches_total", lambda record: record["totals"]["launches"]),
        ("ci_burst_worker_registered_total", lambda record: record["totals"]["registered"]),
        ("ci_burst_worker_unregistered_total", lambda record: record["totals"]["unregistered"]),
        ("ci_burst_export_console_reads_total", lambda record: record["console_reads"]),
    )
    WORKER = "i-0123456789abcdef0"
    LATER = "i-0123456789abcdef1"

    def setUp(self):
        super().setUp()
        #: What the textfile held after each run, in order.
        self.history = []

    def exporter(self, *, later):
        """An exporter over the first worker, and over the later one while ``later`` is true."""
        owned = [instance(self.WORKER, state="terminated", operation=operation_hex(1))]
        if later:
            owned.append(instance(self.LATER, state="terminated", operation=operation_hex(2)))
        return self.build(owned, {self.WORKER: CLEAN_BOOT, self.LATER: CLEAN_BOOT})

    def published(self):
        """The value of each counter in the textfile on disk."""
        names = dict(self.COUNTERS)
        values = {}
        for line in self.metrics.read_text().splitlines():
            name = line.split("{", 1)[0]
            if name in names:
                values[name] = int(line.rsplit(" ", 1)[1])
        return values

    def saved(self):
        """The same counters in the record on disk."""
        record = json.loads(self.state_file.read_text())
        return {name: read(record) for name, read in self.COUNTERS}

    def note(self):
        """Hold the textfile's counters within the record's, and keep them to compare with later runs."""
        published, saved = self.published(), self.saved()
        for name, value in published.items():
            self.assertLessEqual(value, saved[name], name)
        self.history.append(published)

    def assert_never_fell(self):
        for name, _ in self.COUNTERS:
            series = [snapshot[name] for snapshot in self.history]
            self.assertEqual(series, sorted(series), name)

    def first_run(self):
        self.run_export(self.exporter(later=False))
        self.note()

    def age_the_record(self):
        old = time.time() - 3600
        os.utime(self.state_file, (old, old))
        return old

    @contextlib.contextmanager
    def intercepting(self, hook):
        """Call ``hook(path)`` before every ``os.replace`` onto a path and every ``os.utime`` of one.

        The hook may raise to fail that call. Every other call goes through.
        """
        real_replace, real_utime = os.replace, os.utime

        def replace(source, target, *arguments, **options):
            hook(Path(target))
            return real_replace(source, target, *arguments, **options)

        def utime(path, *arguments, **options):
            hook(Path(path))
            return real_utime(path, *arguments, **options)

        with mock.patch("os.replace", replace), mock.patch("os.utime", utime):
            yield

    def test_a_record_that_cannot_be_saved_leaves_the_textfile_alone(self):
        self.first_run()

        def fail_at_the_record(path):
            if path == self.state_file:
                raise OSError("injected")

        with self.intercepting(fail_at_the_record), self.assertRaises(OSError):
            self.run_export(self.exporter(later=True), now=NOW + 60)
        self.note()
        # The later worker leaves the provider's inventory before the next run.
        self.run_export(self.exporter(later=False), now=NOW + 120)
        self.note()
        self.assert_never_fell()

    def test_a_run_that_stops_after_publishing_cannot_lower_a_later_counter(self):
        self.first_run()
        replaced = []

        def fail_after_the_textfile(path):
            if path == self.metrics:
                replaced.append(path)
            elif replaced and path == self.state_file:
                raise OSError("injected")

        with self.intercepting(fail_after_the_textfile), self.assertRaises(OSError):
            self.run_export(self.exporter(later=True), now=NOW + 60)
        self.assertEqual(len(replaced), 1)
        self.note()
        self.run_export(self.exporter(later=False), now=NOW + 120)
        self.note()
        self.assert_never_fell()

    def test_a_run_that_cannot_write_its_textfile_keeps_the_record_under_its_old_time(self):
        self.first_run()
        old = self.age_the_record()
        saves = []

        def fail_the_textfile(path):
            if path == self.metrics:
                raise OSError("injected textfile")
            if path == self.state_file:
                saves.append(path)

        with self.intercepting(fail_the_textfile), self.assertRaises(OSError) as raised:
            self.run_export(self.exporter(later=True), now=NOW + 60)
        self.assertEqual(str(raised.exception), "injected textfile")
        # The record is saved once and is not written again after the failure.
        self.assertEqual(saves, [self.state_file])
        self.assertEqual(os.stat(self.state_file).st_mtime, old)
        self.assertEqual(self.saved()["ci_burst_worker_launches_total"], 2)
        self.note()
        self.run_export(self.exporter(later=False), now=NOW + 120)
        self.note()
        self.assert_never_fell()

    def test_an_interrupt_leaves_the_record_ahead_under_its_old_time(self):
        class Interrupted(BaseException):
            pass

        self.first_run()
        old = self.age_the_record()

        def interrupt_the_textfile(path):
            if path == self.metrics:
                raise Interrupted()

        with self.intercepting(interrupt_the_textfile), self.assertRaises(Interrupted):
            self.run_export(self.exporter(later=True), now=NOW + 60)
        self.assertEqual(os.stat(self.state_file).st_mtime, old)
        self.assertEqual(self.saved()["ci_burst_worker_launches_total"], 2)
        self.note()

    # -- the directory locks ------------------------------------------------
    # The locks are a guard that makes an accidental second run wait. These tests
    # show the mechanism only: a set of export files has one writer, and the
    # locks attach no guarantee to any other sharing.

    def test_lock_mechanism_a_run_waits_while_its_directory_is_held(self):
        # The test holds the record's directory and saves a newer record
        # meanwhile: the run waits, then starts from that record.
        self.first_run()
        before = (self.state_file.read_bytes(), os.stat(self.state_file).st_mtime_ns)
        with self.watching_locks():
            with self.holding(self.state_file.parent):
                run = BackgroundRun(self, self.exporter(later=True), now=NOW + 60).start()
                self.assertTrue(run.waits(), "the run did not wait for the lock")
                self.assertEqual((self.state_file.read_bytes(), os.stat(self.state_file).st_mtime_ns), before)
                newer = json.loads(before[0])
                newer["totals"]["launches"] = 7
                self.state_file.write_text(json.dumps(newer))
            self.assertIsInstance(run.finish(), dict)
        self.assertEqual(self.saved()["ci_burst_worker_launches_total"], 8)
        self.assertEqual(self.published()["ci_burst_worker_launches_total"], 8)

    def test_lock_mechanism_leaves_no_lock_file(self):
        # The lock is on directories, so a run creates no file besides its
        # outputs. An entry left at the former lock path does not stop it.
        self.state_file.parent.mkdir(parents=True)
        leftover = self.state_file.parent / "observed.json.lock"
        leftover.mkdir()
        self.run_export(self.exporter(later=False))
        self.assertEqual(
            sorted(os.listdir(self.state_file.parent)),
            ["config-history.ndjson", "observed.json", "observed.json.lock", "worker-events.ndjson"],
        )
        self.assertEqual(os.listdir(leftover), [])
        self.assertEqual(os.listdir(self.metrics.parent), [self.metrics.name])

    def test_lock_mechanism_an_output_at_the_former_lock_path_cannot_replace_the_lock(self):
        # A run whose textfile is named like the former lock file replaces that
        # file. The lock is on the directory, so a run that waited while the file
        # was replaced and one that starts afterwards still wait.
        self.first_run()
        renamed = self.state_file.parent / "observed.json.lock"
        with self.watching_locks():
            replacing = BackgroundRun(self, self.exporter(later=False), pause=True, metrics_file=renamed).start()
            self.assertTrue(replacing.past_lock.wait(5))
            waiting = BackgroundRun(self, self.exporter(later=True), pause=True, now=NOW + 60).start()
            self.assertTrue(waiting.waits())
            self.assertIsInstance(replacing.finish(), dict)
            self.assertTrue(waiting.past_lock.wait(5))
            later = BackgroundRun(self, self.exporter(later=True), now=NOW + 120).start()
            self.assertTrue(later.waits(), "a run started after the replacement did not wait")
            self.assertIsInstance(waiting.finish(), dict)
            self.assertIsInstance(later.finish(), dict)

    def test_a_record_that_cannot_be_read_restarts_the_counters(self):
        # An intact record that the run cannot read is replaced, as a deleted or
        # damaged one is, and its totals restart. A run that then cannot write
        # its textfile leaves the new record under the epoch, so it carries no
        # fresh heartbeat. The first open of the record fails, and any later one
        # would succeed, as for a record that is unreadable for a moment.
        self.run_export(self.exporter(later=True))
        self.assertEqual(self.saved()["ci_burst_worker_launches_total"], 2)
        os.utime(self.state_file)
        real_open = io.open
        failed = []

        def open_failing_once(file, *arguments, **options):
            if not failed and isinstance(file, (str, os.PathLike)) and os.fspath(file) == str(self.state_file):
                failed.append(file)
                raise PermissionError(13, "injected read", str(file))
            return real_open(file, *arguments, **options)

        def run_with_the_first_read_failing(now):
            failed.clear()
            with mock.patch("builtins.open", open_failing_once), mock.patch("io.open", open_failing_once):
                return self.run_export(self.exporter(later=False), now=now)

        self.metrics.unlink()
        self.metrics.mkdir()
        with self.assertRaises(IsADirectoryError):
            run_with_the_first_read_failing(NOW + 60)
        self.assertEqual(len(failed), 1)
        self.assertEqual(self.saved()["ci_burst_worker_launches_total"], 1)
        self.assertEqual(os.stat(self.state_file).st_mtime_ns, 0)
        evidence = read_launch_evidence(self.state_file, time.time(), ledger_holding(self.state_file))
        self.assertEqual(evidence.state, "stale")

        self.metrics.rmdir()
        result = run_with_the_first_read_failing(NOW + 120)
        self.assertEqual(len(failed), 1)
        self.assertIn("state_rebuilt", result["notes"])
        self.assertEqual(self.saved()["ci_burst_worker_launches_total"], 1)
        self.assertEqual(self.published()["ci_burst_worker_launches_total"], 1)

    def test_the_record_holds_the_totals_before_the_textfile_and_ages_until_the_run_ends(self):
        self.first_run()
        old = self.age_the_record()
        before_the_textfile = []

        def look_at_the_record(path):
            if path == self.metrics:
                launches = self.saved()["ci_burst_worker_launches_total"]
                before_the_textfile.append((launches, os.stat(self.state_file).st_mtime))

        with self.intercepting(look_at_the_record):
            self.run_export(self.exporter(later=True), now=NOW + 60)
        self.assertEqual(before_the_textfile, [(2, old)])
        self.assertGreater(os.stat(self.state_file).st_mtime, old)
        self.note()

    def test_the_record_is_synced_to_its_directory_before_the_textfile_is_replaced(self):
        # Renaming the record first fixes what a reader sees, not what survives a
        # power loss. Unless the record's rename is on disk before the textfile is
        # replaced, the textfile could outlive a record that holds its totals.
        calls = []
        real_replace, real_fsync = os.replace, os.fsync

        def replace(source, target, *arguments, **options):
            calls.append(("replace", Path(target)))
            return real_replace(source, target, *arguments, **options)

        def fsync(descriptor):
            status = os.fstat(descriptor)
            calls.append(("fsync", stat.S_ISDIR(status.st_mode), (status.st_dev, status.st_ino)))
            return real_fsync(descriptor)

        with mock.patch("os.replace", replace), mock.patch("os.fsync", fsync):
            _publish(self.state_file, "{}\n", (0, 0), self.metrics, "# textfile\n")
        directory = os.stat(self.state_file.parent)
        record_directory = ("fsync", True, (directory.st_dev, directory.st_ino))
        replaced_record = calls.index(("replace", self.state_file))
        replaced_textfile = calls.index(("replace", self.metrics))
        synced = [position for position, call in enumerate(calls) if call == record_directory]
        self.assertTrue(any(replaced_record < position < replaced_textfile for position in synced), calls)

    def test_a_first_run_that_cannot_write_its_textfile_leaves_a_stale_record(self):
        # With no record to read, the run saves its record under the epoch, so the
        # failed run leaves no fresh heartbeat.
        self.metrics.mkdir(parents=True)
        with self.assertRaises(OSError):
            self.run_export(self.exporter(later=False))
        self.assertEqual(self.saved()["ci_burst_worker_launches_total"], 1)
        self.assertEqual(os.stat(self.state_file).st_mtime_ns, 0)
        evidence = read_launch_evidence(self.state_file, time.time(), ledger_holding(self.state_file))
        self.assertEqual(evidence.state, "stale")
        self.assertEqual(sorted(os.listdir(self.state_file.parent)), sorted([self.events.name, "config-history.ndjson", "observed.json"]))


class FirstReadTests(ExportCase):
    """One refused read costs only its own worker, and the record says what the last read gave."""

    ANSWERS = "i-0123456789abcdef0"
    REFUSED = "i-0123456789abcdef1"

    def run_live(self, consoles, refused=(), minute=0):
        exporter = self.build([instance(self.ANSWERS), instance(self.REFUSED)], consoles)

        def refuse():
            if set(exporter.aws.calls[-1][1]) & set(refused):
                raise ProviderRefusal("AWS_UNCERTAIN", "synthetic", uncertain=True)

        exporter.aws.on_console_output = refuse
        return self.run_export(exporter, now=NOW + minute * 60)

    def records(self):
        return json.loads(self.state_file.read_text())["instances"]

    def test_one_refused_first_read_keeps_the_evidence_of_the_others(self):
        result = self.run_live({self.ANSWERS: CLEAN_BOOT, self.REFUSED: CLEAN_BOOT}, refused=[self.REFUSED])
        self.assertEqual({event["instance"] for event in self.events_read()}, {self.ANSWERS})
        self.assertEqual(result["console_reads"], 1)
        self.assertIn("console_read_failed", result["notes"])
        self.assertIn("console_read_deferred", result["notes"])
        self.assertEqual(list(self.records()), [self.ANSWERS])

    def test_slow_first_reads_stop_in_time_to_save_those_that_answered(self):
        # A run that the unit's start timeout stops saves nothing, so reads must not use that timeout up.
        workers = [f"i-0123456789abcdef{index}" for index in range(5)]
        exporter = self.build([instance(worker) for worker in workers], {worker: CLEAN_BOOT for worker in workers})
        elapsed = [0.0]
        exporter.monotonic = lambda: elapsed[0]
        exporter.aws.on_console_output = lambda: elapsed.__setitem__(0, elapsed[0] + 50)

        result = self.run_export(exporter)

        self.assertEqual(set(self.records()), set(workers[:3]))
        self.assertIn("console_read_deferred", result["notes"])
        self.assertNotIn("console_read_failed", result["notes"])

    def test_a_large_fleet_that_runs_out_of_time_reads_every_worker_within_a_few_runs(self):
        live = [instance(f"i-0123456789abcd0{index:02x}") for index in range(40)]
        ended = [instance(f"i-0123456789abcd1{index:02x}", state="terminated") for index in range(10)]
        hanging = {item.instance_id for item in live[:3]}
        exporter = self.build(live + ended, {}, max_instances=40)
        elapsed = [0.0]
        exporter.monotonic = lambda: elapsed[0]
        selected = []

        def answer():
            worker = exporter.aws.calls[-1][1][0]
            selected.append(worker)
            elapsed[0] += 40 if worker in hanging else 3
            if worker in hanging:
                raise ProviderRefusal("AWS_UNCERTAIN", "synthetic", uncertain=True)

        exporter.aws.on_console_output = answer
        for minute in range(20):
            elapsed[0] = 0.0
            self.assertEqual(self.run_export(exporter, now=NOW + minute * 60)["decision"], "reported")
        self.assertEqual(set(selected), {item.instance_id for item in live + ended})

    def test_a_run_in_which_no_first_read_answers_refuses_and_writes_nothing(self):
        with self.assertRaises(ProviderRefusal):
            self.run_live({}, refused=[self.ANSWERS, self.REFUSED])
        self.assertFalse(self.events.exists())
        self.assertFalse(self.metrics.exists())
        self.assertFalse(self.state_file.exists())

    def test_the_record_holds_the_result_of_the_last_console_read(self):
        self.run_live({self.REFUSED: "STEP register\n"})
        self.assertEqual(self.records()[self.REFUSED]["console"], "read")
        self.assertEqual(self.records()[self.ANSWERS]["console"], "empty")
        self.run_live({}, refused=[self.REFUSED], minute=1)
        record = self.records()[self.REFUSED]
        self.assertEqual((record["console"], record["seen"], record["steps"]), ("failed", NOW + 60, ["register"]))
        self.assertEqual(self.records()[self.ANSWERS]["console"], "empty")


class ConsoleReadTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.config = load(write_config(self.root))

    def test_passes_plaintext_through_and_bounds_it_to_its_end(self):
        class Client:
            def __init__(self):
                self.calls = []

            def get_console_output(self, **kwargs):
                self.calls.append(kwargs)
                return {"Output": "x" * MAX_CONSOLE_BYTES + "\nbootstrap exiting rc=7\n"}

        client = Client()
        consoles = Aws(self.config, client=client).console_output(["i-0123456789abcdef0"])
        self.assertEqual(len(consoles["i-0123456789abcdef0"]), MAX_CONSOLE_BYTES)
        self.assertEqual(parse_console(consoles["i-0123456789abcdef0"]).exit_code, 7)
        self.assertEqual(client.calls[0]["InstanceId"], "i-0123456789abcdef0")
        self.assertTrue(client.calls[0]["Latest"])

    def test_aged_out_instance_is_skipped(self):
        class Client:
            def get_console_output(self, **kwargs):
                error = RuntimeError("gone")
                error.response = {"Error": {"Code": "InvalidInstanceID.NotFound"}}
                raise error

        self.assertEqual(Aws(self.config, client=Client()).console_output(["i-0123456789abcdefa"]), {})

    def test_empty_or_non_string_output_is_empty_evidence(self):
        class Client:
            def __init__(self, value):
                self.value = value

            def get_console_output(self, **kwargs):
                return {"Output": self.value}

        for value in ("", None, b"bytes-not-a-string"):
            with self.subTest(value=value):
                self.assertEqual(Aws(self.config, client=Client(value)).console_output(["i-0123456789abcdef9"]), {"i-0123456789abcdef9": ""})


class ConfigHistoryTests(ExportCase):
    """``export`` records each configuration that differs from the last one it recorded."""

    KEPT = {
        "ts",
        "controller.max_instances",
        "controller.min_queue_wait_seconds",
        "budget.allowance",
        "aws.max_spot_price",
        "aws.launch_template_version",
        "aws.instance_types",
        "other_settings_sha256",
    }

    def setUp(self):
        super().setUp()
        self.history = self.state_file.parent / "config-history.ndjson"

    def exporter(self, **overrides):
        config = {"state": {"database": str(self.root / "state" / "state.sqlite3")}} | overrides
        return Exporter(load(write_config(self.root, config=config)), aws=FakeAws(), clock=lambda: NOW)

    def export(self, **overrides):
        return self.run_export(self.exporter(**overrides))

    def records(self):
        return [json.loads(line) for line in self.history.read_text().splitlines()]

    def test_a_record_is_appended_only_when_a_setting_changes(self):
        types = {"instance_types": ["m8g.xlarge", "r8g.xlarge"]}
        self.export(aws=types)
        self.export(aws=types | {"max_spot_price": "0.04"})
        self.assertEqual(len(self.records()), 1)
        self.export(aws=types, controller={"max_instances": 4})
        first, second = self.records()
        self.assertEqual(set(second), self.KEPT)
        self.assertEqual((first["controller.max_instances"], second["controller.max_instances"]), (1, 4))
        self.assertEqual(second["aws.max_spot_price"], "0.040000")
        self.assertEqual(second["aws.instance_types"], types["instance_types"])
        self.assertEqual(first["other_settings_sha256"], second["other_settings_sha256"])

    def test_the_price_preference_is_recorded_only_when_set(self):
        types = {"instance_types": ["m8g.xlarge", "r8g.xlarge"]}
        self.export(aws=types)
        self.export(aws=types | {"prefer_cheaper_by_percent": 0})
        self.export(aws=types | {"prefer_cheaper_by_percent": 5})
        first, second = self.records()
        self.assertEqual(set(second), self.KEPT | {"aws.prefer_cheaper_by_percent"})
        self.assertEqual(second["aws.prefer_cheaper_by_percent"], 5)
        self.assertEqual(first["other_settings_sha256"], second["other_settings_sha256"])

    def test_another_setting_reaches_the_history_as_a_digest_only(self):
        self.export()
        self.export(forgejo={"base_url": "https://other-forge.example", "repository": "other-owner/other-repo"})
        first, second = self.records()
        self.assertEqual(set(second), self.KEPT)
        self.assertNotEqual(first["other_settings_sha256"], second["other_settings_sha256"])
        for value in ("forge.example", "forgejo.example", "other-owner", "owner/repo"):
            self.assertNotIn(value, self.history.read_text())

    def test_only_a_zones_own_template_version_changes_the_digest(self):
        def zones(**own):
            first = {"zone": "eu-central-1a", "subnet_id": "subnet-0123abcd"}
            return [first, {"zone": "eu-central-1b", "subnet_id": "subnet-4567abcd"} | own]

        self.export(aws={"availability_zones": zones()})
        self.export(aws={"availability_zones": zones(), "launch_template_version": 4})
        self.export(aws={"availability_zones": zones(launch_template_version=9), "launch_template_version": 4})
        first, moved, own = self.records()
        self.assertEqual(moved["aws.launch_template_version"], 4)
        self.assertEqual(first["other_settings_sha256"], moved["other_settings_sha256"])
        self.assertNotEqual(moved["other_settings_sha256"], own["other_settings_sha256"])

    def test_an_absent_router_key_keeps_the_digest_of_earlier_releases(self):
        # A new optional key must not record a change that no operator made when the program is updated.
        config = load(write_config(self.root, config={"state": {"database": "/var/lib/ci-burst/state.sqlite3"}}))
        self.assertEqual(
            _config_snapshot(config)["other_settings_sha256"],
            "a6127bcac90175fe872d5c0bca2ebb89851571ce4192bd7e348bad3569c991c3",
        )

    def test_the_router_instance_id_reaches_the_history_as_a_digest_only(self):
        self.export()
        self.export(aws={"router_instance_id": "i-00000000000000abc"})
        first, second = self.records()
        self.assertEqual(set(second), self.KEPT)
        self.assertNotEqual(first["other_settings_sha256"], second["other_settings_sha256"])
        self.assertNotIn("i-00000000000000abc", self.history.read_text())

    def test_the_record_follows_the_state_file_under_its_lock_before_the_first_provider_read(self):
        self.state_file = self.root / "manual" / "observed.json"
        exporter = self.exporter()
        seen = []

        def provider_read():
            descriptor = os.open(self.state_file.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(descriptor)
            seen.append((self.root / "manual" / "config-history.ndjson").exists())

        exporter.aws.on_owned_instances = provider_read
        self.run_export(exporter)
        self.assertEqual(seen, [True])
        self.assertFalse(self.history.exists())

    def test_an_unusable_history_is_noted_and_never_stops_the_run(self):
        target = self.root / "target"
        target.write_text("untouched")
        self.history.parent.mkdir(parents=True)
        for name, create in (
            ("fifo", lambda: os.mkfifo(self.history)),
            ("link", lambda: self.history.symlink_to(target)),
            ("directory", self.history.mkdir),
            ("oversized", lambda: self.history.write_bytes(bytes(export_module.MAX_CONFIG_HISTORY_BYTES + 1))),
        ):
            with self.subTest(name):
                create()
                with contextlib.redirect_stderr(io.StringIO()):
                    result = self.export()
                self.assertEqual(result["decision"], "reported")
                self.assertIn("config_history_failed", result["notes"])
                self.assertTrue(self.metrics.exists())
                if name == "directory":
                    self.history.rmdir()
                else:
                    self.history.unlink()
        self.assertEqual(target.read_text(), "untouched")
        self.assertNotIn("config_history_failed", self.export()["notes"])

    def test_a_half_written_line_does_not_damage_the_next_record(self):
        self.history.parent.mkdir(parents=True)
        self.history.write_text('{"ts": "2027-01-15T08:00:00Z", "control')
        self.assertNotIn("config_history_failed", self.export()["notes"])
        lines = self.history.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(set(json.loads(lines[1])), self.KEPT)

    def test_the_history_keeps_the_newest_whole_records_within_its_bound(self):
        with mock.patch.object(export_module, "MAX_CONFIG_HISTORY_BYTES", 1000):
            for instances in range(1, 7):
                self.export(controller={"max_instances": instances})
        self.assertLessEqual(self.history.stat().st_size, 1000)
        kept = [record["controller.max_instances"] for record in self.records()]
        self.assertGreater(len(kept), 1)
        self.assertEqual(kept, list(range(7 - len(kept), 7)))


class ExportCliTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)

    def test_metrics_file_is_required(self):
        from ci_burst.cli import main

        with mock.patch("sys.stdout"):
            with self.assertRaises(SystemExit) as raised:
                main(["export", "--config", str(write_config(self.root))])
        self.assertEqual(raised.exception.code, 2)

    def test_export_exits_zero_on_a_reported_decision(self):
        from ci_burst.cli import main

        stub = type(
            "StubExporter",
            (),
            {"__init__": lambda self, config: None, "run": lambda self, **kwargs: {"decision": "reported"}},
        )
        buffer = io.StringIO()
        with mock.patch("ci_burst.cli.Exporter", stub), redirect_stdout(buffer):
            code = main(
                [
                    "export",
                    "--config",
                    str(write_config(self.root, config={"state": {"database": str(self.root / "db.sqlite3")}})),
                    "--metrics-file",
                    str(self.root / "ci-burst.prom"),
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buffer.getvalue())["decision"], "reported")

    def test_the_exporter_builds_a_live_adapter_when_none_is_injected(self):
        config = load(write_config(self.root))
        exporter = Exporter(config)
        self.assertIsInstance(exporter.aws, Aws)


class ExportOutputPathTests(unittest.TestCase):
    """Unsafe output paths stop the run before any work."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.database = self.state / "state.sqlite3"
        self.database.write_bytes(b"ledger")
        self.config_path = write_config(self.root, config={"state": {"database": str(self.database)}})

    def run_cli(self, *options):
        from ci_burst.cli import main

        aws = FakeAws(instances=[])
        buffer = io.StringIO()
        with mock.patch("ci_burst.export.Aws", return_value=aws), redirect_stdout(buffer):
            code = main(["export", "--config", str(self.config_path), *options])
        return code, json.loads(buffer.getvalue()), aws

    def tree(self):
        return {str(path): path.read_bytes() if path.is_file() else None for path in self.root.rglob("*")}

    def test_an_output_that_is_an_input_or_a_directory_is_refused_before_any_work(self):
        targets = [self.config_path, self.database, self.state, self.root / "new" / ".."]
        targets += [Path(f"{self.database}{suffix}") for suffix in ("-wal", "-shm", "-journal", ".lock")]
        for number, source in enumerate((self.config_path, self.database)):
            targets += [self.root / f"symbolic-{number}", self.root / f"hard-{number}"]
            targets[-2].symlink_to(source)
            os.link(source, targets[-1])
        # A companion that does not exist yet, by a dangling link and through a linked directory.
        (self.root / "dangling").symlink_to(f"{self.database}-wal")
        (self.root / "linked").symlink_to(self.state)
        targets += [self.root / "dangling", self.root / "linked", self.root / "linked" / f"{self.database.name}-wal"]
        before = self.tree()
        for option in ("--metrics-file", "--events-file", "--state-file"):
            for target in targets:
                with self.subTest(option=option, target=target.name):
                    outputs = {name: str(self.root / "out" / name[2:]) for name in ("--metrics-file", "--events-file", "--state-file")}
                    outputs[option] = str(target)
                    code, result, aws = self.run_cli(*(part for pair in outputs.items() for part in pair))
                    self.assertEqual((code, result["error"]["reason"]), (2, "OUTPUT_REFUSED"))
                    self.assertIn(option, result["error"]["detail"])
                    self.assertEqual(aws.calls, [])
                    self.assertEqual(self.tree(), before)

    def assert_output_conflict(self, first, second, **paths):
        before = self.tree()
        args = []
        for name, path in paths.items():
            args.extend((f"--{name}-file", str(path)))
        code, result, aws = self.run_cli(*args)
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["reason"], "OUTPUT_REFUSED")
        self.assertIn(first, result["error"]["detail"])
        self.assertIn(second, result["error"]["detail"])
        self.assertEqual(aws.calls, [])
        self.assertEqual(self.tree(), before)

    def test_metrics_cannot_replace_the_record(self):
        record = self.root / "record"
        record.write_bytes(b"saved record")
        self.assert_output_conflict(
            "--metrics-file", "--state-file", metrics=record, state=record
        )

    def test_metrics_cannot_replace_the_default_record_before_it_exists(self):
        self.assert_output_conflict(
            "--metrics-file", "--state-file", metrics=default_record_path(self.database)
        )

    def test_relative_events_path_cannot_name_the_metrics_file(self):
        metrics = self.root / "metrics"
        self.assert_output_conflict(
            "--metrics-file",
            "--events-file",
            metrics=metrics,
            events=os.path.relpath(metrics),
        )

    def test_events_cannot_link_to_the_record(self):
        record = self.root / "record"
        record.touch()
        events = self.root / "events"
        events.symlink_to(record)
        self.assert_output_conflict(
            "--events-file",
            "--state-file",
            metrics=self.root / "metrics",
            events=events,
            state=record,
        )

    def test_metrics_cannot_be_a_hard_link_to_the_record(self):
        record = self.root / "record"
        record.touch()
        metrics = self.root / "metrics"
        os.link(record, metrics)
        self.assert_output_conflict(
            "--metrics-file", "--state-file", metrics=metrics, state=record
        )

    def test_an_empty_metrics_path_is_refused(self):
        code, result, aws = self.run_cli("--metrics-file", "")
        self.assertEqual((code, result["error"]["reason"], aws.calls), (2, "OUTPUT_REFUSED", []))

    def test_a_companion_of_a_linked_ledger_is_refused(self):
        real = self.root / "real.sqlite3"
        self.database.rename(real)
        self.database.symlink_to(real)
        for target in (f"{real}-journal", f"{self.database}.lock"):
            with self.subTest(target=target):
                code, result, _ = self.run_cli("--metrics-file", target)
                self.assertEqual((code, result["error"]["reason"]), (2, "OUTPUT_REFUSED"))

    def test_no_output_can_replace_the_configuration_history(self):
        state = self.root / "other" / "observed.json"
        history = state.parent / "config-history.ndjson"
        before = self.tree()
        for option in ("--metrics-file", "--events-file", "--state-file"):
            with self.subTest(option=option):
                outputs = {
                    "--metrics-file": str(self.root / "out" / "metrics"),
                    "--events-file": str(self.root / "out" / "events"),
                    "--state-file": str(state),
                }
                outputs[option] = str(history)
                code, result, aws = self.run_cli(*(part for pair in outputs.items() for part in pair))
                self.assertEqual((code, result["error"]["reason"]), (2, "OUTPUT_REFUSED"))
                self.assertIn(option, result["error"]["detail"])
                self.assertEqual(aws.calls, [])
                self.assertEqual(self.tree(), before)
        linked = self.root / "linked-history"
        linked.symlink_to(history)
        args = {
            "--metrics-file": str(linked),
            "--events-file": str(self.root / "out" / "events"),
            "--state-file": str(state),
        }
        code, result, aws = self.run_cli(*(part for pair in args.items() for part in pair))
        self.assertEqual((code, result["error"]["reason"]), (2, "OUTPUT_REFUSED"))
        self.assertEqual(aws.calls, [])

    def test_a_history_file_that_is_a_hard_link_to_an_input_is_refused(self):
        history = self.root / "other" / "config-history.ndjson"
        history.parent.mkdir()
        for target in (self.config_path, self.database):
            with self.subTest(target=target):
                history.hardlink_to(target)
                before = target.read_bytes()
                code, result, aws = self.run_cli(
                    "--metrics-file", str(self.root / "metrics"), "--state-file", str(history.with_name("observed.json"))
                )
                self.assertEqual((code, result["error"]["reason"], aws.calls), (2, "OUTPUT_REFUSED", []))
                self.assertEqual(target.read_bytes(), before)
                history.unlink()

    def test_the_default_paths_and_the_directory_of_the_ledger_are_accepted(self):
        for metrics in (self.state / "export" / "ci-burst.prom", self.state / "ci-burst.prom"):
            for attempt in ("new files", "existing files"):
                with self.subTest(metrics=metrics, attempt=attempt):
                    code, result, _ = self.run_cli("--metrics-file", str(metrics))
                    self.assertEqual((code, result["decision"]), (0, "reported"))


class RouterMetricTests(ExportCase):
    """The textfile says whether the configured router runs, and nothing when that is not known."""

    ROUTER = "i-00000000000000abc"
    WORKER = "i-0123456789abcdef0"

    def export(self, found=(), error=None, router=ROUTER):
        exporter = self.build([instance(self.WORKER)], {self.WORKER: CLEAN_BOOT})
        aws = {} if router is None else {"router_instance_id": router}
        state = {"database": str(self.root / "state" / "state.sqlite3")}
        exporter.config = load(write_config(self.root, config={"state": state, "aws": aws}))
        exporter.aws.instances = mock.Mock(return_value=list(found), side_effect=error)
        result = self.run_export(exporter)
        text = self.metrics.read_text()
        # The other series and the events stay in every case, and the id is in no output.
        self.assertIn('ci_burst_worker_registered_total{deployment="test-deployment"} 1\n', text)
        outputs = [json.dumps(result), json.dumps(build(exporter.config, NOW))]
        outputs += [path.read_text() for path in (self.metrics, self.events, self.state_file)]
        self.assertNotIn(self.ROUTER, "".join(outputs))
        return exporter, result, text

    def assert_value(self, value, found):
        exporter, result, text = self.export(found)
        self.assertIn(f'ci_burst_router_running{{deployment="test-deployment"}} {value}\n', text)
        self.assertNotIn("router_state_omitted", result["notes"])
        exporter.aws.instances.assert_called_once_with([self.ROUTER])

    def assert_omitted(self, **answer):
        _, result, text = self.export(**answer)
        self.assertNotIn("ci_burst_router_running", text)
        self.assertEqual(result["notes"].count("router_state_omitted"), 1)

    def test_a_running_router_is_one(self):
        self.assert_value(1, [instance(self.ROUTER)])

    def test_every_other_state_is_zero(self):
        for state in ("pending", "shutting-down", "terminated", "stopping", "stopped"):
            with self.subTest(state):
                self.assert_value(0, [instance(self.ROUTER, state=state)])

    def test_an_id_that_the_provider_does_not_know_is_zero(self):
        self.assert_value(0, [])

    def test_a_failed_read_omits_only_the_router_series(self):
        for error in (ProviderRefusal("AWS_UNCERTAIN", "Throttling", uncertain=True), AttributeError("synthetic")):
            with self.subTest(type(error).__name__):
                self.assert_omitted(error=error)

    def test_an_answer_that_cannot_be_trusted_omits_only_the_router_series(self):
        router = instance(self.ROUTER)
        for name, found in (
            ("unknown state", [instance(self.ROUTER, state="unknown")]),
            ("state that is no text", [instance(self.ROUTER, state=["running"])]),
            ("another instance", [instance(self.WORKER)]),
            ("two instances", [router, router]),
        ):
            with self.subTest(name):
                self.assert_omitted(found=found)

    def test_without_the_key_there_is_no_provider_call_and_no_series(self):
        exporter, result, text = self.export(router=None)
        exporter.aws.instances.assert_not_called()
        self.assertNotIn("ci_burst_router_running", text)
        self.assertNotIn("router_state_omitted", result["notes"])

    def test_a_slow_router_read_uses_the_time_of_the_first_reads(self):
        # The start timeout of the unit covers the whole run, so this read must not add to its longest time.
        exporter = self.build([instance(self.WORKER)], {self.WORKER: CLEAN_BOOT})
        exporter.config = load(write_config(self.root, config={"aws": {"router_instance_id": self.ROUTER}}))
        elapsed = [0.0]
        exporter.monotonic = lambda: elapsed[0]
        exporter.aws.instances_by_id = {self.ROUTER: instance(self.ROUTER)}
        exporter.aws.on_instances = lambda: elapsed.__setitem__(0, 120.0)
        result = self.run_export(exporter)
        self.assertEqual(self.console_read_calls(exporter), [])
        self.assertIn("console_read_deferred", result["notes"])
        self.assertIn('ci_burst_router_running{deployment="test-deployment"} 1\n', self.metrics.read_text())


class ApplyPassMetricTests(ExportCase):
    """The textfile carries the record of the last finished ``apply`` pass, in fixed codes."""

    def write_ledger(self, **record):
        from ci_burst.ledger import Ledger

        path = self.root / "state" / "state.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        ledger = Ledger(path, clock=lambda: NOW).connect()
        if record:
            ledger.record_apply_pass(**{"unmet_demand": None} | record)
        ledger.close()
        return path

    def export(self):
        exporter = self.build([instance("i-0123456789abcdef0")], {"i-0123456789abcdef0": CLEAN_BOOT})
        result = self.run_export(exporter)
        return result, self.metrics.read_text()

    def assert_published(self, text, decision, reason):
        labels = f'deployment="test-deployment",decision="{decision}",reason="{reason}"'
        self.assertIn(f"ci_burst_apply_last_decision{{{labels}}} 1\n", text)

    def assert_absent(self, result, text):
        self.assertNotIn("ci_burst_apply_", text)
        self.assertIn("apply_pass_omitted", result["notes"])
        self.assertNotIn("ledger_omitted", result["notes"])
        self.assertIn("ci_burst_spend_micros", text)

    def test_the_last_pass_is_published(self):
        self.write_ledger(finished_at=NOW - 7200, decision="refused", reason="template_unusable")
        result, text = self.export()
        labels = 'deployment="test-deployment"'
        self.assertIn(f"ci_burst_apply_last_pass_timestamp_seconds{{{labels}}} {int(NOW - 7200)}\n", text)
        self.assert_published(text, "refused", "template_unusable")
        self.assertEqual(result["apply_pass"]["reason"], "template_unusable")

    def test_a_pass_without_a_reason_says_none(self):
        self.write_ledger(finished_at=NOW, decision="launched", reason=None)
        text = self.export()[1]
        self.assert_published(text, "launched", "none")
        self.assertNotIn("ci_burst_apply_unmet_demand", text)

    def test_the_unmet_demand_is_published(self):
        self.write_ledger(finished_at=NOW, decision="launched", reason=None, unmet_demand=2)
        self.assertIn('ci_burst_apply_unmet_demand{deployment="test-deployment"} 2\n', self.export()[1])

    def test_an_unreadable_record_keeps_the_other_ledger_series(self):
        connection = sqlite3.connect(self.write_ledger())
        connection.executescript(
            "CREATE TABLE apply_pass (id INTEGER);"
            f"INSERT INTO fleet_observations VALUES ({NOW}, 'forgejo-17.0.1-runners', 1, 1, 0);"
        )
        connection.close()
        result, text = self.export()
        self.assert_absent(result, text)
        self.assertIn("ci_burst_fleet_active_registrations", text)

    def test_codes_outside_the_fixed_lists_become_other(self):
        self.write_ledger(finished_at=NOW, decision="free text", reason="brand_new_code i-0123456789abcdef0")
        result, text = self.export()
        self.assert_published(text, "other", "other")
        self.assertNotIn("free text", text + json.dumps(result))
        self.assertNotIn("brand_new_code", text + json.dumps(result))

    def test_a_ledger_without_a_record_exports_the_other_series(self):
        self.write_ledger()
        self.assert_absent(*self.export())


class WatchedTypeMetricTests(ExportCase):
    """The textfile compares watched types with listed ones, and says nothing about what it does not know."""

    WORKER = "i-0123456789abcdef0"
    ZONE = "eu-central-1a"
    TYPES = {"instance_types": ["m8g.xlarge", "m7g.xlarge"], "watch_instance_types": ["m6g.xlarge", "r8g.xlarge"]}

    def quote(self, instance_type, micros, observed_at=NOW):
        return SpotQuote(micros, NOW - 3600, "", instance_type, self.ZONE, observed_at)

    def export(self, quotes=(), error=None, types=None):
        exporter = self.build([instance(self.WORKER)], {self.WORKER: CLEAN_BOOT})
        state = {"database": str(self.root / "state" / "state.sqlite3")}
        aws = self.TYPES if types is None else types
        exporter.config = load(write_config(self.root, config={"state": state, "aws": aws}))
        exporter.aws.spot_quotes = mock.Mock(return_value=list(quotes), side_effect=error)
        summaries = []
        read = exporter._read_prices
        exporter._read_prices = lambda summary, started: (summaries.append(summary), read(summary, started))
        result = self.run_export(exporter)
        text = self.metrics.read_text()
        self.assertIn('ci_burst_worker_registered_total{deployment="test-deployment"} 1\n', text)
        return exporter, summaries[0], result, text

    def available(self, instance_type, value):
        return f'ci_burst_cheaper_type_available{{deployment="test-deployment",instance_type="{instance_type}"}} {value}\n'

    def test_exactly_the_percentage_is_cheaper_and_less_is_not(self):
        exporter, summary, _, text = self.export([
            self.quote("m8g.xlarge", 21_000), self.quote("m7g.xlarge", 20_000),
            self.quote("m6g.xlarge", 19_000), self.quote("r8g.xlarge", 19_001),
        ])
        self.assertIn(self.available("m6g.xlarge", 1), text)
        self.assertIn(self.available("r8g.xlarge", 0), text)
        for name, use, micros in (("m7g.xlarge", "listed", 20_000), ("m6g.xlarge", "watched", 19_000)):
            self.assertIn(
                f'ci_burst_spot_price_micros{{deployment="test-deployment",instance_type="{name}",'
                f'availability_zone="{self.ZONE}",use="{use}"}} {micros}\n', text,
            )
        self.assertEqual(
            summary.cheaper_types,
            [{"instance_type": "m6g.xlarge", "price_micros": 19_000, "reference_price_micros": 20_000}],
        )
        exporter.aws.spot_quotes.assert_called_once_with(
            ("m8g.xlarge", "m7g.xlarge", "m6g.xlarge", "r8g.xlarge"), [self.ZONE], deadline=mock.ANY
        )

    def test_a_missing_or_stale_price_gives_no_sample(self):
        _, _, _, text = self.export([
            self.quote("m8g.xlarge", 20_000), self.quote("m7g.xlarge", 20_000),
            self.quote("r8g.xlarge", 1_000, observed_at=NOW - 901),
        ])
        self.assertIn('instance_type="m8g.xlarge"', text)
        self.assertNotIn("m6g.xlarge", text)
        self.assertNotIn("r8g.xlarge", text)
        self.assertNotIn("ci_burst_cheaper_type_available", text)

    def test_without_every_listed_price_there_is_no_comparison(self):
        _, summary, _, text = self.export([self.quote("m8g.xlarge", 20_000), self.quote("m6g.xlarge", 1_000)])
        self.assertIn('use="watched"} 1000\n', text)
        self.assertNotIn("ci_burst_cheaper_type_available", text)
        self.assertIsNone(summary.cheaper_types)

    def test_a_failed_read_omits_only_the_price_series(self):
        for error in (ProviderRefusal("AWS_UNCERTAIN", "Throttling", uncertain=True), AttributeError("synthetic")):
            with self.subTest(type(error).__name__):
                _, _, result, text = self.export(error=error)
                self.assertNotIn("ci_burst_spot_price_micros", text)
                self.assertNotIn("ci_burst_cheaper_type_available", text)
                self.assertIn("ci_burst_pause_active", text)
                self.assertEqual(result["notes"].count("spot_prices_omitted"), 1)

    def test_the_prices_are_read_after_the_consoles_in_the_time_that_is_left(self):
        exporter = self.build([instance(self.WORKER)], {self.WORKER: CLEAN_BOOT})
        state = {"database": str(self.root / "state" / "state.sqlite3")}
        exporter.config = load(write_config(self.root, config={"state": state, "aws": self.TYPES}))
        order, elapsed = [], [0.0]
        exporter.monotonic = lambda: elapsed[0]
        console = exporter.aws.console_output

        def slow_console(identifiers):
            order.append("console")
            elapsed[0] += 100
            return console(identifiers)

        def prices(*_, deadline):
            order.append(deadline - NOW)
            return []

        exporter.aws.console_output, exporter.aws.spot_quotes = slow_console, prices
        self.run_export(exporter)
        self.assertEqual(order[:2], ["console", 20])

    def test_without_a_watch_list_there_is_no_call_and_no_series(self):
        exporter, _, result, text = self.export(types={"instance_types": ["m8g.xlarge"]})
        exporter.aws.spot_quotes.assert_not_called()
        self.assertNotIn("ci_burst_spot_price_micros", text)
        self.assertNotIn("ci_burst_cheaper_type_available", text)
        self.assertNotIn("spot_prices_omitted", result["notes"])


if __name__ == "__main__":
    unittest.main()
