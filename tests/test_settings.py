import fcntl
import io
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from ci_burst.cli import main
from ci_burst.settings import AMOUNTS, COUNTS

from support import write_config

ROOT = Path(__file__).resolve().parents[1]
WORKERS, WAIT = COUNTS
ALLOWANCE, PRICE = AMOUNTS


class SettingsCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = write_config(
            self.root,
            config={"controller": {"max_instances": 4, "min_queue_wait_seconds": 60}, "budget": {"incidental_per_hour": "0.005"}},
        )

    def edit(self, old, new):
        text = self.path.read_text(encoding="utf-8")
        self.assertEqual(text.count(old), 1)
        self.path.write_text(text.replace(old, new), encoding="utf-8")

    def settings(self, *arguments):
        """Run the command; return its exit code, standard output and standard error."""
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["settings", "--config", str(self.path), *arguments])
        return code, out.getvalue(), err.getvalue()

    def refusal(self, *arguments):
        before = self.path.read_bytes()
        code, out, err = self.settings("--render", *arguments)
        self.assertEqual((code, err, self.path.read_bytes()), (2, "", before))
        document = json.loads(out)
        error = document.get("error") or document["refusal"]
        return error["reason"], error["detail"]


class PreviewTests(SettingsCase):
    def test_only_the_named_values_change_and_every_other_byte_stays(self):
        self.edit("max_instances = 4", "# max_instances = 4\n  max_instances =  4  # zażółć: max_instances = 4")
        self.edit("launch_template_version", "# worker_image.py promoted 2 to 3\nlaunch_template_version")
        self.edit("[aws]\n", '[aws]\nprofile = """\nmax_instances = 4\n"""\n')
        self.path.write_bytes(self.path.read_bytes().replace(b"\n", b"\r\n"))
        before = self.path.read_bytes().decode()
        code, out, err = self.settings("--render", f"{WORKERS}=03", f"{ALLOWANCE}=9.5")
        self.assertEqual(code, 0)
        expected = before.replace("  max_instances =  4  #", "  max_instances =  3  #").replace('"10.00"', '"9.50"')
        self.assertEqual(out, expected)
        self.assertEqual(self.path.read_bytes().decode(), before)
        self.assertEqual(json.loads(err)["decision"], "preview")

    def test_the_preview_shows_the_effect_the_time_and_the_way_back(self):
        code, out, _ = self.settings(f"{WORKERS}=2", f"{WAIT}=60")
        preview = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(preview["changes"], [{"setting": WORKERS, "old": "4", "new": "2"}])
        self.assertEqual(preview["hourly_ceiling"], {"old": "0.180000", "new": "0.090000"})
        self.assertRegex(preview["takes_effect"], "next apply pass.*about a minute.*six minutes")
        self.assertEqual(preview["undo"], f"ci-burst-settings {WORKERS}=4 --expect {WORKERS}=2")

    def test_a_raise_needs_its_flag_and_still_shows_its_effect(self):
        for change in (f"{WORKERS}=5", f"{PRICE}=0.05", f"{ALLOWANCE}=10.01"):
            with self.subTest(change):
                reason, detail = self.refusal(change)
                self.assertEqual(reason, "RAISE_REFUSED")
                self.assertIn("--allow-raise", detail)
                self.assertEqual(len(json.loads(self.settings(change)[1])["changes"]), 1)
                self.assertEqual(self.settings("--render", "--allow-raise", change)[0], 0)
        # Fewer workers at a higher price: the ceiling does not rise.
        self.assertEqual(self.settings(f"{WORKERS}=2", f"{PRICE}=0.05")[0], 0)

    def test_a_value_that_is_not_the_expected_one_refuses(self):
        self.assertEqual(self.settings(f"{WORKERS}=2", "--expect", f"{ALLOWANCE}=10")[0], 0)
        self.assertEqual(self.refusal(f"{WORKERS}=2", "--expect", f"{WORKERS}=6"), ("SETTING_REFUSED", f"{WORKERS} is 4 and not 6"))

    def test_a_bad_request_refuses(self):
        for change in (
            "aws.region=eu-north-1", WORKERS, f"{WORKERS}=", f"{WORKERS}=+3", f"{WORKERS}=3; id", f"{WORKERS}=4",
            f"{ALLOWANCE}=-1", f"{ALLOWANCE}=0", f"{ALLOWANCE}=1.0000001", f'{ALLOWANCE}=1"\nx = "1', f"{PRICE}=1e3",
        ):
            with self.subTest(change):
                self.assertEqual(self.refusal(change)[0], "SETTING_REFUSED")
        self.assertEqual(self.refusal(f"{WORKERS}=2", f"{WORKERS}=3")[0], "SETTING_REFUSED")
        # The loader owns the limits.
        self.assertEqual(self.refusal("--allow-raise", f"{WORKERS}=0")[0], "CONFIG_INVALID")
        self.assertEqual(self.settings("--allow-raise", f"{WORKERS}=9999999999")[0], 0)

    def test_a_value_that_is_not_on_a_plain_line_refuses(self):
        for line in ("", "max_instances = 0x4", '"max_instances" = 4'):
            with self.subTest(line):
                self.path = write_config(self.root, config={"controller": {"max_instances": 4}})
                self.edit("max_instances = 4", line)
                detail = self.refusal("--allow-raise", f"{WORKERS}=2")[1]
                self.assertIn("is missing or", detail)
                self.assertIn("edit it by hand", detail)


