"""Contract test for the operator-owned runner bootstrap.

``deploy/runner/bootstrap.sh`` is the launch template's user data. The publish
command replaces two placeholders, the forge URL and the labels, and no other
byte. ``docs/runner-setup.md`` references the file instead of carrying a second copy. These
checks read the committed files, so they need no AWS account, no Forgejo
instance and no runner binary.

They pin the properties a later edit could silently remove: the advertised
label set in the runner's ``name:executor`` form, the one-job lifecycle that
makes the ephemeral worker disposable, the bounded claim window that ends an
idle worker, the two umasks (077 for the registration token, 0022 for the job),
the process status preserved through cleanup, and the exact repository bytes of
the declared publication - the pending version while one is owed, otherwise the
published one. A change to this file is a new launch-template version and a
configuration change, never an in-place edit.
"""

import hashlib
import os
import re
import select
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = ROOT / "deploy" / "runner" / "bootstrap.sh"
SETUP_GUIDE = ROOT / "docs" / "runner-setup.md"
DEPLOYMENT_DOC = ROOT / "docs" / "deployment.md"

#: What the file holds in place of ``forgejo.base_url``.
FORGE_URL_PLACEHOLDER = "${FORGEJO_BASE_URL:?}"
#: What the file holds in place of the items of ``worker.labels``, joined with commas.
LABELS_PLACEHOLDER = "${WORKER_LABELS:?}"
#: The labels of the recorded deployment, in the order of its ``worker.labels``.
RECORDED_LABELS = "cloud-ci:host,aws:host,strong-ci:host,linux-arm64:host"

#: sha256 of the repository file for ``ci-burst-runner`` version 15. The
#: deployment TOML's ``launch_template_version`` sets that version. Update only
#: together with a published template version and that setting, or when the filled
#: user data stays the same. The labels became a placeholder after version 15 was
#: published, so this digest changed and the version did not. The user data of
#: that version, with the forge URL and the labels of the deployment filled in,
#: has the sha256
#: 9b0578e0227b6fadecbfbf5496a510bc482008a3ee694e73cfa435ce3eb7e438.
PUBLISHED_TEMPLATE_VERSION = 15
PUBLISHED_FILE_SHA256 = (
    "edd7ca7c50940cf4f97cc463341d0e55a5bb01522f53ef9fe5cc1fd25f8d576f"
)

#: The publication a change prepares but does not perform. While a pending
#: publication exists the repository file must match it, so the pin is not
#: weakened. Publication is the operator step: publish the file, with the forge
#: URL and the labels filled in, as a new launch-template version, update the deployment TOML's
#: ``launch_template_version``, then flip these constants in a follow-up change
#: (published becomes the pending pair and both PENDING values become ``None``).
#: The pending version only has to be greater than the published one: a version
#: that changes only the image and a version that a later one supersedes each
#: consume a number. Only one publication may be outstanding at a time, so each
#: later bootstrap change joins the pending one.
PENDING_TEMPLATE_VERSION = None
PENDING_FILE_SHA256 = None


def _end_one_job_snippet():
    """The shipped signal helper, for an execution test."""
    lines = BOOTSTRAP.read_text(encoding="utf-8").splitlines()
    start = next(
        index for index, line in enumerate(lines) if line.startswith("end_one_job() {")
    )
    end = next(index for index, line in enumerate(lines) if index > start and line == "}")
    return "\n".join(lines[start : end + 1])


def _capture_snippet():
    """The shipped registration-id block, for an execution test."""
    lines = BOOTSTRAP.read_text(encoding="utf-8").splitlines()
    start = next(
        index
        for index, line in enumerate(lines)
        if line.startswith("RUNNER_FILE=/var/lib/forgejo-runner/.runner")
    )
    fallback = next(
        index
        for index, line in enumerate(lines)
        if index > start and line.strip() == "RUNNER_UUID=unknown"
    )
    end = next(
        index for index, line in enumerate(lines) if index > fallback and line.strip() == "fi"
    )
    return "\n".join(lines[start : end + 1])


def _ptrace_snippet():
    """The shipped ptrace-limit block, for an execution test."""
    lines = BOOTSTRAP.read_text(encoding="utf-8").splitlines()
    start = next(index for index, line in enumerate(lines) if line == "PTRACE_LIMITED=no")
    end = next(index for index, line in enumerate(lines) if index > start and line == "esac")
    return "\n".join(lines[start : end + 1])


#: The poll invocation as the bootstrap writes it. A comment in the script must
#: not repeat this text, so a line search finds the command and nothing else.
ONE_JOB_INVOCATION = "/usr/local/bin/forgejo-runner one-job -c /etc/forgejo-runner/config.yml"


def _function_snippet(name):
    """A shipped shell function, for an execution test."""
    lines = BOOTSTRAP.read_text(encoding="utf-8").splitlines()
    start = next(
        index for index, line in enumerate(lines) if line.startswith(f"{name}() {{")
    )
    end = next(index for index, line in enumerate(lines) if index > start and line == "}")
    return "\n".join(lines[start : end + 1])


def _literal_line(name):
    """The one published assignment line of a literal such as ``NO_TASK_STATUS``."""
    found = [
        line
        for line in BOOTSTRAP.read_text(encoding="utf-8").splitlines()
        if line.startswith(f"{name}=")
    ]
    if len(found) != 1:
        raise AssertionError(f"the bootstrap must assign {name} exactly once, found {found!r}")
    return found[0]


def _literal_value(name):
    """The unquoted value of a published literal."""
    return shlex.split(_literal_line(name))[0].partition("=")[2]


class RunnerBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.script = BOOTSTRAP.read_text(encoding="utf-8")
        self.lines = self.script.splitlines()

    def _line_index(self, needle):
        for index, line in enumerate(self.lines):
            if needle in line:
                return index
        self.fail(f"the bootstrap must contain {needle!r}")

    def _expected_publication(self):
        """Return ``(version, sha256)`` for the state the file must be in.

        Exactly one publication is authoritative: the pending pair while a
        pending publication exists, and the published pair otherwise. Half a
        state, a pending version that is not later than the published one, or
        two equal digests are contradictory and fail rather than silently widen
        acceptance. The pending version need not be the next number: a version
        that changes only the image and a version that a later one supersedes
        each consume a number too.
        """
        pending_version = PENDING_TEMPLATE_VERSION
        pending_sha256 = PENDING_FILE_SHA256
        if (pending_version is None) != (pending_sha256 is None):
            self.fail(
                "incomplete pending publication state: set PENDING_TEMPLATE_VERSION "
                "and PENDING_FILE_SHA256 together, or neither"
            )
        if pending_version is not None:
            if not isinstance(PUBLISHED_TEMPLATE_VERSION, int) or PUBLISHED_FILE_SHA256 is None:
                self.fail("a pending publication requires the published version it follows")
            if not isinstance(pending_version, int) or pending_version <= PUBLISHED_TEMPLATE_VERSION:
                self.fail(
                    "the pending publication must be a later version than "
                    f"{PUBLISHED_TEMPLATE_VERSION}, not {pending_version!r}"
                )
            if pending_sha256 == PUBLISHED_FILE_SHA256:
                self.fail(
                    "contradictory publication state: the pending digest equals the "
                    "published digest, so no publication is owed"
                )
            return pending_version, pending_sha256
        if not isinstance(PUBLISHED_TEMPLATE_VERSION, int) or PUBLISHED_FILE_SHA256 is None:
            self.fail(
                "no publication state: set PUBLISHED_TEMPLATE_VERSION and "
                "PUBLISHED_FILE_SHA256, or a pending pair"
            )
        return PUBLISHED_TEMPLATE_VERSION, PUBLISHED_FILE_SHA256

    def test_bootstrap_bytes_match_the_declared_publication_state(self):
        # The defect this replaces: the repository file was an unpublished
        # example while workers booted hand-patched user data, so a merged
        # bootstrap change reached no worker and nothing reported the gap.
        version, digest = self._expected_publication()
        self.assertEqual(
            hashlib.sha256(BOOTSTRAP.read_bytes()).hexdigest(),
            digest,
            f"the committed bootstrap must be the source of launch-template version {version}. "
            "Publish the next launch-template version, update the deployment TOML's "
            "launch_template_version, then flip PUBLISHED_TEMPLATE_VERSION and PUBLISHED_FILE_SHA256 and "
            "clear the PENDING constants in a follow-up change",
        )

    def test_publication_state_refuses_absent_and_contradictory_states(self):
        # Each state is complete, so the cases do not depend on whether a
        # publication is pending today.
        stand_in = "0" * 64
        states = {
            "half a pending pair": {
                "PENDING_TEMPLATE_VERSION": None,
                "PENDING_FILE_SHA256": stand_in,
            },
            "pending version equals the published one": {
                "PENDING_TEMPLATE_VERSION": PUBLISHED_TEMPLATE_VERSION,
                "PENDING_FILE_SHA256": stand_in,
            },
            "pending version is earlier than the published one": {
                "PENDING_TEMPLATE_VERSION": PUBLISHED_TEMPLATE_VERSION - 1,
                "PENDING_FILE_SHA256": stand_in,
            },
            "pending digest equals published": {
                "PENDING_TEMPLATE_VERSION": PUBLISHED_TEMPLATE_VERSION + 1,
                "PENDING_FILE_SHA256": PUBLISHED_FILE_SHA256,
            },
            "no publication state": {
                "PENDING_TEMPLATE_VERSION": None,
                "PENDING_FILE_SHA256": None,
                "PUBLISHED_FILE_SHA256": None,
            },
        }
        for name, values in states.items():
            with self.subTest(state=name):
                with mock.patch.multiple(__name__, **values):
                    with self.assertRaises(AssertionError):
                        self._expected_publication()

    def test_the_pending_version_may_skip_numbers_that_other_versions_consumed(self):
        # A version that changes only the image and a version that a later one
        # supersedes each take a number, so the pending version only has to be
        # later than the published one. The digest is a stand-in, so the case does
        # not depend on which publication is pending today.
        stand_in = "0" * 64
        for gap in (1, 2, 5):
            with self.subTest(gap=gap):
                pending = {
                    "PENDING_TEMPLATE_VERSION": PUBLISHED_TEMPLATE_VERSION + gap,
                    "PENDING_FILE_SHA256": stand_in,
                }
                with mock.patch.multiple(__name__, **pending):
                    self.assertEqual(
                        self._expected_publication(),
                        (PUBLISHED_TEMPLATE_VERSION + gap, stand_in),
                    )

    def test_filling_in_the_recorded_labels_keeps_the_published_user_data(self):
        # The digest is that of the file when it still held these labels as text.
        # Equal bytes mean that version 15 stays valid without a new publication.
        # The next change of the bootstrap needs a new version: remove this test then.
        filled = self.script.replace(LABELS_PLACEHOLDER, RECORDED_LABELS)
        self.assertEqual(
            hashlib.sha256(filled.encode()).hexdigest(),
            "afd8c140947b2f6987209004610bd15e732cf220cb3db9fa249bcec8ffde49b8",
        )

    def test_the_configuration_example_lists_the_recorded_labels(self):
        # The walkthrough shows the labels of the recorded deployment, each with the
        # executor that the runner needs.
        advertised = RECORDED_LABELS.split(",")
        for label in advertised:
            with self.subTest(label=label):
                self.assertRegex(label, r"^[a-z0-9][a-z0-9-]*:host$")
        walkthrough = DEPLOYMENT_DOC.read_text(encoding="utf-8").splitlines()
        self.assertIn("[worker]", walkthrough, "the walkthrough must show the [worker] table")
        start = walkthrough.index("[worker]")
        documented = None
        for line in walkthrough[start + 1 :]:
            if line.startswith("["):
                break
            match = re.match(r"^labels = \[([^\]]*)\]$", line)
            if match:
                documented = [item.strip().strip('"') for item in match.group(1).split(",")]
                break
        self.assertIsNotNone(documented, "the [worker] table must set labels")
        self.assertEqual(documented, advertised)

    def test_registers_one_ephemeral_runner_without_a_prompt(self):
        self.assertEqual(self.script.count("forgejo-runner register --no-interactive"), 1)
        ephemeral = re.findall(r"^\s*--ephemeral$", self.script, re.MULTILINE)
        self.assertEqual(len(ephemeral), 1, ephemeral)

    def test_polls_the_queue_instead_of_blocking_in_the_runner_wait_mode(self):
        # The runner's wait option blocks until a task arrives, so an idle worker
        # would sit there for its whole lifetime. One poll per pass of the claim
        # loop returns at once when no task is queued.
        self.assertEqual(self.script.count(ONE_JOB_INVOCATION), 1)
        self.assertEqual(self.script.count("forgejo-runner one-job"), 1)
        self.assertNotIn("--wait", self.script)
        self.assertNotIn("forgejo-runner daemon", self.script)
        self.assertEqual(self.script.count("run_poll 9>&- 2>&1"), 1)

    def test_keeps_the_job_timeout_and_the_lifetime_literals(self):
        # The claim window ends an idle worker. It does not move the bounds of a
        # job that a poll receives.
        self.assertEqual(
            self.script.count(
                "systemd-run --on-active=3600 --unit=runner-lifetime /sbin/shutdown -h now"
            ),
            1,
        )
        self.assertIn("trap on_exit EXIT", self.script)
        self.assertIn("shutdown -h now", self.script)
        # The job timeout covers the poll itself, not the pause between polls.
        poll = _function_snippet("run_poll")
        self.assertIn("timeout --signal=TERM --kill-after=60 ", poll)
        self.assertIn(ONE_JOB_INVOCATION, poll)

    def test_the_claim_window_and_the_no_task_signature_are_published_literals(self):
        # Single literals beside the lifetime literal: not configuration, not a
        # tag and not controller input, so no parameter default and no second
        # assignment can move them.
        literals = {
            "JOB_END_UPTIME_SECONDS": "3480",
            "CLAIM_WINDOW_SECONDS": "300",
            "POLL_INTERVAL_SECONDS": "10",
            "NO_TASK_STATUS": "2",
            "NO_TASK_MESSAGE": "'Error: no task received'",
        }
        lifetime = self._line_index("systemd-run --on-active=3600")
        remount = self._line_index("mount -o remount")
        for name, value in literals.items():
            with self.subTest(literal=name):
                assignments = [
                    index for index, line in enumerate(self.lines) if line.startswith(f"{name}=")
                ]
                self.assertEqual(len(assignments), 1, assignments)
                self.assertEqual(self.lines[assignments[0]], f"{name}={value}")
                self.assertLess(lifetime, assignments[0])
                self.assertLess(assignments[0], remount)
                self.assertNotIn("${" + name, self.script)
        # The capture bound is a literal too, large enough for an empty poll's whole
        # output and small enough to keep in a shell variable and a tmpfs file.
        self.assertRegex(_literal_line("CAPTURE_LIMIT_BYTES"), r"^CAPTURE_LIMIT_BYTES=[1-9][0-9]*$")
        self.assertGreaterEqual(int(_literal_value("CAPTURE_LIMIT_BYTES")), 4096)
        self.assertLessEqual(int(_literal_value("CAPTURE_LIMIT_BYTES")), 1024 * 1024)

    def test_the_documented_no_task_status_is_from_2_to_123(self):
        # The runner of a claimed job can also end with 0, 1, 124 or a status of
        # 128 or more, so a no-task status in those ranges would let a job end
        # the loop by its status alone. The check is the guard in the script too.
        status = int(_literal_value("NO_TASK_STATUS"))
        self.assertGreaterEqual(status, 2)
        self.assertLessEqual(status, 123)
        guard = _function_snippet("poll_is_empty")
        self.assertIn('[ "$status" -ge 2 ] && [ "$status" -le 123 ]', guard)
        self.assertIn('[ "$status" = "$NO_TASK_STATUS" ]', guard)

    def test_the_claim_window_starts_when_register_returns(self):
        register = self._line_index("forgejo-runner register --no-interactive")
        ephemeral = next(
            index
            for index, line in enumerate(self.lines)
            if index > register and line.strip() == "--ephemeral"
        )
        deadline = self._line_index("CLAIM_DEADLINE=")
        self.assertEqual(self.script.count("CLAIM_DEADLINE="), 1)
        self.assertEqual(deadline, ephemeral + 1)
        self.assertEqual(
            self.lines[deadline], "CLAIM_DEADLINE=$(( $(date +%s) + CLAIM_WINDOW_SECONDS ))"
        )
        self.assertLess(deadline, self._line_index('echo "STEP register '))

    def test_the_capture_is_a_bounded_private_root_file_outside_the_runner_directory(self):
        creation = [line for line in self.lines if "mktemp /run/runner-capture." in line]
        self.assertEqual(
            creation, ['CAPTURE=$(mktemp /run/runner-capture.XXXXXX) || CAPTURE=""']
        )
        # Created before the first poll starts, by the bootstrap itself (root),
        # never by the job account and never under its directory.
        self.assertLess(
            self._line_index("mktemp /run/runner-capture."), self._line_index("run_poll 9>&- 2>&1")
        )
        self.assertNotIn("/var/lib/forgejo-runner/runner-capture", self.script)
        # A second, bounded copy: tee keeps draining after head reaches the bound,
        # so the runner is neither stopped nor blocked by the capture.
        self.assertIn("| tee -pa /dev/fd/9", self.script)
        self.assertIn('| head -c "$((CAPTURE_LIMIT_BYTES + 1))" > "${CAPTURE:-/dev/null}"', self.script)
        # Removed with the other cleanup, before the shutdown.
        on_exit = _function_snippet("on_exit")
        self.assertLess(on_exit.index("cleanup_token"), on_exit.index("cleanup_capture"))
        self.assertLess(on_exit.index("cleanup_capture"), on_exit.index("shutdown -h now"))
        self.assertLess(self._line_index('CAPTURE=""'), self._line_index("trap on_exit EXIT"))

    def test_the_claim_timeout_marker_is_printed_by_one_path_only(self):
        self.assertEqual(self.script.count("STEP claim-timeout"), 1)
        self.assertEqual(self.script.count("STEP job"), 1)
        body = _function_snippet("claim_timeout")
        self.assertIn('echo "STEP claim-timeout ', body)
        # No job attempt happened, so neither the job step nor a one-job marker.
        self.assertNotIn("STEP job", body)
        self.assertNotIn("bootstrap one-job", body)
        # A plain exit 0 through the EXIT trap. The function never returns, so the
        # code after the loop cannot be reached.
        self.assertEqual(body.splitlines()[-2].strip(), "exit 0")
        # The job path reaches its marker only after the loop has ended.
        loop_end = max(index for index, line in enumerate(self.lines) if line == "done")
        self.assertLess(loop_end, self._line_index('echo "STEP job '))

    def test_the_registration_file_is_removed_by_one_guarded_command(self):
        # The runner account owns that directory, so job code can make the removal
        # fail. The exit trap owns the one call, so no path after registration can
        # miss it, and the guard keeps it from stopping the trap before shutdown.
        removal = _function_snippet("remove_registration")
        self.assertIn(
            'rm -f /var/lib/forgejo-runner/.runner || echo "WARNING: runner registration file not removed"',
            removal,
        )
        self.assertEqual(self.script.count("remove_registration\n"), 1)
        self.assertIn("  remove_registration\n", _function_snippet("on_exit"))
        self.assertLess(
            self._line_index("remove_registration() {"), self._line_index("trap on_exit EXIT")
        )

    def test_preserves_the_one_job_process_status_instead_of_discarding_it(self):
        # `|| true` made the EXIT trap report rc=0 for a failed or timed-out
        # runner process, so the console evidence contradicted the lifecycle.
        tail = self.script[self.script.index("JOB_RC=0") :]
        self.assertNotIn("|| true", tail)
        self.assertNotIn("|| true", self.script[self.script.index(ONE_JOB_INVOCATION) :])
        self.assertIn("JOB_RC=0", self.script)
        self.assertEqual(self.script.count("JOB_RC=0"), 1)
        # The poll's own pipeline slot supplies the status, so `set -e` does not
        # abort before the marker and cleanup below it, and a stage that only
        # copies output cannot replace the runner's result.
        invocation = self._line_index(ONE_JOB_INVOCATION)
        poll = self._line_index("run_poll 9>&- 2>&1")
        capture_status = self._line_index('|| POLL_STATUSES=("${PIPESTATUS[@]}")')
        job_status = self._line_index("JOB_RC=${POLL_STATUSES[0]:-1}")
        self.assertLess(self._line_index("JOB_RC=0"), invocation)
        self.assertLess(invocation, poll)
        self.assertLess(poll, capture_status)
        self.assertLess(capture_status, job_status)
        for marker in (
            '"bootstrap one-job completed rc=0"',
            '"bootstrap one-job failed rc=$JOB_RC"',
            '"bootstrap one-job timeout rc=$JOB_RC"',
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, self.script)
        self.assertIn('case "$JOB_RC" in', self.script)
        # Cleanup and the shutdown trap stay unconditional on every path.
        for needle in (
            "trap on_exit EXIT",
            "cleanup_token",
            "sync",
            "shutdown -h now",
            'exit "$JOB_RC"',
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.script)
        self.assertEqual(self.lines[-1], 'exit "$JOB_RC"')
        self.assertLess(self._line_index("trap on_exit EXIT"), self._line_index(ONE_JOB_INVOCATION))
        self.assertLess(tail.index(ONE_JOB_INVOCATION), tail.index("exit \"$JOB_RC\""))

    def test_runs_the_job_with_the_fleets_umask(self):
        # The script needs 077 for the registration token, but the job must see
        # the modes the persistent fleet produces (systemd UMask=0022). Without
        # this, a mode-sensitive test passes on the fleet and fails on cloud
        # capacity, and the failure looks like a diff defect.
        lowered = [line for line in self.lines if line.strip() == "umask 0022"]
        self.assertEqual(len(lowered), 1, lowered)
        self.assertIn("umask 077", self.script)
        position = self._line_index("umask 0022")
        self.assertGreater(position, self._line_index("umask 077"))
        self.assertLess(position, self._line_index(ONE_JOB_INVOCATION))
        self.assertGreater(position, self._line_index("forgejo-runner register"))

    def test_reads_the_registration_token_from_ssm_and_removes_it(self):
        self.assertIn("PARAM=/ci-burst/runner/registration-token", self.script)
        self.assertIn("aws ssm get-parameter", self.script)
        self.assertIn("--with-decryption", self.script)
        self.assertIn('chmod 600 "$TOKEN_FILE"', self.script)
        calls = re.findall(r"^\s*cleanup_token$", self.script, re.MULTILINE)
        self.assertEqual(len(calls), 2, calls)
        self.assertIn('shred -u "$TOKEN_FILE"', self.script)

    def test_the_user_data_stays_under_the_ec2_limit(self):
        self.assertLess(len(self.script.replace(LABELS_PLACEHOLDER, RECORDED_LABELS)), 16384)

    def test_the_exporter_reads_every_step_line_with_its_uptime(self):
        from ci_burst.export import STEP_NAMES, parse_console

        echoed = re.findall(r'echo "(STEP [^"]*)"', self.script)
        self.assertEqual(len(echoed), len(STEP_NAMES))
        for line in echoed:
            self.assertTrue(line.endswith(" up=$(uptime_seconds)s"), line)
        console = "\n".join(line.replace("$(uptime_seconds)", "42") for line in echoed)
        self.assertEqual(set(parse_console(console).steps), STEP_NAMES)

    def test_the_ptrace_limit_is_decided_once_before_the_first_poll(self):
        # Job code runs as the account that runs the runner. It can forge an empty
        # poll only while it can attach to the runner, so the limit has to stand
        # before the first poll, and one block must be the only place that says
        # whether it does.
        start = self.lines.index("PTRACE_LIMITED=no")
        self.assertEqual(self.lines.count("PTRACE_LIMITED=no"), 1)
        self.assertLess(self._line_index('echo "STEP register '), start)
        self.assertLess(start, self._line_index("exec 9>&1"))
        self.assertLess(start, self._line_index("spot_watch &"))
        # The flag is assigned twice: its default, and the one confirmation that
        # sits in the block. Whole lines, so an edit cannot hide a third assignment.
        assigned = [index for index, line in enumerate(self.lines) if "PTRACE_LIMITED=" in line]
        self.assertEqual(
            [self.lines[index] for index in assigned],
            ["PTRACE_LIMITED=no", "  1|2|3) PTRACE_LIMITED=yes ;;"],
        )
        block_end = start + len(_ptrace_snippet().splitlines())
        self.assertTrue(all(start <= index < block_end for index in assigned), assigned)
        # The claim loop reads the flag in one place: right after an empty poll,
        # before anything that starts another poll.
        guard = '  [ "$PTRACE_LIMITED" = yes ] || claim_timeout'
        self.assertEqual(self.lines.count(guard), 1)
        self.assertEqual(
            self.lines[self.lines.index(guard) - 1], '  poll_is_empty "$JOB_RC" || break'
        )

    def test_the_ptrace_warnings_are_not_exporter_error_rules(self):
        # The exporter publishes an error kind for any console line that matches
        # one of its rules, by a lower-case substring. A warning that this block
        # prints must not read as a failure of the worker.
        from ci_burst.export import ERROR_RULES, ConsoleFacts, parse_console

        warnings = re.findall(r'echo "(WARNING: [^"]*)"', _ptrace_snippet())
        self.assertEqual(
            warnings,
            ["WARNING: ptrace limit refused", "WARNING: ptrace not limited, polling once"],
        )
        for warning in warnings:
            for kind, needles in ERROR_RULES:
                for needle in needles:
                    with self.subTest(warning=warning, kind=kind, needle=needle):
                        self.assertNotIn(needle, warning.lower())
        # The same through the parser: no error kind and no marker of any other sort.
        self.assertEqual(parse_console("\n".join(warnings)), ConsoleFacts((), None, ()))

    def test_watches_the_spot_notice_as_root_before_the_job_starts(self):
        # The job account is denied the metadata service above, so the watcher
        # runs as root and must be running before the one job it can end.
        self.assertIn("/latest/api/token", self.script)
        self.assertIn("/latest/meta-data/spot/instance-action", self.script)
        self.assertIn("spot_watch &", self.script)
        self.assertIn("SPOT_WATCH_PID=$!", self.script)
        self.assertLess(
            self._line_index("for address in 169.254.169.254"),
            self._line_index("spot_watch &"),
        )
        self.assertLess(self._line_index("spot_watch &"), self._line_index(ONE_JOB_INVOCATION))

    def test_publishes_one_fixed_marker_with_closed_values_only(self):
        # The controller turns this exact line into the worker-event, so the
        # marker is one string of validated values, never free console text.
        # `unknown` is the shipped fallback for a notice without a documented
        # action and for a registration id that was not captured.
        self.assertEqual(self.script.count("bootstrap spot-interruption"), 1)
        self.assertIn(
            'echo "bootstrap spot-interruption action=$action host=$host runner=$RUNNER_UUID"',
            self.script,
        )
        self.assertIn("terminate|stop|hibernate)", self.script)
        self.assertIn("*) action=unknown ;;", self.script)
        self.assertIn('host=$(hostname)', self.script)

    def test_captures_the_registration_id_before_the_job_account_owns_the_file(self):
        # The registration file also holds the token, and the job account can
        # replace anything in its directory. Reading the id at notice time would
        # let job code block the watcher with a FIFO, so the id is captured while
        # the file is still root-owned, bounded, and shape-checked as a whole
        # value rather than line by line.
        capture = self._line_index("RUNNER_FILE=/var/lib/forgejo-runner/.runner")
        self.assertLess(capture, self._line_index("chown -R runner:runner"))
        self.assertIn("jq -ser", self.script)
        # One JSON document, its raw string checked inside jq before command
        # substitution can strip a trailing newline or fold a second document,
        # and a file over the bound rejected rather than truncated.
        self.assertIn("if length == 1", self.script)
        self.assertIn('.[0].uuid | type) == "string"', self.script)
        self.assertIn('test("[\\n\\r]") | not', self.script)
        self.assertIn("stat -c '%s'", self.script)
        self.assertIn('-le 4096', self.script)
        self.assertIn('[[ ! "$RUNNER_UUID" =~ ', self.script)
        self.assertNotIn("grep -Eq", self.script)
        # The watcher never opens the file: the captured value is all it uses.
        watcher = self.script[self.script.index("spot_watch()") :]
        watcher = watcher[: watcher.index("\n}\n") + 3]
        self.assertNotIn("/var/lib/forgejo-runner/.runner", watcher)
        self.assertNotIn(".uuid", watcher)
        for forbidden in ("cat /var/lib/forgejo-runner/.runner", "TOKEN_FILE", "shred"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, watcher)

    def test_keeps_trying_to_end_the_job_after_the_marker(self):
        # The watcher starts before the job, so a notice can arrive while nothing
        # is running. The marker is printed once, then the signal is retried
        # within the notice window instead of being dropped.
        self.assertIn("for _ in $(seq 1 120); do", self.script)
        self.assertIn("if end_one_job; then", self.script)
        marker = self._line_index('echo "bootstrap spot-interruption')
        retry = self._line_index("for _ in $(seq 1 120); do")
        self.assertLess(marker, retry)
        # end_one_job reports whether it signalled anything, so the retry loop
        # can tell "no runner yet" from "signalled".
        self.assertIn("signalled=1", self.script)
        self.assertIn("signalled=0", self.script)
        self.assertIn('return "$signalled"', self.script)

    def test_ends_only_the_job_accounts_runner_process(self):
        # The watcher signals the one process it can prove belongs to the job
        # account; it never kills by name alone and never touches Forgejo.
        watcher = self.script[self.script.index("end_one_job()") :]
        self.assertIn("stat -c '%U'", watcher)
        self.assertIn("= runner ]", watcher)
        self.assertIn('[ "$program" = /usr/local/bin/forgejo-runner ]', watcher)
        self.assertIn('[ "$mode" = one-job ]', watcher)
        self.assertIn('kill -TERM "$pid"', watcher)
        self.assertNotIn("kill -9", self.script)
        self.assertNotIn("forgejo-runner daemon", self.script)

    def test_a_metadata_failure_is_not_fatal_and_the_watcher_is_removed(self):
        # A worker that cannot read the notice keeps the old lifetime and job
        # timeout bounds, and the watcher must not outlive the bootstrap.
        self.assertIn('|| token=""', self.script)
        self.assertIn('|| action=""', self.script)
        self.assertIn("sleep 5", self.script)
        self.assertIn('kill "$SPOT_WATCH_PID"', self.script)
        self.assertLess(
            self._line_index('kill "$SPOT_WATCH_PID"'),
            self._line_index("bootstrap exiting rc="),
        )

    def test_installs_and_downloads_nothing(self):
        # The worker boots a baked image. An apt call or a download would make
        # the launch depend on network availability.
        for forbidden in (
            "apt-get",
            "curl -fsSL",
            "<sha256",
            "example.com",
            "RUNNER_SHA",
            "RUNNER_LABELS",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, self.script)
        self.assertIn("/usr/local/bin/forgejo-runner", self.script)

    def test_setup_guide_references_the_bootstrap_instead_of_copying_it(self):
        guide = SETUP_GUIDE.read_text(encoding="utf-8")
        self.assertIn("[`deploy/runner/bootstrap.sh`](../deploy/runner/bootstrap.sh)", guide)
        self.assertNotIn("#!/bin/bash", guide)

    def test_the_documented_publish_command_replaces_only_the_forge_url_and_the_labels(self):
        for option, placeholder in (("instance", FORGE_URL_PLACEHOLDER), ("labels", LABELS_PLACEHOLDER)):
            self.assertEqual(self.script.count(placeholder), 1)
            self.assertIn(f"  --{option} {placeholder} \\\n", self.script)
        guide = SETUP_GUIDE.read_text(encoding="utf-8")
        programs = re.findall(r"\bsed '([^']+)' deploy/runner/bootstrap\.sh", guide)
        self.assertEqual(len(programs), 1, programs)
        program = programs[0].replace("<base_url>", "https://forgejo.example").replace("<labels>", RECORDED_LABELS)
        done = subprocess.run(["sed", program, str(BOOTSTRAP)], capture_output=True, text=True, timeout=30)
        self.assertEqual(
            done.stdout,
            self.script.replace(FORGE_URL_PLACEHOLDER, "https://forgejo.example").replace(
                LABELS_PLACEHOLDER, RECORDED_LABELS
            ),
        )


