"""``deploy/ci-burst-image-refresh.py`` through ``main``, with a fake podman and a temporary tree."""

import contextlib
import fcntl
import functools
import importlib.util
import io
import json
import os
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import write_config
from test_worker_image import HAS_SDK, OWNER, FakeEc2, worker_image

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "ci-burst-image-refresh.py"
spec = importlib.util.spec_from_file_location("image_refresh", SCRIPT)
image_refresh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(image_refresh)

TOML = 'deployment = "example"\nworkers = 1\n[aws]\nlaunch_template_version = 3\n'
MOVED = TOML.replace("launch_t", "# worker_image.py promoted 3 to 4\nlaunch_t").replace("version = 3", "version = 4")
HOUR = 3600


class Podman:
    """``worker_image.py`` in a container: it reports ``digest`` and moves the pin of the work copy."""

    def __init__(self):
        self.calls = []
        self.digest, self.matches, self.check_exit = "a", False, 0
        self.version, self.build_exit, self.prune_exit, self.promote_exit = 4, 0, 0, 0
        self.during = {}

    def __call__(self, argv, **_):
        self.calls.append(argv)
        if argv[1] == "stop":
            return subprocess.CompletedProcess(argv, 0)
        command = argv[argv.index("/work/deployment.toml") + 1 :]
        work = Path(next(word for word in argv if word.endswith(":/work:rw")).removesuffix(":/work:rw"))
        step = "check" if "--check" in command else "build" if command[0] == "refresh" else command[0]
        self.during.get(step, lambda: None)()
        if step == "check":
            report = json.dumps({"inputs_sha256": self.digest, "matches": self.matches})
            return subprocess.CompletedProcess(argv, self.check_exit, f"{report}\n")
        if step == "prune":
            return subprocess.CompletedProcess(argv, self.prune_exit)
        copy = work / "deployment.toml"
        version = self.version if step == "build" else int(command[1])
        if version:
            copy.write_text(re_pin(copy.read_text(), version))
        return subprocess.CompletedProcess(argv, self.build_exit if step == "build" else self.promote_exit, "")

    def builds(self):
        return sum(1 for argv in self.calls if "--no-prune" in argv)

    def prunes(self):
        return sum(1 for argv in self.calls if argv[-4:] == ["prune", "--keep", "1", "--apply"])


def re_pin(text, version):
    head, _, _ = text.partition("launch_template_version = ")
    return f"{head}launch_template_version = {version}\n"