class HostScriptTests(SettingsCase):
    """The host script with the real command behind a stand-in for podman."""

    def setUp(self):
        super().setUp()
        self.bin, self.calls = self.root / "bin", self.root / "calls"
        self.bin.mkdir()
        self.etc = self.root / "etc"
        self.etc.mkdir()
        self.path = self.path.rename(self.etc / "deployment.toml")
        self.path.chmod(0o640)
        self.podman()

    def stub(self, name, body):
        (self.bin / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (self.bin / name).chmod(0o755)

    def podman(self, after=""):
        self.stub("podman", f"""printf '%s\\n' "$*" >>{shlex.quote(str(self.calls))}
while [ "$1" != settings ]; do shift; done
shift 3
{shlex.quote(sys.executable)} -m ci_burst settings --config "$CI_BURST_CONFIG" "$@" {after}""")

    def script(self, *arguments):
        return subprocess.run(
            ["sh", str(ROOT / "deploy/ci-burst-settings.sh"), *arguments],
            env={"PATH": f"{self.bin}:/usr/bin:/bin", "CI_BURST_CONFIG": str(self.path)},
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )

    def test_a_preview_changes_nothing_and_its_container_can_reach_nothing(self):
        before = self.path.read_bytes()
        with open(self.path, "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # an image build does not stop a preview
            done = self.script(f"{WORKERS}=2")
        self.assertEqual((done.returncode, json.loads(done.stdout)["decision"]), (0, "preview"), done.stderr)
        self.assertEqual(self.path.read_bytes(), before)
        call = self.calls.read_text(encoding="utf-8")
        self.assertIn("--network none --read-only", call)
        self.assertEqual(call.count("--volume"), 1)
        self.assertIn(f"--volume {self.path}:/etc/ci-burst/deployment.toml:ro ", call)
        self.assertEqual(self.script(f"{WORKERS}=5").returncode, 2)

    def test_apply_replaces_the_value_and_keeps_owner_and_mode(self):
        if os.geteuid() == 0:
            os.chown(self.path, 10001, 10001)
        before, owner = self.path.read_text(encoding="utf-8"), self.path.stat().st_uid
        done = self.script(f"{WORKERS}=2", "--apply")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.path.read_text(encoding="utf-8"), before.replace("max_instances = 4", "max_instances = 2"))
        info = self.path.stat()
        self.assertEqual((stat.S_IMODE(info.st_mode), info.st_uid), (0o640, owner))
        self.assertEqual(os.listdir(self.etc), ["deployment.toml"])
        undo = shlex.split(json.loads(done.stderr)["undo"])[1:]
        self.assertEqual(self.script("--apply", "--allow-raise", *undo).returncode, 0)
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_a_failed_run_shows_its_output_and_leaves_the_file(self):
        edit = f"&& echo '# by hand' >>{shlex.quote(str(self.path))}"
        replace = f'cp "{self.path}" "{self.root}/new"; mv "{self.root}/new" "{self.path}"; exec /usr/bin/flock "$@"'
        before = self.path.read_text(encoding="utf-8")
        for name, after, flock, change, message in (
            ("refused", "", None, f"{WORKERS}=5", "RAISE_REFUSED"),
            ("engine", ">/dev/null; echo engine failed; exit 125", None, f"{WORKERS}=2", "engine failed"),
            ("incomplete", "| head -n 3", None, f"{WORKERS}=2", "incomplete"),
            ("changed", edit, None, f"{WORKERS}=2", "changed during this run"),
            ("replaced", "", replace, f"{WORKERS}=2", "just replaced"),
        ):
            with self.subTest(name):
                self.podman(after)
                if flock:
                    self.stub("flock", flock)
                self.path.write_text(before, encoding="utf-8")
                done = self.script(change, "--apply")
                self.assertEqual((done.returncode, done.stdout), (2, ""), done.stderr)
                self.assertIn(message, done.stderr)
                self.assertIn("nothing was changed", done.stderr)
                self.assertEqual(self.path.read_text(encoding="utf-8").removesuffix("# by hand\n"), before)
                self.assertEqual(os.listdir(self.etc), ["deployment.toml"])

    def test_a_held_lock_names_the_image_command_and_the_stop_procedure(self):
        with open(self.path, "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            done = self.script(f"{WORKERS}=2", "--apply")
        self.assertEqual(done.returncode, 2)
        self.assertRegex(done.stderr, "image command.*Rollback.*nothing was changed")
        self.assertFalse(self.calls.exists())

    def test_a_missing_configuration_file_fails_with_exit_2_and_no_podman_call(self):
        self.path.unlink()
        done = self.script(f"{WORKERS}=2")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("cannot find the configuration file; nothing was changed", done.stderr)
        self.assertFalse(self.calls.exists())

    def test_an_option_that_prints_something_else_never_reaches_the_command(self):
        for option in ("--help", "-h", "--render", "--config=/x"):
            self.assertEqual(self.script("--apply", option, f"{WORKERS}=2").returncode, 2)
        self.assertFalse(self.calls.exists())


if __name__ == "__main__":
    unittest.main()