@unittest.skipUnless(
    shutil.which("bash") and shutil.which("jq"),
    "the shipped image provides bash and jq; the capture is exercised with them",
)
class RegistrationIdCaptureTests(unittest.TestCase):
    """Run the shipped capture block against fixture registration files.

    The source-contract checks above pin the shape; these cases pin the
    behaviour a malformed or hostile registration file must not change.
    """

    UUID = "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"

    def capture(self, content):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runner.json"
            if content is not None:
                path.write_bytes(content)
            snippet = _capture_snippet().replace(
                "/var/lib/forgejo-runner/.runner", str(path)
            )
            script = "set -euo pipefail\n" + snippet + '\nprintf "%s" "$RUNNER_UUID"\n'
            done = subprocess.run(
                ["bash", "-c", script], capture_output=True, text=True, timeout=30
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout

    def test_one_valid_document_yields_the_registration_id(self):
        document = '{"uuid":"%s","token":"SECRET-TOKEN"}' % self.UUID
        captured = self.capture(document.encode())
        self.assertEqual(captured, self.UUID)
        self.assertNotIn("SECRET-TOKEN", captured)

    def test_malformed_registration_input_fails_closed(self):
        uuid = self.UUID
        cases = {
            "missing file": None,
            "empty file": b"",
            "uuid is null": b'{"uuid":null}',
            "uuid is not a string": b'{"uuid":42}',
            "trailing newline inside the string": (
                '{"uuid":"%s\\n"}' % uuid
            ).encode(),
            "second document": (
                '{"uuid":"%s"}\n{"uuid":null}' % uuid
            ).encode(),
            "junk trailing line": (
                '{"uuid":"%s"}\njunk' % uuid
            ).encode(),
            "truncated json": b'{"uuid":"0f1e2d3c-4b5a',
            # A valid document followed by padding past the 4096-byte bound and
            # then a second value: rejecting the file, not truncating it, is the
            # point.
            "oversized file": (
                '{"uuid":"%s"}\n' % uuid
            ).encode()
            + b" " * 5000
            + b'\n{"uuid":null}',
        }
        for name, content in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self.capture(content), "unknown")

    def test_a_padded_but_bounded_document_still_yields_the_id(self):
        document = '{"uuid":"%s"}' % self.UUID
        captured = self.capture((document + " " * 100).encode())
        self.assertEqual(captured, self.UUID)

    def test_the_size_bound_is_exact(self):
        # A document padded to the bound is accepted; one byte more is rejected
        # rather than truncated.
        document = ('{"uuid":"%s"}' % self.UUID).encode()
        at_bound = document + b" " * (4096 - len(document))
        over_bound = document + b" " * (4097 - len(document))
        self.assertEqual(len(at_bound), 4096)
        self.assertEqual(len(over_bound), 4097)
        self.assertEqual(self.capture(at_bound), self.UUID)
        self.assertEqual(self.capture(over_bound), "unknown")