class ImageRefreshTests(unittest.TestCase):
    def setUp(self):
        chown = mock.patch.object(image_refresh.os, "chown")
        self.chown = chown.start()
        self.addCleanup(chown.stop)
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        self.reset()

    def reset(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.live = self.root / "deployment.toml"
        self.live.write_text(TOML)
        self.live.chmod(0o640)
        self.inputs = self.root / "inputs.json"
        self.inputs.write_text("{}")
        self.state_file = self.root / "state" / "state.json"
        self.metrics = self.root / "refresh.prom"
        self.podman, self.output = Podman(), ""

    def refresh(self, hour=0, *options):
        argv = ["--config", str(self.live), "--inputs", str(self.inputs), "--credentials", str(self.root / "aws"),
                "--state-dir", str(self.root / "state"), "--metrics", str(self.metrics), "--lock-wait", "0", *options]
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = image_refresh.main(argv, run=self.podman, now=lambda: 1_000_000 + hour * HOUR)
        self.output = output.getvalue()
        return code

    def state(self):
        return json.loads(self.state_file.read_text())

    def assert_result(self, result):
        self.assertEqual(self.state()["result"], result, self.output)
        self.assertIn(f'ci_burst_image_refresh_last_result{{deployment="example",result="{result}"}} 1\n',
                      self.metrics.read_text())

    def test_one_run(self):
        def edit(old, new):
            return lambda: self.live.write_text(self.live.read_text().replace(old, new))

        def hold_lock():
            handle = open(self.live, "rb")
            self.addCleanup(handle.close)
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)  # never hang the suite

        def stop():
            os.kill(os.getpid(), signal.SIGTERM)

        def refused():
            raise OSError("synthetic refusal")

        # name: fake settings, hook by step, result, builds, live file afterwards
        cases = {
            "equal inputs": ({"matches": True}, {}, "current", 0, TOML),
            "changed inputs": ({}, {}, "promoted", 1, MOVED),
            "a snapshot stayed": ({"build_exit": 1}, {}, "promoted", 1, MOVED),
            "a snapshot stayed in the prune": ({"prune_exit": 1}, {}, "promoted", 1, MOVED),
            "the prune did not run": ({"prune_exit": 125}, {}, "failed", 0, TOML),
            "failed canary": ({"build_exit": 1, "version": None}, {}, "failed", 1, TOML),
            "failed check": ({"check_exit": 1}, {}, "failed", 0, TOML),
            "another setting changed": ({}, {"build": edit("workers = 1", "workers = 2")}, "promoted", 1,
                                        MOVED.replace("workers = 1", "workers = 2")),
            "the pin moved": ({}, {"build": edit("version = 3", "version = 9")}, "failed", 1, re_pin(TOML, 9)),
            "the lock stays busy": ({}, {"build": hold_lock}, "failed", 1, TOML),
            "a writer without the lock": ({}, {"promote": edit("workers = 1", "workers = 2")}, "failed", 1,
                                          TOML.replace("workers = 1", "workers = 2")),
            "promote does not start": ({}, {"promote": refused}, "failed", 1, TOML),
            "promote refuses": ({"promote_exit": 1}, {}, "failed", 1, TOML),
            "stopped": ({}, {"build": stop}, "failed", 1, TOML),
        }
        for name, (settings, during, result, builds, live) in cases.items():
            with self.subTest(case=name):
                self.reset()
                vars(self.podman).update(settings, during=during)
                code = self.refresh()
                self.assert_result(result)
                self.assertEqual(code, 1 if result == "failed" else 0)
                self.assertEqual(self.podman.builds(), builds)
                self.assertEqual(self.podman.prunes(), self.state()["builds"])  # only for an attempt
                self.assertEqual(self.live.read_text(), live)
                self.assertEqual(self.live.stat().st_mode & 0o7777, 0o640)
                promoted = result == "promoted"
                self.assertEqual(self.state()["promoted_digest"], "a" if promoted else None)
                if not settings.get("check_exit"):
                    matches = int(promoted or result == "current")
                    self.assertIn(f'matches{{deployment="example"}} {matches}\n', self.metrics.read_text())
                stops = [argv for argv in self.podman.calls if argv[1] == "stop"]
                self.assertEqual(stops, [["podman", "stop", "--ignore", "--time", "180", "ci-burst-image-refresh"]]
                                 if name == "stopped" else [])

    def change_after(self, step, change):
        """Let ``change`` replace the file in the work directory after this step of the container."""
        podman = self.podman

        def run(argv, **options):
            done = podman(argv, **options)
            if step in argv:
                change(self.root / "state" / ("rollback" if "--rollback" in argv else "work") / "deployment.toml")
            return done

        self.podman = run
        return podman

    def test_no_file_of_the_container_is_published(self):
        def text(content):
            return lambda path: path.write_text(content)

        def link(path):
            other = self.root / "other.toml"
            other.write_text(re_pin(TOML, 4))
            path.unlink()
            path.symlink_to(other)

        def fifo(path):
            path.unlink()
            os.mkfifo(path)

        def endless(path):
            os.truncate(path, 1 << 40)  # sparse; a read without a limit runs out of memory

        changed = TOML.replace("workers = 1", "workers = 9")
        limit = 1024 * 1024
        # what the container leaves, and whether the host can read the new version from it
        cases = {
            "other keys": (text(re_pin(changed, 4)), True),
            "the largest file": (text(re_pin(TOML, 4).ljust(limit, "#")), True),
            "an oversized file": (text(re_pin(TOML, 4).ljust(limit + 1, "#")), False),
            "an endless file": (endless, False),
            "a link": (link, False),
            **{f"the pin {pin}": (text(re_pin(TOML, pin)), False) for pin in ("true", "0", "-4", "4.0", '"4"')},
            "a FIFO": (fifo, False),
        }
        signal.signal(signal.SIGALRM, signal.default_int_handler)  # never hang the suite
        self.addCleanup(signal.signal, signal.SIGALRM, signal.SIG_DFL)
        self.addCleanup(signal.alarm, 0)
        for step in ("--no-prune", "promote"):
            for name, (change, readable) in cases.items():
                with self.subTest(step=step, case=name):
                    self.reset()
                    podman = self.change_after(step, change)
                    signal.alarm(20)
                    self.refresh()
                    promoted = readable or step == "promote"
                    self.assert_result("promoted" if promoted else "failed")
                    self.assertEqual(self.live.read_text(), MOVED if promoted else TOML)
                    self.assertEqual("promote" in podman.calls[-1], promoted)
                    if name == "a FIFO" and not promoted:
                        self.assertIn("not a regular file", self.output)

    def test_a_pin_that_is_not_one_plain_line_is_refused(self):
        quoted = TOML.replace("launch_template_version", '"launch_template_version"')
        decoy = 'note = """\nlaunch_template_version = 3\n"""\n'
        for name, live in (("no line", quoted), ("two lines", decoy + TOML), ("another line", decoy + quoted)):
            with self.subTest(case=name):
                self.live.write_text(live)
                self.assertEqual(self.refresh(0, "--rollback", "2"), 1)
                self.assertIn("not one plain line", self.output)
                self.assertEqual(self.live.read_text(), live)

    def test_the_pin_pattern_is_that_of_worker_image(self):
        self.assertEqual(image_refresh.PIN_LINE, worker_image.PIN_LINE)

    @unittest.skipUnless(HAS_SDK, "boto3 is not installed")
    def test_the_live_file_gets_the_bytes_that_worker_image_writes(self):
        self.live = write_config(self.root)
        plain = self.live.read_text().replace("launch_template_version = 3", "  launch_template_version = 3  # the pin")
        self.live.write_text(f"# kept\r\n{plain}", newline="")
        before, written = self.live.read_bytes(), []
        ec2 = FakeEc2()
        ec2.images = [{"ImageId": "ami-next", "State": "available", "Tags": [OWNER]}]

        def promote(path):
            path.write_bytes(self.live.read_bytes())
            command = podman.calls[-1][podman.calls[-1].index("promote") :]
            with mock.patch("signal.signal"):
                self.assertEqual(worker_image.main(["--config", str(path), *command], ec2=ec2, environ={}), 0)
            written.append(path.read_bytes())
            path.write_bytes(written[-1] + b"# not for the live file\n")

        podman = self.change_after("promote", promote)
        self.assertEqual(self.refresh(), 0, self.output)
        self.assertEqual(self.live.read_bytes(), written[0])
        self.assertIn(b"# worker_image.py promoted 3 to 4\n", written[0])
        self.assertEqual(self.refresh(1, "--rollback", "3"), 0, self.output)
        self.assertEqual(self.live.read_bytes(), written[1])
        self.assertEqual(written[1], before)

    def test_limits_hold_and_reset(self):
        # hour, inputs digest, canary passes, result
        steps = (
            (0, "a", False, "failed"),
            (5.9, "a", False, "waiting"),
            (6, "a", False, "failed"),
            (24, "a", False, "waiting"),  # two builds for one digest
            (25, "b", True, "promoted"),  # the count restarts
            (26, "a", True, "waiting"),  # the time between builds does not
            (32, "a", True, "promoted"),
            (40, "b", True, "promoted"),  # only the last promoted digest holds
            (48, "b", True, "held"),  # after a rollback: the fake reports no match
        )
        for hour, digest, passes, result in steps:
            with self.subTest(hour=hour):
                self.live.write_text(TOML)  # the rollback of an earlier promotion
                self.podman.digest = digest
                self.podman.version, self.podman.build_exit = (4, 0) if passes else (None, 1)
                self.refresh(hour)
                self.assert_result(result)
        self.assertEqual((self.podman.builds(), self.podman.prunes()), (5, 5))
        self.state_file.unlink()
        self.refresh(49)
        self.assert_result("promoted")

    def test_the_live_lock_covers_the_prune_and_not_the_build(self):
        steps = []

        def probe(step):
            with open(self.live, "rb") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    steps.append((step, "free"))
                except BlockingIOError:
                    steps.append((step, "locked"))

        self.podman.during = {step: functools.partial(probe, step) for step in ("check", "prune", "build", "promote")}
        self.refresh()
        self.assertEqual(steps, [("check", "locked"), ("prune", "locked"), ("build", "free"), ("promote", "locked")])

    def test_a_busy_lock_at_the_start_counts_no_attempt(self):
        self.podman.matches = True
        self.refresh()
        with open(self.live, "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.refresh(7), 1)
        self.assert_result("failed")
        self.assertEqual((self.state()["builds"], self.state()["last_check"]), (0, 1_000_000))
        self.assertEqual(len(self.podman.calls), 1)

    def test_a_killed_run_has_its_attempt_on_disk(self):
        def kill():
            self.assert_result("unfinished")
            self.assertEqual(self.state()["builds"], 1)
            raise KeyboardInterrupt  # no handler of the program sees it, as with SIGKILL

        self.podman.during["build"] = kill
        with self.assertRaises(KeyboardInterrupt):
            self.refresh()
        self.podman.during = {}
        self.refresh(1)
        self.assert_result("waiting")
        self.assertEqual(self.state()["builds"], 1)

    def test_a_rollback_beside_a_build_touches_only_the_live_pin(self):
        self.refresh()
        state, build = self.state_file.read_text(), self.root / "state" / "work"
        build.mkdir()
        with open(self.root / "state" / "lock", "ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # a scheduled run is at work
            self.assertEqual(self.refresh(1, "--rollback", "3"), 0, self.output)
        self.assertEqual(self.live.read_text(), TOML)
        self.assertEqual(self.state_file.read_text(), state)
        self.assertTrue(build.is_dir())
        argv = self.podman.calls[-1]
        self.assertEqual(argv[-3:], ["promote", "3", "--rollback"])
        self.assertEqual(argv[argv.index("--name") + 1], "ci-burst-image-refresh-rollback")
        volumes = [argv[i + 1] for i, word in enumerate(argv) if word == "--volume"]
        self.assertEqual(volumes[0], f"{self.root / 'state' / 'rollback'}:/work:rw")
        self.assertEqual(len(volumes), 2)
        self.refresh(7)
        self.assert_result("held")

    def test_a_rollback_during_a_build_stops_its_pin_but_not_the_new_inputs(self):
        self.refresh()
        self.podman.digest, self.podman.version = "b", 5
        self.podman.during["build"] = lambda: self.refresh(7, "--rollback", "3")
        self.refresh(7)
        self.assert_result("failed")
        self.assertEqual(self.live.read_text(), TOML)
        self.podman.during = {}
        self.refresh(14)
        self.assert_result("promoted")

    def test_a_refused_rollback_changes_nothing(self):
        def refuse():
            raise OSError("synthetic refusal")

        for name, settings in (("not started", {"during": {"promote": refuse}}), ("refused", {"promote_exit": 1})):
            with self.subTest(case=name):
                self.reset()
                vars(self.podman).update(settings)
                self.assertEqual(self.refresh(0, "--rollback", "2"), 1)
                self.assertEqual(self.live.read_text(), TOML)

    def test_a_failed_rename_restores_the_promoted_digest(self):
        replace, recorded = os.replace, []

        def refuse_live(source, target):
            if Path(target) == self.live:
                recorded.append(self.state()["promoted_digest"])
                raise OSError("synthetic")
            replace(source, target)

        with mock.patch.object(image_refresh.os, "replace", refuse_live):
            self.refresh()
        self.assertEqual(recorded, ["a"])  # on disk before the rename
        self.assert_result("failed")
        self.assertIsNone(self.state()["promoted_digest"])
        self.assertEqual(self.live.read_text(), TOML)

    def test_a_lock_on_a_replaced_file_does_not_count(self):
        flock = fcntl.flock

        def replace_first(handle, operation):
            if handle.name == str(self.live):
                other = self.root / "other"
                other.write_text(TOML)
                os.replace(other, self.live)
            flock(handle, operation)

        with mock.patch.object(image_refresh.fcntl, "flock", replace_first):
            self.refresh()
        self.assert_result("failed")
        self.assertEqual(self.live.read_text(), TOML)

    def test_missing_inputs_alert_only_after_a_check(self):
        self.inputs.unlink()
        self.assertEqual(self.refresh(), 0)
        self.assert_result("no_inputs")
        self.assertNotIn("timestamp", self.metrics.read_text())
        self.assertNotIn("matches", self.metrics.read_text())
        self.inputs.write_text("{}")
        self.podman.matches = True
        self.refresh(1)
        self.inputs.unlink()
        self.assertEqual(self.refresh(2), 1)
        self.assert_result("failed")
        self.assertIn(f'last_check_timestamp_seconds{{deployment="example"}} {1_000_000 + HOUR}\n',
                      self.metrics.read_text())

    def test_a_failed_check_keeps_the_time_of_the_mismatch_and_of_the_last_check(self):
        self.podman.version = None
        self.refresh()
        self.podman.check_exit = 1
        self.refresh(7)
        self.assert_result("failed")
        text = self.metrics.read_text()
        self.assertIn('last_check_timestamp_seconds{deployment="example"} 1000000\n', text)
        self.assertIn('mismatch_since_timestamp_seconds{deployment="example"} 1000000\n', text)
        self.podman.check_exit = 0
        self.refresh(8)
        self.assertEqual((self.state()["mismatch_since"], self.state()["last_check"]), (1_000_000, 1_000_000 + 8 * HOUR))

    def test_an_unreadable_state_or_toml_starts_nothing(self):
        self.podman.matches = True
        self.refresh()
        good, check = self.state_file.read_text(), 'last_check_timestamp_seconds{deployment="example"} 1000000\n'
        for name, path, content in (("state", self.state_file, "{"), ("state keys", self.state_file, "{}"),
                                    ("toml", self.live, "not toml")):
            with self.subTest(case=name):
                self.state_file.write_text(good)
                self.live.write_text(TOML)
                path.write_text(content)
                calls = len(self.podman.calls)
                self.assertEqual(self.refresh(1), 1)
                self.assertEqual(len(self.podman.calls), calls)
                self.assertIn('result="failed"', self.metrics.read_text())
                self.assertIn(check, self.metrics.read_text())
                if path == self.state_file:
                    self.assertEqual(path.read_text(), content)  # kept, so the limits stay

    def test_a_second_run_changes_nothing(self):
        (self.root / "state").mkdir()
        with open(self.root / "state" / "lock", "wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.refresh(), 0)
        self.assertEqual(self.podman.calls, [])
        self.assertFalse(self.state_file.exists())
        self.assertFalse(self.metrics.exists())

    def test_the_containers_get_the_work_directory_and_the_image_credential_only(self):
        with mock.patch.object(image_refresh.os, "fchown", wraps=os.fchown) as fchown:
            self.refresh()
        work = self.root / "state" / "work"
        self.assertEqual(len(self.podman.calls), 4)
        for argv in self.podman.calls:
            volumes = [argv[i + 1] for i, word in enumerate(argv) if word == "--volume"]
            self.assertEqual(volumes, [f"{work}:/work:rw", f"{self.root / 'aws'}:/etc/ci-burst/aws:ro"])
            self.assertEqual(argv[argv.index("--network") + 1], "ci-burst")
            self.assertIn("--read-only", argv)
            self.assertTrue(argv[argv.index("--tmpfs") + 1].startswith("/tmp:"))
            for absent in ("--env", "--env-file", "--mount", "--privileged"):
                self.assertNotIn(absent, argv)
        for path in (work, work / "inputs.json", work / "deployment.toml"):
            self.chown.assert_any_call(path, 10001, 10001)
        owner = self.live.stat()
        fchown.assert_called_once_with(mock.ANY, owner.st_uid, owner.st_gid)
        self.assertFalse(work.exists())
        self.assertRegex(self.output, r"--lock-wait 0 --rollback 3\n")


if __name__ == "__main__":
    unittest.main()
