"""``deploy/ci-burst-pause.py`` through ``main``, with a fake podman and systemctl and a temporary directory."""

import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from ci_burst import pause

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("pause_program", ROOT / "deploy" / "ci-burst-pause.py")
program = importlib.util.module_from_spec(spec)
spec.loader.exec_module(program)

NOW = 1_800_000_000
MOUNT = "/var/lib/ci-burst-pause:/var/lib/ci-burst-pause:ro"


def at(seconds, offset=0):
    return datetime.fromtimestamp(NOW + seconds, timezone(timedelta(hours=offset))).isoformat()


def shown(mount):
    return f"ExecStart={{ path=/usr/bin/podman ; argv[]=/usr/bin/podman run --volume {mount} image ; }}\n"


class Host:
    """``systemctl show`` and ``podman``: the installed units, the image label and the running containers."""

    def __init__(self):
        units = (program.APPLY_UNIT, *program.OTHER_UNITS)
        self.units = {unit: shown(MOUNT) for unit in units}
        self.label, self.names, self.ps_exit = "1\n", "", 0

    def __call__(self, argv, **_):
        if argv[0] == "systemctl":
            return subprocess.CompletedProcess(argv, 0, self.units[argv[-1]])
        if argv[1] == "image":
            return subprocess.CompletedProcess(argv, 0 if self.label is not None else 125, self.label)
        return subprocess.CompletedProcess(argv, self.ps_exit, self.names)


class PauseProgramTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / "ci-burst-pause"
        self.file = self.directory / "pause.json"
        for patcher in (mock.patch.object(program, "STATE_DIR", self.directory),
                        mock.patch.object(program.time, "time", lambda: NOW + 0.7)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.host = Host()

    def run_program(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = program.main(list(argv), run=self.host)
        return status, out.getvalue(), err.getvalue()

    def pause(self, reason="router maintenance", until=None):
        return self.run_program("pause", "--reason", reason, "--until", until or at(3600))

    def read(self, now=NOW):
        return pause.read_pause(lambda: now, self.file)

    def test_repeats_the_limits_of_the_reader(self):
        for name in ("STATE_VERSION", "MAX_STATE_BYTES", "MAX_PAUSE_SECONDS", "MAX_REASON_LENGTH"):
            with self.subTest(name=name):
                self.assertEqual(getattr(program, name), getattr(pause, name))
        with mock.patch.object(program, "STATE_DIR", pause.PAUSE_FILE.parent):
            self.assertEqual(program.STATE_DIR / program.STATE_NAME, pause.PAUSE_FILE)
        self.assertRegex((ROOT / "Dockerfile").read_text(), f"(?m)^LABEL {program.LABEL}=1$")

    def test_for_z_on_python_310(self):
        class LegacyDatetime(datetime):
            @classmethod
            def fromisoformat(cls, text):
                if text.endswith("Z"):
                    raise ValueError(text)
                return super().fromisoformat(text)
        until = at(3600).replace("+00:00", "Z")
        with mock.patch.object(program, "datetime", LegacyDatetime):
            result = program.end_time(until, NOW)

        self.assertEqual(result, NOW + 3600)


    def test_the_reader_accepts_what_the_program_writes(self):
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)
        for reason, until, expected in (
            ("router maintenance", at(3600, offset=1), NOW + 3600),
            ("\U0001f600" * 200, at(7 * 86400), NOW + 7 * 86400),
            ("x", at(1).replace("+00:00", "Z"), NOW + 1),
        ):
            with self.subTest(until=until):
                status, out, err = self.pause(reason, until)
                self.assertEqual((status, err), (0, ""))
                self.assertIn(f"Paused until {program.utc(expected)}", out)
                self.assertEqual(self.read(), pause.Pause("paused", expected, reason))
                self.assertEqual(json.loads(self.file.read_bytes())["since"], NOW)
                self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o644)
                self.assertEqual(os.listdir(self.directory), ["pause.json"])

    def test_refuses_each_bad_time_and_reason_and_writes_nothing(self):
        cases = [("ok", until) for until in
                 ("tomorrow", "2027-01-05T18:00:00", "2027-01-05", at(0), at(-60), at(7 * 86400 + 1))]
        cases += [(reason, at(60)) for reason in ("", "   ", "a\nb", "a\tb", "\udcff", "x" * 201)]
        for reason, until in cases:
            with self.subTest(reason=reason, until=until):
                status, out, err = self.pause(reason, until)
                self.assertEqual((status, out), (2, ""))
                self.assertIn("nothing was changed", err)
                self.assertFalse(self.directory.exists())

    def test_refuses_an_end_that_passes_during_the_checks_of_the_host(self):
        self.pause("first")
        clock = [NOW]
        host = self.host

        def slow(argv, **options):
            clock[0] += 30
            return host(argv, **options)

        self.host = slow
        with mock.patch.object(program.time, "time", lambda: clock[0]):
            status, out, err = self.pause("second", at(60))
            self.assertEqual((status, out), (2, ""))
            self.assertIn("must be in the future", err)
            self.assertEqual(self.read().text, "first")
            clock[0] = NOW
            self.assertEqual(self.pause("third", at(61))[0], 0)
        self.assertEqual(json.loads(self.file.read_bytes())["since"], NOW + 60)

    def test_refuses_an_old_unit_and_an_old_image(self):
        for name, mount in (("no unit", None), ("no mount", "/var/lib/ci-burst:/var/lib/ci-burst:rw"),
                            ("writable", MOUNT.replace(":ro", ":rw")), ("file only", "/var/lib/ci-burst-pause/pause.json:/var/lib/ci-burst-pause/pause.json:ro")):
            with self.subTest(case=name):
                self.host.units[program.APPLY_UNIT] = shown(mount) if mount else ""
                status, _, err = self.pause()
                self.assertEqual(status, 2)
                self.assertIn(program.APPLY_UNIT, err)
                self.assertFalse(self.directory.exists())
        self.host.units[program.APPLY_UNIT] = shown(f"{MOUNT},z")
        for label in (None, "\n", "<no value>\n", "0\n"):
            with self.subTest(label=label):
                self.host.label = label
                status, _, err = self.pause()
                self.assertEqual(status, 2)
                self.assertIn("image", err)
                self.assertIn("run ci-burst-pause as root", err)
                self.assertIn("another user's podman", err)
                self.assertFalse(self.directory.exists())

    def test_warns_about_another_installed_unit_without_the_mount(self):
        export, page = program.OTHER_UNITS
        self.host.units[export], self.host.units[page] = shown("/a:/a:ro"), ""
        status, _, err = self.pause()
        self.assertEqual(status, 0)
        self.assertIn(export, err)
        self.assertNotIn(page, err)
        self.assertIsNotNone(self.read())

    def test_replaces_a_pause_and_names_the_old_one(self):
        self.pause("first", at(7200))
        status, out, _ = self.pause("second", at(60))
        self.assertEqual(status, 0)
        self.assertIn(f"Replaced the pause until {program.utc(NOW + 7200)}: first", out)
        self.assertEqual(self.read().text, "second")

    def test_replaces_and_removes_an_unreadable_file(self):
        self.directory.mkdir()
        for name, damage in (("not JSON", lambda: self.file.write_text("{")),
                             ("version", lambda: self.file.write_text(json.dumps(
                                 {"version": 2, "since": NOW, "until": NOW + 60, "reason": "x"}))),
                             ("link", lambda: self.file.symlink_to("elsewhere")),
                             ("fifo", lambda: os.mkfifo(self.file))):
            for command in ("pause", "resume"):
                with self.subTest(case=name, command=command):
                    self.file.unlink(missing_ok=True)
                    damage()
                    status, out, _ = self.pause() if command == "pause" else self.run_program("resume")
                    self.assertEqual(status, 0)
                    if command == "pause":
                        self.assertIn("unreadable", out)
                        self.assertEqual(self.read().reason, "paused")
                    else:
                        self.assertFalse(os.path.lexists(self.file))

    def test_a_failed_write_keeps_the_old_pause(self):
        self.pause("first")
        with mock.patch.object(program.os, "replace", side_effect=OSError("disk full")):
            status, _, err = self.pause("second")
        self.assertEqual(status, 2)
        self.assertIn("disk full", err)
        self.assertEqual(os.listdir(self.directory), ["pause.json"])
        self.assertEqual(self.read().text, "first")

    def test_resume_removes_the_pause_and_accepts_that_there_is_none(self):
        self.assertEqual(self.run_program("resume")[:2], (0, "not paused\n"))
        self.assertFalse(self.directory.exists())
        self.pause()
        self.host.units, self.host.label = {}, None  # resume checks neither
        self.assertEqual(self.run_program("resume")[0], 0)
        self.assertIsNone(self.read())
        self.assertEqual(self.run_program("resume")[:2], (0, "not paused\n"))

    def test_reports_a_pass_in_progress(self):
        for names, exit_status, expected in (
            ("", 0, "No pass is in progress."),
            ("ci-burst-reap\nci-burst-apply-x\n", 0, "No pass is in progress."),
            ("ci-burst-apply\n", 0, "A pass is in progress."),
            ("other\nci-burst-manual\n", 0, "A pass is in progress."),
            ("", 125, "Cannot tell"),
        ):
            with self.subTest(names=names, exit_status=exit_status):
                self.host.names, self.host.ps_exit = names, exit_status
                status, out, _ = self.pause()
                self.assertEqual(status, 0)
                self.assertIn(expected, out)
                self.assertIn("Workers that run keep running.", out)
                self.assertEqual("can still start a worker" in out, expected != "No pass is in progress.")


if __name__ == "__main__":
    unittest.main()