@unittest.skipUnless(shutil.which("bash"), "the watcher runs under bash")
class EndOneJobTests(unittest.TestCase):
    """Run the signal helper against a stubbed process table.

    A delivered signal is the only thing that may end the retry window; a
    process found but not signalled must keep it open.
    """

    def run_helper(self, kill_status):
        with tempfile.TemporaryDirectory() as directory:
            process = Path(directory) / "proc" / "4242"
            process.mkdir(parents=True)
            (process / "cmdline").write_bytes(
                b"/usr/local/bin/forgejo-runner\0one-job\0"
            )
            (process / "status").write_text("PPid:\t7\n", encoding="utf-8")
            snippet = _end_one_job_snippet().replace(
                "/proc/", str(Path(directory) / "proc") + "/"
            )
            script = (
                "set -uo pipefail\n"
                'stat() { case "$3" in */7) printf root ;; *) printf runner ;; esac; }\n'
                f"kill() {{ return {kill_status}; }}\n" + snippet + "\nend_one_job\necho rc=$?\n"
            )
            done = subprocess.run(
                ["bash", "-c", script], capture_output=True, text=True, timeout=30
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout.strip()

    def test_a_delivered_signal_reports_success(self):
        self.assertEqual(self.run_helper(0), "rc=0")

    def test_a_failed_signal_reports_failure(self):
        # The retry loop depends on this: a process that vanished before the
        # signal must not end the window.
        self.assertEqual(self.run_helper(1), "rc=1")


#: Stand-in for the pinned runner. It counts and records each poll, then runs the
#: scenario the test prepared for that poll. It is a separate process, so it
#: inherits the poll's descriptors exactly as the real runner would.
STUB_RUNNER = """#!/bin/bash
set -u
number=$(( $(cat "$STUB_DIR/count" 2>/dev/null || echo 0) + 1 ))
echo "$number" > "$STUB_DIR/count"
printf '%s\\n' "$*" >> "$STUB_DIR/calls"
if [ -e /proc/self/fd/9 ]; then
  echo open > "$STUB_DIR/fd9"
fi
scenario="$STUB_DIR/poll-$number.sh"
if [ ! -f "$scenario" ]; then
  echo "stub runner: no scenario for poll $number" >&2
  exit 99
fi
. "$scenario"
exit 0
"""

#: Commands the extracted tail runs that a test cannot let loose. The clock and
#: the pause read and advance a virtual clock, so a claim window of minutes runs
#: in milliseconds and every boundary is exact.
COMMON_STUBS = r"""
date() { if [ "${1:-}" = "+%s" ]; then cat "$STUB_DIR/clock"; else command date "$@"; fi; }
sleep() {
  printf '%s\n' "$1" >> "$STUB_DIR/sleeps"
  printf '%s\n' "$(( $(cat "$STUB_DIR/clock") + $1 ))" > "$STUB_DIR/clock"
}
runuser() { shift 3; "$@"; }
# The fake process table names each owner in a file.
stat() { if [ "$2" = %U ]; then cat "${@: -1}/owner"; else command stat "$@"; fi; }
"""

#: Drops the options and the duration, then runs the rest: the poll itself, as
#: the stub runner, with the real pipeline around it.
PASS_THROUGH_TIMEOUT = r"""
timeout() {
  printf '%s %s %s\n' "$1" "$2" "$3" >> "$STUB_DIR/timeouts"
  while [[ ${1:-} == --* ]]; do shift; done
  shift
  "$@"
}
"""

#: The external effects of the shipped ``on_exit``. ``cleanup_token`` runs before
#: ``cleanup_capture``, so its stub snapshots the capture that the trap removes.
EXIT_STUBS = r"""
cleanup_token() {
  if [ -n "$CAPTURE" ] && [ -f "$CAPTURE" ]; then
    cp "$CAPTURE" "$STUB_DIR/capture-snapshot"
    printf '%s %s %s\n' "$(stat -c %a "$CAPTURE")" "$(stat -c %u "$CAPTURE")" "$CAPTURE" > "$STUB_DIR/capture-stat"
  fi
}
sync() { :; }
shutdown() { printf cleanup >> "$STUB_DIR/cleanup"; }
"""

PUBLISHED_LITERALS = (
    "JOB_END_UPTIME_SECONDS",
    "CLAIM_WINDOW_SECONDS",
    "POLL_INTERVAL_SECONDS",
    "NO_TASK_STATUS",
    "NO_TASK_MESSAGE",
    "CAPTURE_LIMIT_BYTES",
)


class TailHarness:
    """Run the shipped claim loop against stub commands, never the real bootstrap.

    The real file reads SSM, writes iptables rules and shuts the host down. These
    cases extract the tail from ``JOB_RC=0`` onward, point its paths into a
    temporary tree and stub only external commands: ``timeout`` and ``runuser``
    run a stub runner (or return one constant status), ``sleep`` and ``date``
    read a virtual clock, and ``id`` names the job account's uid. The pipeline,
    the capture, the classification, the endings and the EXIT trap are the shipped
    code. The head of the bootstrap sets the deadline and the ptrace flag before
    the tail runs, so the harness writes both as literals.

    The job account cannot be a real user here, so a surviving job process is a
    fake ``/proc/<pid>/status`` entry that carries the stub uid.
    """

    CLOCK_START = 1_000_000
    UPTIME = 100
    JOB_UID = 4242

    def setUp(self):
        super().setUp()
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.work = self.root / "runner"  # stands in for /var/lib/forgejo-runner
        self.run_dir = self.root / "run"  # stands in for /run
        self.proc = self.root / "proc"  # stands in for /proc
        self.stub = self.root / "stub"  # stub state, logs and scenarios
        for directory in (self.work, self.run_dir, self.proc, self.stub):
            directory.mkdir()
        # A baseline process table: a root process and one of another account.
        self.add_process(1, 0)
        self.add_process(500, self.JOB_UID + 1)
        (self.proc / "uptime").write_text(f"{self.UPTIME}.57 380.12\n", encoding="utf-8")
        self.spot_notice = self.run_dir / "runner-spot-notice"
        self.capture_dir = self.run_dir

    def add_process(self, pid, uid, effective=None):
        effective = uid if effective is None else effective
        (self.proc / str(pid)).mkdir(exist_ok=True)
        (self.proc / str(pid) / "status").write_text(
            f"Name:\tstub\nPid:\t{pid}\nPPid:\t1\n"
            f"Uid:\t{uid}\t{effective}\t{uid}\t{effective}\n"
            f"Gid:\t{uid}\t{effective}\t{uid}\t{effective}\n",
            encoding="utf-8",
        )

    def tail_text(self):
        script = BOOTSTRAP.read_text(encoding="utf-8")
        lines = script.splitlines()
        start = lines.index("JOB_RC=0")
        # The functions that end a job, without the start of the Spot watcher.
        enders = "end_one_job() {" + script.partition("\nend_one_job() {")[2]
        enders = enders.partition("\nspot_watch && report_runner_end &")[0]
        functions = ("cleanup_capture", "uptime_seconds", "remove_registration", "on_exit")
        shipped = [*map(_function_snippet, functions), enders, EXIT_STUBS, "trap on_exit EXIT"]
        return (
            "\n".join(shipped + lines[start:])
            .replace("/var/lib/forgejo-runner", str(self.work))
            .replace("/usr/local/bin/forgejo-runner", str(self.stub / "forgejo-runner"))
            .replace("/run/runner-capture.", f"{self.capture_dir}/runner-capture.")
            .replace("/proc/", f"{self.proc}/")
        )

    # Scenarios: the bash a stub runner runs for one poll.

    def no_task(self):
        """The shipped no-task status and message."""
        return int(_literal_value("NO_TASK_STATUS")), _literal_value("NO_TASK_MESSAGE")

    @staticmethod
    def advance(seconds):
        return f'echo $(( $(cat "$STUB_DIR/clock") + {seconds} )) > "$STUB_DIR/clock"'

    def empty_poll(self, advance=0):
        status, message = self.no_task()
        return "\n".join(
            (
                self.advance(advance),
                "printf '%s\\n' 'level=info msg=\"runner started\"' >&2",
                f"printf '%s\\n' {shlex.quote(message)} >&2",
                f"exit {status}",
            )
        )

    def job_poll(self, status=0, advance=0):
        return "\n".join(
            (
                self.advance(advance),
                "printf '%s\\n' 'task 1 started' >&2",
                "printf '%s\\n' 'task 1 finished' >&2",
                f"exit {status}",
            )
        )

    # Running the tail.

    def _reset(self):
        for path in self.stub.iterdir():
            if path.is_file():
                path.unlink()

    def start_tail(
        self,
        *,
        polls=(),
        constant=None,
        registration_file=True,
        capture_available=True,
        clock_offset=0,
        ptrace_limited=True,
        stubs="",
        env=None,
    ):
        """Launch the extracted tail and return the process.

        ``polls`` are the scenarios, one per poll, run by the stub runner.
        ``constant=(status, output)`` stubs ``timeout`` alone with one status and
        optional output instead. ``clock_offset`` moves the virtual clock from the
        moment the claim window started. ``registration_file=False`` puts a
        non-empty directory where the registration file lives, which makes the
        shipped ``rm -f`` fail; no command is stubbed for that.
        ``ptrace_limited=False`` starts the tail as a worker that could not confirm
        the ptrace limit. ``stubs`` is shell code that replaces more commands.
        ``env`` adds variables to the environment of the
        bootstrap shell.
        """
        self._reset()
        self.spot_notice.unlink(missing_ok=True)
        registration = self.work / ".runner"
        if registration_file:
            registration.write_text("registration", encoding="utf-8")
        else:
            registration.mkdir()
            (registration / "config.yml").write_text("stale", encoding="utf-8")
        self.capture_dir = self.run_dir if capture_available else self.root / "no-such-directory"
        window = int(_literal_value("CLAIM_WINDOW_SECONDS"))
        (self.stub / "clock").write_text(str(self.CLOCK_START + clock_offset), encoding="utf-8")
        runner = self.stub / "forgejo-runner"
        runner.write_text(STUB_RUNNER, encoding="utf-8")
        runner.chmod(0o755)
        for number, scenario in enumerate(polls, start=1):
            (self.stub / f"poll-{number}.sh").write_text(scenario + "\n", encoding="utf-8")
        if constant is None:
            timeout = PASS_THROUGH_TIMEOUT
        else:
            status, output = constant
            timeout = (
                f"STUB_RC={status}\nSTUB_OUTPUT={shlex.quote(output)}\n"
                "timeout() {\n"
                '  if [ -n "$STUB_OUTPUT" ]; then printf \'%s\\n\' "$STUB_OUTPUT" >&2; fi\n'
                '  return "$STUB_RC"\n'
                "}\n"
            )
        script = self.root / "harness.sh"
        script.write_text(
            "\n".join(
                (
                    "#!/bin/bash",
                    "set -euo pipefail",
                    f"export STUB_DIR={shlex.quote(str(self.stub))} PROC_DIR={shlex.quote(str(self.proc))}"
                    f" CAPTURE_DIR={shlex.quote(str(self.capture_dir))}",
                    *(_literal_line(name) for name in PUBLISHED_LITERALS),
                    f"CLAIM_DEADLINE={self.CLOCK_START + window}",
                    f"PTRACE_LIMITED={'yes' if ptrace_limited else 'no'}",
                    f"SPOT_NOTICE={shlex.quote(str(self.spot_notice))}",
                    'CAPTURE=""',
                    'SPOT_WATCH_PID=""',
                    COMMON_STUBS,
                    f"id() {{ printf '%s\\n' {self.JOB_UID}; }}",
                    timeout,
                    stubs,
                    self.tail_text(),
                    "",
                )
            ),
            encoding="utf-8",
        )
        return subprocess.Popen(
            ["/bin/bash", str(script)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, **(env or {})},
        )

    def run_tail(self, **options):
        process = self.start_tail(**options)
        stdout, stderr = process.communicate(timeout=60)
        return subprocess.CompletedProcess(
            process.args,
            process.returncode,
            stdout.decode("utf-8", "replace"),
            stderr.decode("utf-8", "replace"),
        )

    # What a run left behind.

    def read_text(self, name):
        path = self.stub / name
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def read_lines(self, name):
        return self.read_text(name).splitlines()

    @staticmethod
    def markers(completed):
        return [
            line.strip()
            for line in completed.stdout.splitlines()
            if line.strip().startswith("bootstrap one-job")
        ]

    def capture_snapshot(self):
        path = self.stub / "capture-snapshot"
        return path.read_bytes() if path.exists() else None

    # Assertions the scenarios share.

    def assert_finished_attempt(self, completed, *, marker, status, polls=1):
        """One job path: the runner's own status is the result, and no claim timeout."""
        interval = _literal_value("POLL_INTERVAL_SECONDS")
        self.assertEqual(len(self.read_lines("calls")), polls)
        self.assertEqual(self.read_lines("sleeps"), [interval] * (polls - 1))
        self.assertEqual(self.markers(completed), [marker])
        self.assertEqual(completed.stdout.count("STEP job"), 1)
        self.assertNotIn("STEP claim-timeout", completed.stdout)
        self.assertEqual(completed.returncode, status)
        self.assertEqual(self.read_text("cleanup"), "cleanup")
        self.assertFalse((self.work / ".runner").exists())

    def assert_claim_timeout(self, completed, *, polls, pauses):
        """The claim window ended: one marker, status 0, no job step, no job marker."""
        interval = _literal_value("POLL_INTERVAL_SECONDS")
        self.assertEqual(len(self.read_lines("calls")), polls)
        self.assertEqual(self.read_lines("sleeps"), [interval] * pauses)
        self.assertEqual(completed.stdout.count("STEP claim-timeout"), 1)
        self.assertNotIn("STEP job", completed.stdout)
        self.assertEqual(self.markers(completed), [])
        self.assertEqual(completed.returncode, 0)
        self.assertIn("bootstrap exiting rc=0", completed.stdout)
        self.assertEqual(self.read_text("cleanup"), "cleanup")
        self.assertFalse((self.work / ".runner").exists())


@unittest.skipUnless(shutil.which("bash"), "the tail runs under bash")
class BootstrapTailTests(TailHarness, unittest.TestCase):
    """Run only the extracted tail, never the real bootstrap.

    Here ``timeout`` is stubbed with one constant status and optional output, so
    each one-job status is produced without starting a runner. The claim loop,
    the capture and the endings are the shipped code.
    """

    def _run(self, status, *, registration_file=True, output="", clock_offset=0):
        """Run the extracted tail for *status* and return it with the trap log.

        ``registration_file=False`` puts a non-empty directory where the
        registration file lives, which makes the tail's real ``rm -f`` fail:
        the bootstrap hands that directory to the ``runner`` account, so job
        code can make the removal fail. No command is stubbed.
        """
        completed = self.run_tail(
            constant=(status, output),
            registration_file=registration_file,
            clock_offset=clock_offset,
            # The removal-failure tests assert on the text of the real rm
            # error, so pin the message locale to the untranslated one.
            env={"LC_ALL": "C"},
        )
        if registration_file:
            self.assertEqual(completed.stderr, "")
        return completed, self.read_text("cleanup")

    def test_each_process_status_reaches_the_marker_and_the_exit_status(self):
        cases = {
            0: "bootstrap one-job completed rc=0",
            42: "bootstrap one-job failed rc=42",
            124: "bootstrap one-job timeout rc=124",
            137: "bootstrap one-job timeout rc=137",
        }
        for status, marker in cases.items():
            with self.subTest(status=status):
                completed, cleanup = self._run(status)
                markers = [
                    line.strip()
                    for line in completed.stdout.splitlines()
                    if line.strip().startswith("bootstrap one-job")
                ]
                self.assertEqual(markers, [marker])
                self.assertIn("STEP job", completed.stdout)
                self.assertEqual(completed.returncode, status)
                self.assertEqual(cleanup, "cleanup")
                self.assertFalse((self.work / ".runner").exists())

    def test_a_failed_registration_cleanup_cannot_replace_the_job_result(self):
        # The removal of `.runner` can fail: the bootstrap hands
        # /var/lib/forgejo-runner to the `runner` user, so job code can make
        # the path a directory. Under `set -e` that failure used to become the
        # shell's exit status: no one-job marker, no `exit "$JOB_RC"`, and the
        # trap reported rc=1 — destroying the evidence this tail preserves.
        completed, cleanup = self._run(42, registration_file=False)
        self.assertIn("cannot remove", completed.stderr, "the removal must really fail")
        self.assertIn("STEP job", completed.stdout)
        markers = [
            line.strip()
            for line in completed.stdout.splitlines()
            if line.strip().startswith("bootstrap one-job")
        ]
        self.assertEqual(markers, ["bootstrap one-job failed rc=42"])
        self.assertIn(
            "WARNING: runner registration file not removed",
            completed.stdout,
            "the failed cleanup must be reported as plain text, not as a marker",
        )
        self.assertEqual(completed.returncode, 42)
        self.assertEqual(cleanup, "cleanup", "the EXIT trap must still run")
        self.assertTrue((self.work / ".runner").is_dir())

    def test_the_documented_status_without_the_message_is_a_finished_attempt(self):
        status, _ = self.no_task()
        completed, cleanup = self._run(status)
        self.assertEqual(self.markers(completed), [f"bootstrap one-job failed rc={status}"])
        self.assertEqual(completed.returncode, status)
        self.assertNotIn("STEP claim-timeout", completed.stdout)
        self.assertEqual(cleanup, "cleanup")

    def test_a_claim_timeout_ends_the_worker_with_status_0_and_no_job_marker(self):
        status, message = self.no_task()
        window = int(_literal_value("CLAIM_WINDOW_SECONDS"))
        # The clock starts at the deadline, so the window has passed before the first poll.
        completed, cleanup = self._run(status, output=message, clock_offset=window)
        self.assertEqual(completed.stdout.count("STEP claim-timeout"), 1)
        self.assertNotIn("STEP job", completed.stdout)
        self.assertEqual(self.markers(completed), [])
        self.assertEqual(completed.returncode, 0)
        self.assertIn("bootstrap exiting rc=0", completed.stdout)
        self.assertEqual(cleanup, "cleanup")
        self.assertFalse(
            (self.work / ".runner").exists(),
            "the claim-timeout path must remove the registration file",
        )
        self.assertEqual(self.read_lines("sleeps"), [], "no pause once the deadline has passed")

    def test_a_failed_registration_removal_after_a_claim_timeout_keeps_status_0(self):
        status, message = self.no_task()
        window = int(_literal_value("CLAIM_WINDOW_SECONDS"))
        completed, cleanup = self._run(
            status, registration_file=False, output=message, clock_offset=window
        )
        self.assertIn("cannot remove", completed.stderr, "the removal must really fail")
        self.assertIn("WARNING: runner registration file not removed", completed.stdout)
        self.assertEqual(completed.stdout.count("STEP claim-timeout"), 1)
        # The warning is plain text. No job ran, so no one-job marker and no job step.
        self.assertEqual(self.markers(completed), [])
        self.assertNotIn("STEP job", completed.stdout)
        self.assertEqual(completed.returncode, 0)
        self.assertIn("bootstrap exiting rc=0", completed.stdout)
        self.assertEqual(cleanup, "cleanup", "token cleanup, sync and shutdown still run")
        self.assertTrue((self.work / ".runner").is_dir())


@unittest.skipUnless(shutil.which("bash"), "the ptrace block runs under bash")
class PtraceLimitTests(unittest.TestCase):
    """Run the shipped ptrace-limit block against a stub scope file and ``sysctl``.

    The real block reads and writes the kernel setting. Here the scope file is a
    temporary file, and ``sysctl`` either writes the requested value into it or
    fails without writing, so each starting value and each failure is covered.
    """

    def run_block(self, scope, *, sysctl_works=True):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scope_file = root / "ptrace_scope"
            if scope is not None:
                scope_file.write_text(f"{scope}\n", encoding="utf-8")
            calls = root / "sysctl-calls"
            snippet = _ptrace_snippet().replace(
                "/proc/sys/kernel/yama/ptrace_scope", str(scope_file)
            )
            self.assertNotIn("/proc/", snippet)
            if sysctl_works == "silent":
                effect = "  return 0\n"  # reports success but changes nothing
            elif sysctl_works:
                effect = (
                    f"  printf '%s\\n' \"${{3#kernel.yama.ptrace_scope=}}\" > {shlex.quote(str(scope_file))}\n"
                    "  return 0\n"
                )
            else:
                effect = "  return 1\n"
            stub = (
                "sysctl() {\n"
                f'  printf "%s\\n" "$*" >> {shlex.quote(str(calls))}\n'
                + effect
                + "}\n"
            )
            script = "set -euo pipefail\n" + stub + snippet + '\necho "result=$PTRACE_LIMITED"\n'
            completed = subprocess.run(
                ["/bin/bash", "-c", script], capture_output=True, text=True, check=True
            )
            sysctl_calls = (
                calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
            )
            return completed.stdout.splitlines(), sysctl_calls

    def test_scope_0_is_raised_to_1(self):
        lines, calls = self.run_block(0)
        self.assertEqual(calls, ["-q -w kernel.yama.ptrace_scope=1"])
        self.assertEqual(lines, ["result=yes"])

    def test_a_refused_raise_polls_once(self):
        lines, calls = self.run_block(0, sysctl_works=False)
        self.assertEqual(calls, ["-q -w kernel.yama.ptrace_scope=1"])
        self.assertEqual(
            lines,
            [
                "WARNING: ptrace limit refused",
                "WARNING: ptrace not limited, polling once",
                "result=no",
            ],
        )

    def test_a_raise_that_does_not_take_effect_polls_once(self):
        # The re-read decides, not the sysctl status.
        lines, calls = self.run_block(0, sysctl_works="silent")
        self.assertEqual(calls, ["-q -w kernel.yama.ptrace_scope=1"])
        self.assertEqual(lines, ["WARNING: ptrace not limited, polling once", "result=no"])

    def test_a_stricter_limit_is_kept(self):
        for scope in (1, 2, 3):
            with self.subTest(scope=scope):
                lines, calls = self.run_block(scope)
                self.assertEqual(calls, [])
                self.assertEqual(lines, ["result=yes"])

    def test_an_unreadable_or_unknown_scope_polls_once(self):
        for scope in (None, "garbage", 4):
            with self.subTest(scope=scope):
                lines, calls = self.run_block(scope)
                self.assertEqual(calls, [])
                self.assertEqual(
                    lines, ["WARNING: ptrace not limited, polling once", "result=no"]
                )


@unittest.skipUnless(shutil.which("bash"), "the claim loop runs under bash")
class ClaimLoopTests(TailHarness, unittest.TestCase):
    """Run the shipped claim loop with a stub runner, a virtual clock and no pause.

    Every outcome that is not the documented empty result must end the loop, and
    the loop must never poll at or after the deadline. The stub runner is a real
    child process behind the real pipeline, so the capture, the console copy and
    the status handling are exercised, not simulated.
    """

    def test_without_a_confirmed_ptrace_limit_one_empty_poll_ends_the_worker(self):
        # A job step that can trace the runner can forge an empty poll, so a worker
        # that could not confirm the limit never starts a second poll.
        completed = self.run_tail(
            polls=[self.empty_poll()] * 3, ptrace_limited=False
        )
        self.assert_claim_timeout(completed, polls=1, pauses=0)

    def test_without_a_confirmed_ptrace_limit_a_job_is_still_a_finished_attempt(self):
        completed = self.run_tail(polls=[self.job_poll(), self.empty_poll()], ptrace_limited=False)
        self.assert_finished_attempt(
            completed, marker="bootstrap one-job completed rc=0", status=0, polls=1
        )

    def test_each_poll_runs_the_one_job_mode_without_wait_under_the_job_timeout(self):
        completed = self.run_tail(polls=[self.empty_poll(), self.empty_poll(), self.job_poll()])
        self.assertEqual(
            self.read_lines("calls"), ["one-job -c /etc/forgejo-runner/config.yml"] * 3
        )
        self.assertEqual(
            self.read_lines("timeouts"),
            [f"--signal=TERM --kill-after=60 {3480 - self.UPTIME}"] * 3,
        )
        self.assertFalse(
            (self.stub / "fd9").exists(), "the runner must not inherit the console copy descriptor"
        )
        self.assertEqual(completed.returncode, 0)

    def test_no_poll_starts_after_the_spot_notice(self):
        # The notice arrives while an empty poll runs: the signal ends or misses
        # that poll, and the next one could claim a job on a dying instance.
        notice = f"touch {shlex.quote(str(self.spot_notice))}\n"
        completed = self.run_tail(polls=[notice + self.empty_poll(), self.job_poll()])
        self.assertEqual(len(self.read_lines("calls")), 1)
        self.assertNotIn("STEP ", completed.stdout)
        self.assertEqual(self.markers(completed), [])
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(self.read_text("cleanup"), "cleanup")
        self.assertFalse((self.work / ".runner").exists())

    def test_empty_polls_then_a_claim_timeout(self):
        window = int(_literal_value("CLAIM_WINDOW_SECONDS"))
        interval = int(_literal_value("POLL_INTERVAL_SECONDS"))
        polls = window // interval
        # Scenarios beyond the expected polls must never be used.
        completed = self.run_tail(polls=[self.empty_poll()] * (polls + 5))
        self.assert_claim_timeout(completed, polls=polls, pauses=polls)

    def test_empty_polls_then_a_job(self):
        completed = self.run_tail(polls=[self.empty_poll(), self.empty_poll(), self.job_poll()])
        self.assert_finished_attempt(
            completed, marker="bootstrap one-job completed rc=0", status=0, polls=3
        )
        self.assertIn("task 1 finished", completed.stdout)

    def test_every_other_outcome_ends_the_loop_as_a_finished_attempt(self):
        status, message = self.no_task()
        limit = int(_literal_value("CAPTURE_LIMIT_BYTES"))
        quoted = shlex.quote(message)
        flood = f"head -c {limit * 2} /dev/zero | tr '\\0' x; printf '\\n'"
        cases = {
            "the status alone": (
                [f"echo 'something else' >&2\nexit {status}"],
                {},
                f"bootstrap one-job failed rc={status}",
                status,
            ),
            "the message alone": (
                [f"printf '%s\\n' {quoted} >&2\nexit 1"],
                {},
                "bootstrap one-job failed rc=1",
                1,
            ),
            "a signal": (["kill -TERM $$"], {}, "bootstrap one-job failed rc=143", 143),
            "an oversized capture": (
                [f"printf '%s\\n' {quoted} >&2\n{flood}\nexit {status}"],
                {},
                f"bootstrap one-job failed rc={status}",
                status,
            ),
            "a missing capture": (
                [self.empty_poll()],
                {"capture_available": False},
                f"bootstrap one-job failed rc={status}",
                status,
            ),
            "a capture that is no longer a regular file": (
                [
                    'for path in "$CAPTURE_DIR"/runner-capture.*; do rm -f "$path"; mkdir "$path"; done\n'
                    f"printf '%s\\n' {quoted} >&2\nexit {status}"
                ],
                {},
                f"bootstrap one-job failed rc={status}",
                status,
            ),
        }
        for name, (polls, options, marker, result) in cases.items():
            with self.subTest(outcome=name):
                # A second scenario that must never run: no poll follows a finished attempt.
                completed = self.run_tail(polls=polls + [self.empty_poll()], **options)
                self.assert_finished_attempt(completed, marker=marker, status=result)

    def test_no_poll_starts_at_or_after_the_deadline(self):
        window = int(_literal_value("CLAIM_WINDOW_SECONDS"))
        interval = int(_literal_value("POLL_INTERVAL_SECONDS"))
        cases = (
            # (seconds after registration when the first poll ends, polls, pauses)
            # Control: time remains for a pause and one more poll.
            (window - 2 * interval, 2, 2),
            # Ends exactly one interval before the deadline.
            (window - interval, 1, 1),
            # Ends less than one interval before it: pause, then the second check ends the window.
            (window - interval + 5, 1, 1),
            (window - 1, 1, 1),
            # Ends at or after the deadline: neither a pause nor another poll.
            (window, 1, 0),
            (window + 1, 1, 0),
            (window + 600, 1, 0),
        )
        for ended, polls, pauses in cases:
            with self.subTest(ended=ended):
                scenarios = [self.empty_poll(advance=ended)] + [self.empty_poll()] * 40
                completed = self.run_tail(polls=scenarios)
                self.assert_claim_timeout(completed, polls=polls, pauses=pauses)

    def test_no_poll_starts_when_the_deadline_has_passed_before_the_first_poll(self):
        # The setup between register and the loop takes unbounded time, so the first
        # poll is held to the same rule as every later one: no poll at or after the
        # deadline. The stub scenarios must never run.
        window = int(_literal_value("CLAIM_WINDOW_SECONDS"))
        for offset in (window, window + 1, window + 600):
            with self.subTest(clock_offset=offset):
                completed = self.run_tail(polls=[self.empty_poll()] * 3, clock_offset=offset)
                self.assert_claim_timeout(completed, polls=0, pauses=0)
        # The control: one second before the deadline the first poll does start, and
        # the pause after that empty poll then ends the window.
        completed = self.run_tail(polls=[self.empty_poll()] * 3, clock_offset=window - 1)
        self.assert_claim_timeout(completed, polls=1, pauses=1)

    def test_the_deadline_does_not_interrupt_a_running_poll(self):
        window = int(_literal_value("CLAIM_WINDOW_SECONDS"))
        poll = "\n".join(
            (
                "printf '%s\\n' 'task started before the deadline' >&2",
                self.advance(window + 600),
                "printf '%s\\n' 'task finished after the deadline' >&2",
                "exit 0",
            )
        )
        completed = self.run_tail(polls=[poll, self.empty_poll()])
        self.assert_finished_attempt(
            completed, marker="bootstrap one-job completed rc=0", status=0
        )
        self.assertIn("task started before the deadline", completed.stdout)
        self.assertIn("task finished after the deadline", completed.stdout)

    def test_a_poll_that_writes_more_than_the_capture_bound_runs_to_its_own_status(self):
        # A closed pipe signals the writer and a full pipe blocks it, so a bound
        # applied on the write side would stop this poll. Several pipe buffers of
        # output must reach the console, and the runner must exit with its own status.
        limit = int(_literal_value("CAPTURE_LIMIT_BYTES"))
        total = limit * 4
        poll = "\n".join(
            (
                f"head -c {total} /dev/zero | tr '\\0' x",
                "printf '\\nEND-OF-OUTPUT\\n'",
                "exit 7",
            )
        )
        completed = self.run_tail(polls=[poll, self.empty_poll()])
        self.assert_finished_attempt(
            completed, marker="bootstrap one-job failed rc=7", status=7
        )
        self.assertIn("\nEND-OF-OUTPUT\n", completed.stdout)
        self.assertGreaterEqual(completed.stdout.count("x"), total)
        # The copy that classifies the poll stops at the bound plus one byte.
        self.assertEqual(len(self.capture_snapshot()), limit + 1)

    def test_a_child_that_writes_the_message_to_every_inherited_pipe_does_not_make_a_poll_empty(self):
        # Job code runs as the same account as the runner, so text that it writes
        # through a descriptor it inherits can land in the capture. Here the runner
        # of the claimed job ends with its own status, so the loop still ends. Job
        # code that can also end the runner with the documented status is the subject
        # of the live check in runner-setup.md, not of this stub.
        status, message = self.no_task()
        poll = "\n".join(
            (
                "(",
                "  for fd in /proc/self/fd/*; do",
                f"    if [ -p \"$fd\" ]; then printf '%s\\n' {shlex.quote(message)} >> \"$fd\"; fi",
                "  done",
                ")",
                "exit 1",
            )
        )
        completed = self.run_tail(polls=[poll, self.empty_poll()])
        self.assert_finished_attempt(
            completed, marker="bootstrap one-job failed rc=1", status=1
        )
        # Not vacuous: the capture really held the message as a complete line.
        self.assertIn("\n" + message + "\n", "\n" + self.capture_snapshot().decode("utf-8"))

    def test_the_message_makes_a_poll_empty_only_as_a_whole_line(self):
        # A complete line is the message and one line feed with no other byte on the
        # line, so a longer line, a carriage return, a missing line feed or a NUL byte
        # in the capture is a finished attempt even with the documented status.
        window = int(_literal_value("CLAIM_WINDOW_SECONDS"))
        status, message = self.no_task()
        quoted = shlex.quote(message)
        not_empty = {
            "a longer line before the message": f"printf 'x %s\\n' {quoted} >&2",
            "a space before the message": f"printf ' %s\\n' {quoted} >&2",
            "a longer line after the message": f"printf '%s x\\n' {quoted} >&2",
            "a carriage return after the message": f"printf '%s\\r\\n' {quoted} >&2",
            "no line feed after the message": f"printf '%s' {quoted} >&2",
            "a NUL byte after the message": f"printf '%s\\n\\0' {quoted} >&2",
        }
        for name, body in not_empty.items():
            with self.subTest(capture=name):
                completed = self.run_tail(polls=[f"{body}\nexit {status}", self.empty_poll()])
                self.assert_finished_attempt(
                    completed, marker=f"bootstrap one-job failed rc={status}", status=status
                )
        # The controls: the same message as a whole line is an empty poll wherever it sits.
        empty = {
            "the first line": f"printf '%s\\n' {quoted} >&2; echo 'level=info msg=\"later\"' >&2",
            "the last line": f"echo 'level=info msg=\"earlier\"' >&2; printf '%s\\n' {quoted} >&2",
            "between other lines": (
                f"echo first >&2; printf '%s\\n' {quoted} >&2; echo last >&2"
            ),
            "twice": f"printf '%s\\n%s\\n' {quoted} {quoted} >&2",
        }
        for name, body in empty.items():
            with self.subTest(capture=name):
                poll = "\n".join((self.advance(window), body, f"exit {status}"))
                completed = self.run_tail(polls=[poll])
                self.assert_claim_timeout(completed, polls=1, pauses=0)

    def test_non_ascii_runner_output_does_not_hide_the_message(self):
        # The size check counts bytes. In a UTF-8 locale a character count would differ
        # from the file size, and a harmless accented letter would end the loop early.
        window = int(_literal_value("CLAIM_WINDOW_SECONDS"))
        status, message = self.no_task()
        poll = "\n".join(
            (
                self.advance(window),
                "printf 'caf\\303\\251 \\342\\200\\246\\n' >&2",
                f"printf '%s\\n' {shlex.quote(message)} >&2",
                f"exit {status}",
            )
        )
        completed = self.run_tail(polls=[poll], env={"LC_ALL": "C.UTF-8"})
        self.assert_claim_timeout(completed, polls=1, pauses=0)

    def test_a_surviving_job_process_ends_the_loop_even_when_status_and_message_match(self):
        status, message = self.no_task()
        survivor = "\n".join(
            (
                'mkdir -p "$PROC_DIR/9001"',
                f"printf 'Name:\\tstub\\nUid:\\t{self.JOB_UID}\\t{self.JOB_UID}\\t{self.JOB_UID}\\t{self.JOB_UID}\\n'"
                ' > "$PROC_DIR/9001/status"',
            )
        )
        matching = "\n".join(
            (f"printf '%s\\n' {shlex.quote(message)} >&2", f"exit {status}")
        )
        completed = self.run_tail(polls=[survivor + "\n" + matching, self.empty_poll()])
        self.assert_finished_attempt(
            completed, marker=f"bootstrap one-job failed rc={status}", status=status
        )
        self.assertIn("\n" + message + "\n", "\n" + self.capture_snapshot().decode("utf-8"))
        # The control: the same status and message without the survivor is an empty poll.
        shutil.rmtree(self.proc / "9001")
        completed = self.run_tail(polls=[matching] + [self.empty_poll()] * 40)
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(completed.stdout.count("STEP claim-timeout"), 1)
        self.assertGreater(len(self.read_lines("calls")), 1)

    def test_the_documented_message_with_another_status_is_a_finished_attempt(self):
        # Every ordinary outcome of a claimed job's runner must be a finished
        # attempt even when it prints the message; 3 stands for any other status
        # in the band. This is not a guard against hostile job code, which can end
        # the runner with the no-task status (see docs/runner-setup.md).
        _, message = self.no_task()
        cases = {
            0: "completed rc=0",
            1: "failed rc=1",
            3: "failed rc=3",
            124: "timeout rc=124",
            125: "failed rc=125",
            128: "failed rc=128",
            137: "timeout rc=137",
        }
        for other, marker in cases.items():
            with self.subTest(status=other):
                poll = f"printf '%s\\n' {shlex.quote(message)} >&2\nexit {other}"
                completed = self.run_tail(polls=[poll, self.empty_poll()])
                self.assert_finished_attempt(
                    completed, marker=f"bootstrap one-job {marker}", status=other
                )

    def test_runner_output_reaches_the_console_while_a_poll_runs(self):
        release = self.stub / "release"
        poll = "\n".join(
            (
                "printf '%s\\n' 'first line from the runner' >&2",
                f'for _ in $(seq 1 400); do [ -e "{release}" ] && break; sleep 0.05; done',
                "printf '%s\\n' 'last line from the runner' >&2",
                "exit 0",
            )
        )
        process = self.start_tail(polls=[poll])
        try:
            seen = b""
            deadline = time.monotonic() + 20
            while b"first line from the runner" not in seen and time.monotonic() < deadline:
                ready, _, _ = select.select([process.stdout], [], [], 0.2)
                if ready:
                    chunk = os.read(process.stdout.fileno(), 4096)
                    if not chunk:
                        break
                    seen += chunk
            self.assertIn(b"first line from the runner", seen)
            # The poll is still running: the stub waits for a file only this test creates.
            self.assertIsNone(process.poll())
            self.assertFalse(release.exists())
        finally:
            release.write_text("go", encoding="utf-8")
            stdout, _ = process.communicate(timeout=60)
        text = (seen + stdout).decode("utf-8", "replace")
        self.assertIn("last line from the runner", text)
        self.assertEqual(process.returncode, 0)

    def test_every_line_but_the_no_task_line_of_an_empty_poll_reaches_the_console(self):
        window = int(_literal_value("CLAIM_WINDOW_SECONDS"))
        status, message = self.no_task()
        runner_lines = ["level=info msg=\"first\"", "level=info msg=\"second\"", "plain text"]
        poll = "\n".join(
            (
                self.advance(window),
                *(f"printf '%s\\n' {shlex.quote(line)} >&2" for line in runner_lines),
                f"printf '%s\\n' {shlex.quote(message)} >&2",
                f"exit {status}",
            )
        )
        completed = self.run_tail(polls=[poll])
        self.assert_claim_timeout(completed, polls=1, pauses=0)
        console = completed.stdout.splitlines()
        for line in runner_lines:
            self.assertIn(line, console)
        # A claimed job's output is never filtered, even text that imitates the message.
        job = "\n".join(
            (f"printf '%s\\n' {shlex.quote(message)} >&2", "echo 'job output' >&2", "exit 0")
        )
        completed = self.run_tail(polls=[job])
        self.assertIn("job output", completed.stdout.splitlines())

    def test_the_capture_is_private_outside_the_runner_directory_and_removed_at_cleanup(self):
        completed = self.run_tail(polls=[self.empty_poll(advance=int(_literal_value("CLAIM_WINDOW_SECONDS")))])
        self.assertEqual(completed.returncode, 0)
        mode, owner, path = self.read_text("capture-stat").split(" ", 2)
        # Mode 0600 and created by the bootstrap itself (root in production): the job
        # account holds no descriptor to it and cannot open it by its path.
        self.assertEqual(mode, "600")
        self.assertEqual(int(owner), os.getuid())
        capture = Path(path)
        self.assertEqual(capture.parent, self.run_dir)
        self.assertNotIn(self.work, capture.parents)
        self.assertFalse(capture.exists(), "the capture must be removed with the other cleanup")
        # Only the pipeline's own head stage writes it, never the runner by path.
        self.assertNotIn(str(capture), self.read_text("calls"))

    def test_the_console_of_an_idle_worker_parses_as_a_claim_timeout(self):
        from ci_burst.export import parse_console

        window = int(_literal_value("CLAIM_WINDOW_SECONDS"))
        completed = self.run_tail(polls=[self.empty_poll(advance=window - 5)])
        self.assertEqual(completed.returncode, 0)
        console = "STEP mount-options up=9s\nSTEP register up=12s\n" + completed.stdout
        facts = parse_console(console)
        self.assertEqual(facts.steps, ("mount-options", "register", "claim-timeout"))
        self.assertEqual(facts.exit_code, 0)
        self.assertEqual(facts.errors, ())
        self.assertIsNone(facts.job_process)


@unittest.skipUnless(shutil.which("bash"), "the claim loop runs under bash")
class RegistrationWatchTests(TailHarness, unittest.TestCase):
    """Run the shipped poll pipeline with a runner whose registration is gone.

    The runner is a real process, so it gets real signals. Its entry in the fake
    process table names it, and no entry names another process. The uptime is
    virtual: each step of a scenario moves it and then waits a moment, so the
    watcher reads the line at that uptime.
    """

    MARKER = "bootstrap registration-gone: ending the job"
    PREFIX = 'time="2026-01-01T00:00:00Z" level=warning msg="'
    GONE = "unauthenticated: unregistered runner"
    LOG = f'{PREFIX}ReportLog error: {GONE}" task_id=1'
    STATE = f'{PREFIX}ReportState error: {GONE}" task_id=1'
    #: The grace period takes real time, so the runner can end by itself in it.
    REAL_PAUSE = "sleep() { command sleep 1; }"

    def setUp(self):
        super().setUp()
        (self.proc / "500" / "owner").write_text("root", encoding="utf-8")

    def runner(self, *steps, on_term="exit 0"):
        return "\n".join(
            (
                f"trap {shlex.quote(on_term)} TERM",
                'mkdir -p "$PROC_DIR/$$"',
                'printf "%s\\0" "$STUB_DIR/forgejo-runner" one-job > "$PROC_DIR/$$/cmdline"',
                f'printf "PPid:\\t500\\nUid:\\t{self.JOB_UID}\\t{self.JOB_UID}\\t{self.JOB_UID}\\t{self.JOB_UID}\\n"'
                ' > "$PROC_DIR/$$/status"',
                'printf runner > "$PROC_DIR/$$/owner"',
                "at() {",
                '  echo "$1.00 1.00" > "$PROC_DIR/uptime.new"',
                '  mv "$PROC_DIR/uptime.new" "$PROC_DIR/uptime"',
                "}",
                *steps,
                "exit 5",
            )
        )

    @staticmethod
    def each_second(first, last, *lines):
        printed = " ".join(map(shlex.quote, lines))
        return (
            f"for second in $(seq {first} {last}); do\n"
            f"  at $second; printf '%s\\n' {printed} >&2; sleep 0.04\n"
            "done"
        )

    def assert_job_ended(self, completed, marker):
        console = completed.stdout.splitlines()
        self.assertEqual(console.count(self.MARKER), 1)
        self.assertEqual(self.markers(completed), [marker])
        self.assertLess(console.index(self.MARKER), console.index(marker))
        self.assertEqual(len(self.read_lines("calls")), 1)
        self.assertEqual(self.read_text("cleanup"), "cleanup")

    def test_a_lost_registration_ends_the_runner_once(self):
        for line in (self.LOG, self.STATE):
            with self.subTest(line=line):
                completed = self.run_tail(
                    polls=[self.runner(self.each_second(101, 300, line)), self.job_poll()],
                    stubs=self.REAL_PAUSE,
                )
                self.assert_job_ended(completed, "bootstrap one-job completed rc=0")
                # Not before the 30 seconds are over.
                self.assertGreaterEqual(completed.stdout.count(line), 30)

    def test_a_runner_that_ignores_the_first_signal_is_killed(self):
        poll = self.runner(self.each_second(101, 300, self.LOG, self.STATE), on_term="")
        completed = self.run_tail(polls=[poll, self.job_poll()])
        self.assert_job_ended(completed, "bootstrap one-job timeout rc=137")

    def test_no_poll_follows_even_when_the_ended_runner_reads_as_an_empty_poll(self):
        status, message = self.no_task()
        on_term = f'rm -r "$PROC_DIR/$$"; echo {shlex.quote(message)} >&2; exit {status}'
        poll = self.runner(self.each_second(101, 300, self.LOG), on_term=on_term)
        completed = self.run_tail(polls=[poll, self.job_poll()], stubs=self.REAL_PAUSE)
        self.assertEqual(completed.stdout.splitlines().count(self.MARKER), 1)
        self.assertEqual(len(self.read_lines("calls")), 1)
        self.assertEqual(completed.returncode, 0)

    def test_lines_after_the_capture_bound_still_end_the_runner(self):
        flood = f"head -c {int(_literal_value('CAPTURE_LIMIT_BYTES')) * 4} /dev/zero | tr '\\0' x; echo"
        poll = self.runner(flood, self.each_second(101, 300, self.LOG))
        completed = self.run_tail(polls=[poll], stubs=self.REAL_PAUSE)
        self.assert_job_ended(completed, "bootstrap one-job completed rc=0")

    def test_other_output_does_not_end_the_runner(self):
        lost = (self.LOG, self.STATE)
        final = f'{self.PREFIX}uploading final logs failed, but will be retried: {self.GONE}" task_id=1'
        gateway = f'{self.PREFIX}ReportLog error: unavailable: 502 Bad Gateway" task_id=1'
        # A quote inside a message is escaped in this log format.
        quoted = self.PREFIX + self.LOG.replace('"', '\\"') + '"'
        cases = {
            "one line": [self.each_second(101, 101, self.LOG), "at 200; sleep 0.04"],
            "a short burst": [self.each_second(101, 125, *lost), "at 200; sleep 0.04"],
            "many lines at once": [f"for _ in $(seq 200); do echo {shlex.quote(self.LOG)}; done"],
            "two bursts": [self.each_second(101, 120, *lost), self.each_second(135, 154, *lost)],
            "final logs": [self.each_second(101, 160, final)],
            "502": [self.each_second(101, 160, gateway)],
            "quoted text": [self.each_second(101, 160, quoted)],
            "a normal job": [self.each_second(101, 160, 'level=info msg="task 1"')],
        }
        for name, steps in cases.items():
            with self.subTest(name):
                completed = self.run_tail(polls=[self.runner(*steps)])
                self.assert_finished_attempt(
                    completed, marker="bootstrap one-job failed rc=5", status=5
                )
                self.assertNotIn(self.MARKER, completed.stdout)

    def test_a_dead_watcher_does_not_stop_the_runner(self):
        total = int(_literal_value("CAPTURE_LIMIT_BYTES")) * 4
        poll = self.runner(f"head -c {total} /dev/zero | tr '\\0' x", "echo; echo END")
        completed = self.run_tail(polls=[poll], stubs="grep() { return 2; }")
        self.assert_finished_attempt(completed, marker="bootstrap one-job failed rc=5", status=5)
        self.assertIn("END", completed.stdout.splitlines())

    def test_the_marker_changes_no_console_fact(self):
        from ci_burst.export import parse_console

        self.assertEqual(
            BOOTSTRAP.read_text(encoding="utf-8").count(f'echo "{self.MARKER}"'), 1
        )
        for ending in ("completed rc=0", "timeout rc=137"):
            rest = f"STEP job up=99s\nbootstrap one-job {ending}"
            with self.subTest(ending):
                self.assertEqual(
                    parse_console(f"{self.LOG}\n{self.MARKER}\n{rest}"), parse_console(rest)
                )


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "the head needs bash and jq")
class BootstrapHeadTests(unittest.TestCase):
    """Run the shipped bootstrap from its first line to the ptrace block.

    ``PATH`` holds only the stubs and links to harmless tools, so no command here
    can mount, change a firewall or shut the host down.
    """

    TOOLS = ("cat", "chmod", "cut", "date", "jq", "mktemp", "rm", "stat", "tee")
    STUBS = ("chown", "ip6tables", "iptables", "mount", "shutdown", "sync", "systemd-run")
    RULE = "-m owner ! --uid-owner 0 -j REJECT"

    def run_head(self, *, fail="", ipv6=True, url="https://forgejo.example", labels="example:host,other:host"):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("bin", "run", "runner", "proc/net"):
                (root / name).mkdir(parents=True)
            (root / "proc" / "uptime").write_text("12.34 5.67\n", encoding="utf-8")
            if ipv6:
                (root / "proc" / "net" / "if_inet6").touch()
            for tool in self.TOOLS:
                (root / "bin" / tool).symlink_to(shutil.which(tool))
            bodies = dict.fromkeys(self.STUBS, "")
            bodies["aws"] = "echo synthetic-token"
            bodies["curl"] = 'case "$*" in *placement/region) echo eu-north-1 ;; *) echo synthetic-session ;; esac'
            bodies["hostname"] = "echo worker"
            bodies["forgejo-runner"] = f"echo '{{}}' > {root}/runner/.runner"
            for name, body in bodies.items():
                stub = root / "bin" / name
                stub.write_text(
                    f'#!/bin/bash\necho "{name} $*" >> {root}/calls\n{body}\n'
                    f'[ "{name}" != "{fail}" ]\n',
                    encoding="utf-8",
                )
                stub.chmod(0o755)
            paths = {
                "/usr/local/bin/": f"{root}/bin/",
                "/var/lib/forgejo-runner": f"{root}/runner",
                "/dev/ttyS0": f"{root}/console",
                "/proc/": f"{root}/proc/",
                "/run/": f"{root}/run/",
            }
            head = BOOTSTRAP.read_text(encoding="utf-8").partition("\nPTRACE_LIMITED=no\n")[0]
            head = head.replace(FORGE_URL_PLACEHOLDER, url).replace(LABELS_PLACEHOLDER, labels)
            script = root / "head.sh"
            script.write_text(
                re.sub("|".join(map(re.escape, paths)), lambda match: paths[match[0]], head)
                + "\nexit 0\n",
                encoding="utf-8",
            )
            completed = subprocess.run(
                ["/bin/bash", str(script)],
                capture_output=True,
                text=True,
                timeout=30,
                env={"PATH": str(root / "bin")},
            )
            calls = (root / "calls").read_text(encoding="utf-8").splitlines()
            self.assertIn("shutdown -h now", calls, completed.stdout + completed.stderr)
            registers = fail != "curl" and url.startswith("https://") and labels[0] not in "$<"
            self.assertEqual(any("forgejo-runner register" in call for call in calls), registers, calls)
            self.assertEqual(list((root / "run").iterdir()), [], "the token file must be removed")
            return completed, calls, (root / "runner" / ".runner").exists()

    def test_registers_at_the_forge_url_of_the_template(self):
        _, calls, _ = self.run_head()
        self.assertTrue(any(" --instance https://forgejo.example --token " in call for call in calls), calls)

    def test_a_forge_url_that_was_not_filled_in_ends_the_worker_before_registration(self):
        # The placeholder of the file, and the one of the documented publish command.
        for url in (FORGE_URL_PLACEHOLDER, "<base_url>"):
            with self.subTest(url=url):
                completed, _, _ = self.run_head(url=url)
                self.assertRegex(completed.stdout, r"bootstrap exiting rc=[1-9]")

    def test_registers_the_labels_of_the_template(self):
        _, calls, _ = self.run_head()
        self.assertTrue(any(call.endswith(" --labels example:host,other:host --ephemeral") for call in calls), calls)

    def test_labels_that_were_not_filled_in_end_the_worker_before_registration(self):
        # The placeholder of the file, and the one of the documented publish command.
        for labels in (LABELS_PLACEHOLDER, "<labels>"):
            with self.subTest(labels=labels):
                completed, _, _ = self.run_head(labels=labels)
                self.assertRegex(completed.stdout, r"bootstrap exiting rc=[1-9]")

    def test_a_setup_failure_after_registration_removes_the_registration(self):
        for command in ("chown", "iptables", "ip6tables"):
            with self.subTest(command=command):
                completed, _, registered = self.run_head(fail=command)
                self.assertEqual(completed.returncode, 1)
                self.assertIn("bootstrap exiting rc=1", completed.stdout)
                self.assertFalse(registered)

    def test_reads_the_token_in_the_region_of_the_worker(self):
        _, calls, _ = self.run_head()
        reads = [call for call in calls if call.startswith("aws ")]
        self.assertEqual(len(reads), 1, calls)
        self.assertIn("ssm get-parameter --region eu-north-1 --name /ci-burst/runner/registration-token", reads[0])
        self.assertTrue(any("X-aws-ec2-metadata-token: synthetic-session" in call for call in calls), calls)

    def test_a_worker_that_cannot_read_its_region_shuts_down(self):
        completed, calls, _ = self.run_head(fail="curl")
        self.assertEqual(completed.returncode, 1)
        self.assertFalse([call for call in calls if call.startswith("aws ")])

    def test_only_root_reaches_the_metadata_addresses(self):
        ipv4 = [
            f"iptables -I OUTPUT -d {address} {self.RULE}"
            for address in ("169.254.169.254", "169.254.170.2")
        ]
        ipv6 = [f"ip6tables -I OUTPUT -d fd00:ec2::254 {self.RULE}"]
        for enabled, expected in ((True, ipv4 + ipv6), (False, ipv4)):
            with self.subTest(ipv6=enabled):
                completed, calls, _ = self.run_head(ipv6=enabled)
                self.assertEqual(completed.returncode, 0, completed.stdout)
                self.assertEqual([call for call in calls if "tables" in call], expected)
                self.assertIn("STEP register up=12s", completed.stdout)


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "the watcher needs bash and jq")
class SpotWatchTests(unittest.TestCase):
    def test_a_notice_prints_the_marker_then_sets_the_flag_then_signals(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = f"""set -euo pipefail
SPOT_NOTICE={root}/notice RUNNER_UUID=unknown
hostname() {{ echo worker; }}
echo() {{
  # The claim loop ends the watcher once it sees the flag, so the marker comes first.
  case "$1" in bootstrap*) [ ! -e "$SPOT_NOTICE" ] || builtin echo flag-before-marker ;; esac
  builtin echo "$@"
}}
sleep() {{ touch {root}/slept; }}
end_one_job() {{ [ -e "$SPOT_NOTICE" ] && echo flag-then-signal; }}
curl() {{
  case "$*" in *api/token) echo token; return ;; esac
  if [ -e {root}/slept ]; then echo '{{"action":"terminate"}}'; return; fi
  case "$1" in *S*) echo "curl: (22) 404" >&2 ;; esac
  return 22
}}
{_function_snippet("spot_watch")}
spot_watch
"""
            completed = subprocess.run(
                ["/bin/bash", "-c", script], capture_output=True, text=True, timeout=30
            )
            self.assertTrue((root / "slept").exists())
        self.assertEqual(completed.stderr, "")
        self.assertEqual(
            completed.stdout.splitlines(),
            [
                "bootstrap spot-interruption action=terminate host=worker runner=unknown",
                "flag-then-signal",
            ],
        )


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "the watcher needs bash and jq")
class SpotRunnerSignalTests(unittest.TestCase):
    """Run the shipped signal and report functions against a fake process table.

    Each pause takes one second of the fake ``SECONDS`` clock and no real time.
    """

    WORK = "/var/lib/forgejo-runner/.cache/act/0123456789abcdef"
    RUNNER = ("runner", "/usr/local/bin/forgejo-runner", "one-job", "-c", "/etc/forgejo-runner/config.yml")
    WATCH = "spot_watch && report_runner_end"
    EXIT = """cleanup_token() { :; }; remove_registration() { :; }; cleanup_capture() { :; }
sync() { :; }; shutdown() { echo shutdown; }
trap on_exit EXIT
"""
    UIDS = {"root": 0, "runner": 995, "other": 1001}
    #: Processes whose command line contains the name of the runner or its directory.
    OTHERS = {
        10: ("root", "timeout", "600", "runuser", "-u", "runner", "--", *RUNNER[1:]),
        11: ("root", "runuser", "-u", "runner", "--", *RUNNER[1:]),
        12: ("runner", "env", "HOME=/var/lib/forgejo-runner", *RUNNER[1:]),
        13: ("runner", "bash", "-e", f"{WORK}/act/workflow/0.sh"),
        14: ("runner", f"{WORK}/hostexecutor/tool", "one-job"),
        15: ("runner", "/usr/local/bin/forgejo-runner", "validate"),
        17: ("other", *RUNNER[1:]),
    }

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.proc = self.root / "proc"
        self.proc.mkdir()

    def add_process(self, pid, owner, *argv, parent=11, effective=None):
        process = self.proc / str(pid)
        process.mkdir()
        uid = self.UIDS[owner]
        uids = "\t".join(map(str, (uid, uid if effective is None else effective, uid, uid)))
        (process / "status").write_text(f"Name:\tx\nPPid:\t{parent}\nUid:\t{uids}\n", encoding="utf-8")
        (process / "owner").write_text(owner, encoding="utf-8")
        (process / "cmdline").write_bytes(b"".join(arg.encode() + b"\0" for arg in argv))

    def add_others(self):
        for pid, process in self.OTHERS.items():
            self.add_process(pid, *process)

    def run_shell(self, body, *, on_pause=":", on_signal=":"):
        shipped = BOOTSTRAP.read_text(encoding="utf-8").partition("\nend_one_job() {")[2]
        functions = "end_one_job() {" + shipped.partition("\nspot_watch && report_runner_end &")[0]
        functions = functions.replace("/proc/", f"{self.proc}/")
        script = f"""set -euo pipefail
unset SECONDS  # it then holds only what the pauses add
SPOT_NOTICE={self.root}/notice RUNNER_UUID=unknown SECONDS=0
hostname() {{ echo worker; }}
stat() {{ cat "${{@: -1}}/owner"; }}
id() {{ echo {self.UIDS["runner"]}; }}
kill() {{ echo "$*" >> {self.root}/kills; {on_signal}; }}
sleep() {{ SECONDS=$((SECONDS + $1)); echo "$SECONDS" >> {self.root}/pauses; {on_pause}; }}
curl() {{ case "$*" in *api/token) echo token ;; *) echo '{{"action":"terminate"}}' ;; esac; }}
{functions}
{body}
"""
        completed = subprocess.run(
            ["/bin/bash", "-c", script], capture_output=True, text=True, timeout=60
        )
        self.assertEqual(completed.stderr, "")
        return completed.stdout.splitlines()

    def read_lines(self, name):
        path = self.root / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def test_the_signal_goes_to_the_runner_and_not_to_wrappers_or_job_processes(self):
        self.add_others()
        self.add_process(42, *self.RUNNER)
        self.assertEqual(self.run_shell("end_one_job; echo rc=$? pid=$RUNNER_PID"), ["rc=0 pid=42"])
        self.assertEqual(self.read_lines("kills"), ["-TERM 42"])

    def test_without_a_runner_nothing_is_signalled(self):
        self.add_others()
        self.assertEqual(self.run_shell("end_one_job || echo rc=$?"), ["rc=1"])
        self.assertEqual(self.read_lines("kills"), [])

    def test_a_runner_that_starts_after_the_notice_is_signalled_and_reported(self):
        self.add_process(13, *self.OTHERS[13])
        self.add_process(42, *self.RUNNER)
        (self.proc / "42").rename(self.root / "later")
        output = self.run_shell(
            self.WATCH,
            on_pause=f'[ "$SECONDS" -ne 3 ] || mv {self.root}/later {self.proc}/42',
            on_signal=f"rm -r {self.proc}/42",
        )
        self.assertEqual(self.read_lines("kills"), ["-TERM 42"])
        self.assertEqual(self.read_lines("pauses"), ["1", "2", "3"])
        self.assertEqual(output[1:], ["bootstrap spot-runner outcome=ended"])

    def test_a_copy_of_the_runner_below_the_runner_or_without_a_parent_is_not_the_runner(self):
        # The runner's own child has the same command line until it starts its program.
        self.add_process(42, *self.RUNNER)
        self.add_process(43, *self.RUNNER, parent=42)
        self.add_process(44, *self.RUNNER, parent=1)
        self.add_process(45, *self.RUNNER)
        (self.proc / "45" / "status").write_text("Name:\tx\n", encoding="utf-8")
        self.assertEqual(self.run_shell("end_one_job; echo pid=$RUNNER_PID"), ["pid=42"])
        self.assertEqual(self.read_lines("kills"), ["-TERM 42"])

    def test_leftover_processes_of_the_job_are_killed_until_the_runner_ends(self):
        self.add_others()
        self.add_process(1, "runner", "init")
        self.add_process(42, *self.RUNNER)
        self.add_process(50, "runner", "sleep", "900")
        # A program with the rights of another account is not a process of this account.
        self.add_process(51, "runner", "setuid-root", effective=0)
        self.add_process(60, "runner", "late")
        (self.proc / "60").rename(self.root / "late")
        output = self.run_shell(
            self.WATCH,
            on_pause=f'[ "$SECONDS" -ne 6 ] || mv {self.root}/late {self.proc}/60',
            on_signal=f'[ "$1" != -KILL ] || rm -r "{self.proc}/$2"; [ "$2" != 60 ] || rm -r {self.proc}/42',
        )
        self.assertEqual(output[1:], ["bootstrap spot-runner outcome=ended"])
        first = [f"-KILL {pid}" for pid in (12, 13, 14, 15, 50)]
        self.assertEqual(self.read_lines("kills"), ["-TERM 42", *first, "-KILL 60"])
        # The first pass comes 5 seconds after the signal, the next one each second.
        self.assertEqual(self.read_lines("pauses"), ["1", "2", "3", "4", "5", "6", "7"])

    def test_a_runner_that_ends_in_the_first_seconds_causes_no_leftover_pass(self):
        self.add_process(42, *self.RUNNER)
        self.add_process(50, "runner", "sleep", "900")
        output = self.run_shell(
            self.WATCH,
            on_pause=f'[ "$SECONDS" -ne 5 ] || rm -r {self.proc}/42',
        )
        self.assertEqual(output[1:], ["bootstrap spot-runner outcome=ended"])
        self.assertEqual(self.read_lines("kills"), ["-TERM 42"])

    def test_an_account_that_cannot_be_looked_up_or_is_root_kills_nothing(self):
        for lookup in ("return 1", "echo 0"):
            with self.subTest(lookup=lookup):
                self.proc = self.root / lookup.replace(" ", "-")
                self.proc.mkdir()
                self.add_process(42, *self.RUNNER)
                self.add_process(50, "runner", "sleep", "900")
                self.add_process(70, "root", "sshd")
                output = self.run_shell(f"id() {{ {lookup}; }}; spot_watch && report_runner_end")
                self.assertEqual(output[1:], ["bootstrap spot-runner outcome=running"])
                self.assertEqual(set(self.read_lines("kills")), {"-TERM 42"})

    @unittest.skipUnless(shutil.which("setsid"), "the child needs its own session")
    def test_a_child_in_its_own_process_group_that_holds_the_output_is_ended(self):
        # Real processes: the pipe closes only when the child ends. The table is a
        # fake one that names only this child, so no other process can be signalled.
        child = subprocess.Popen(
            ["bash", "-c", "setsid sleep 60 & echo $!"], stdout=subprocess.PIPE, text=True
        )
        self.addCleanup(child.stdout.close)
        pid = int(child.stdout.readline())
        child.wait(10)
        self.add_process(42, *self.RUNNER)
        self.add_process(pid, "runner", "sleep", "60")
        output = self.run_shell(
            self.WATCH,
            on_signal=f'[ "$*" != "-KILL {pid}" ] || {{ builtin kill -KILL {pid}; rm -r {self.proc}/42; }}',
        )
        self.assertEqual(output[1:], ["bootstrap spot-runner outcome=ended"])
        ready, _, _ = select.select([child.stdout], [], [], 10)
        self.assertTrue(ready, "the output must close")
        self.assertEqual(child.stdout.read(), "")

    def test_the_watcher_ends_inside_the_window(self):
        with self.subTest("the runner never starts"):
            self.add_process(50, "runner", "sleep", "900")
            output = self.run_shell("spot_watch && report_runner_end || echo rc=$?")
            self.assertEqual(self.read_lines("kills"), [])
            shutil.rmtree(self.proc / "50")
            self.assertEqual(output[1:], ["rc=1"])
            self.assertEqual(self.read_lines("pauses")[-1], "120")
        (self.root / "pauses").unlink()
        with self.subTest("the runner does not end"):
            self.add_process(42, *self.RUNNER)
            output = self.run_shell(self.WATCH)
            self.assertEqual(output[1:], ["bootstrap spot-runner outcome=running"])
            self.assertEqual(self.read_lines("pauses")[-1], "110")
            self.assertEqual(self.read_lines("kills"), ["-TERM 42"])

    def test_the_exit_trap_waits_for_the_outcome(self):
        # The runner can end within milliseconds, and the bootstrap then exits. The
        # exit trap must not end the watcher between the signal and its report.
        self.add_process(42, *self.RUNNER)
        body = f"""{_function_snippet("on_exit")}
{self.EXIT}sleep() {{ command sleep 0.2; }}
kill() {{
  [ "$1" = -TERM ] || {{ builtin kill "$@"; return; }}
  rm -r {self.proc}/42; touch {self.root}/signalled; command sleep 0.5
}}
{self.WATCH} & SPOT_WATCH_PID=$!
until [ -e {self.root}/signalled ]; do command sleep 0.02; done"""
        self.assertEqual(
            self.run_shell(body)[1:],
            ["bootstrap spot-runner outcome=ended", "bootstrap exiting rc=0", "shutdown"],
        )

    def test_the_exit_trap_ends_a_watcher_that_has_no_notice(self):
        body = f"""{_function_snippet("on_exit")}
{self.EXIT}unset -f kill
curl() {{ return 22; }}
sleep() {{ touch {self.root}/slept; command sleep 30 > /dev/null 2>&1; }}
{self.WATCH} & SPOT_WATCH_PID=$!
until [ -e {self.root}/slept ]; do command sleep 0.02; done"""
        started = time.monotonic()
        self.assertEqual(self.run_shell(body), ["bootstrap exiting rc=0", "shutdown"])
        self.assertLess(time.monotonic() - started, 10)

    def test_the_outcome_marker_changes_no_console_fact(self):
        from ci_burst.export import parse_console

        script = BOOTSTRAP.read_text(encoding="utf-8")
        self.assertIn("spot_watch && report_runner_end &", script)
        self.assertEqual(script.count('echo "bootstrap spot-runner outcome=$outcome"'), 1)
        notice = "bootstrap spot-interruption action=terminate host=worker runner=unknown"
        rest = "bootstrap one-job completed rc=0\nbootstrap exiting rc=0"
        expected = parse_console(f"{notice}\n{rest}")
        self.assertEqual(expected.spot_interruption, ("terminate", "worker", None))
        for outcome in ("ended", "running"):
            with self.subTest(outcome=outcome):
                marker = f"bootstrap spot-runner outcome={outcome}"
                self.assertEqual(parse_console(f"{notice}\n{marker}\n{rest}"), expected)


@unittest.skipUnless(shutil.which("bash"), "the survival check runs under bash")
class JobAccountAliveTests(unittest.TestCase):
    """Run the shipped survival check against a stubbed process table.

    The check reads ``Uid:`` from ``/proc/<pid>/status``, not the ownership of the
    ``/proc/<pid>`` directory: a process that cleared its dumpable flag has a
    root-owned directory but keeps its real credentials in ``status``.
    """

    UID = 4242

    def alive(self, processes, *, uid_lookup_fails=False):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory) / "proc"
            for pid, status in processes.items():
                (proc / str(pid)).mkdir(parents=True)
                if status is not None:
                    (proc / str(pid) / "status").write_text(status, encoding="utf-8")
            snippet = _function_snippet("job_account_alive").replace("/proc/", f"{proc}/")
            lookup = "return 1" if uid_lookup_fails else f"printf '%s\\n' {self.UID}"
            script = (
                "set -euo pipefail\n"
                f"id() {{ {lookup}; }}\n"
                + snippet
                + "\nif job_account_alive; then echo alive; else echo none; fi\n"
            )
            done = subprocess.run(
                ["bash", "-c", script], capture_output=True, text=True, timeout=30
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stderr, "")
            return done.stdout.strip()

    @staticmethod
    def status(real, effective=None, saved=None, filesystem=None):
        effective = real if effective is None else effective
        saved = real if saved is None else saved
        filesystem = effective if filesystem is None else filesystem
        return (
            f"Name:\tstub\nUid:\t{real}\t{effective}\t{saved}\t{filesystem}\n"
            "Gid:\t0\t0\t0\t0\n"
        )

    def test_a_process_of_the_job_account_is_found(self):
        self.assertEqual(self.alive({1: self.status(0), 20: self.status(self.UID)}), "alive")

    def test_any_one_of_the_four_credentials_of_the_job_account_counts(self):
        # The process may hold the uid in only one field, for example after a setuid
        # call, so each of the real, effective, saved and filesystem uids is enough.
        uid = self.UID
        fields = {
            "real": self.status(uid, 0, 0, 0),
            "effective": self.status(0, uid, 0, 0),
            "saved": self.status(0, 0, uid, 0),
            "filesystem": self.status(0, 0, 0, uid),
        }
        for name, status in fields.items():
            with self.subTest(field=name):
                self.assertEqual(self.alive({1: self.status(0), 20: status}), "alive")
        self.assertEqual(self.alive({1: self.status(0), 20: self.status(0, 0, 0, 0)}), "none")

    def test_other_accounts_and_unreadable_entries_do_not_count(self):
        table = {
            1: self.status(0),
            2: self.status(self.UID + 1),
            3: None,  # a process that vanished between the listing and the read
            4: "Name:\tstub\nState:\tS (sleeping)\n",  # no credentials line
        }
        self.assertEqual(self.alive(table), "none")

    def test_a_process_table_that_cannot_be_read_counts_as_alive(self):
        # No readable credentials line anywhere means the check proved nothing, and a
        # doubt ends the claim loop. An entry that vanished or has no credentials line
        # is not a readable table.
        self.assertEqual(self.alive({}), "alive")
        self.assertEqual(self.alive({3: None, 4: "Name:\tstub\n"}), "alive")

    def test_a_job_account_uid_that_cannot_be_looked_up_counts_as_alive(self):
        # Without the uid nothing can be ruled out, so the loop must end.
        self.assertEqual(self.alive({1: self.status(0)}, uid_lookup_fails=True), "alive")


@unittest.skipUnless(shutil.which("bash"), "the deadline check runs under bash")
class ClaimDeadlineTests(unittest.TestCase):
    """Run the shipped deadline check against a stubbed clock and uptime.

    The deadline has passed when the time is at or after it or when too little
    time is left for a job. A clock or an uptime that cannot be read counts as
    passed, so a doubt ends the claim loop.
    """

    DEADLINE = 1_000_300

    def passed(self, clock, uptime="echo 100"):
        script = (
            "set -euo pipefail\n"
            f"CLAIM_DEADLINE={self.DEADLINE}\n"
            f"{_literal_line('JOB_END_UPTIME_SECONDS')}\n"
            f"date() {{ {clock}; }}\n"
            f"uptime_seconds() {{ {uptime}; }}\n"
            + _function_snippet("claim_deadline_passed")
            + "\nif claim_deadline_passed; then echo passed; else echo open; fi\n"
        )
        done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def test_the_deadline_has_passed_at_and_after_it_and_not_before(self):
        for now, expected in (
            (self.DEADLINE - 300, "open"),
            (self.DEADLINE - 1, "open"),
            (self.DEADLINE, "passed"),
            (self.DEADLINE + 1, "passed"),
            (self.DEADLINE + 3600, "passed"),
        ):
            with self.subTest(now=now):
                self.assertEqual(self.passed(f"printf '%s\\n' {now}"), expected)

    def test_a_clock_that_cannot_be_read_counts_as_passed(self):
        self.assertEqual(self.passed("return 1"), "passed")
        self.assertEqual(self.passed("printf 'garbled\\n'"), "passed")
        self.assertEqual(self.passed("printf '\\n'"), "passed")

    def test_the_window_closes_while_a_minute_is_left_for_a_job(self):
        # A timeout value of 0 disables `timeout`, and a negative one fails the poll.
        limit = int(_literal_value("JOB_END_UPTIME_SECONDS")) - 60
        for uptime, expected in (
            (f"echo {limit - 1}", "open"),
            (f"echo {limit}", "passed"),
            (f"echo {limit + 60}", "passed"),
            ("return 1", "passed"),
            ("echo garbled", "passed"),
        ):
            with self.subTest(uptime=uptime):
                self.assertEqual(self.passed(f"echo {self.DEADLINE - 1}", uptime), expected)


@unittest.skipUnless(shutil.which("bash"), "the cleanup runs under bash")
class CleanupCaptureTests(unittest.TestCase):
    def run_cleanup(self, capture_path):
        script = (
            "set -euo pipefail\n"
            f"CAPTURE={shlex.quote(capture_path)}\n"
            + _function_snippet("cleanup_capture")
            + "\ncleanup_capture\necho done\n"
        )
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)

    def test_the_capture_is_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            capture = Path(directory) / "runner-capture.abc"
            capture.write_text("Error: no task received\n", encoding="utf-8")
            done = self.run_cleanup(str(capture))
            self.assertEqual((done.returncode, done.stdout.strip()), (0, "done"), done.stderr)
            self.assertFalse(capture.exists())

    def test_an_unset_capture_removes_nothing_and_cannot_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            bystander = Path(directory) / "bystander"
            bystander.write_text("kept", encoding="utf-8")
            done = self.run_cleanup("")
            self.assertEqual((done.returncode, done.stdout.strip()), (0, "done"), done.stderr)
            self.assertTrue(bystander.exists())

    def test_a_capture_that_cannot_be_removed_cannot_stop_the_trap(self):
        # A failing command inside the EXIT trap would skip the sync and the shutdown.
        with tempfile.TemporaryDirectory() as directory:
            blocked = Path(directory) / "runner-capture.abc"
            blocked.mkdir()
            (blocked / "inner").write_text("x", encoding="utf-8")
            done = self.run_cleanup(str(blocked))
            self.assertEqual((done.returncode, done.stdout.strip()), (0, "done"), done.stderr)


if __name__ == "__main__":
    unittest.main()
