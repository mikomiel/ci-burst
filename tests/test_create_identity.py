"""Contract tests for deploy/iam/create-identity.sh against a stub AWS CLI and a stub ssh.

The stubs keep what exists as files in one directory. Nothing here proves a real IAM right.
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[1] / "deploy" / "iam"
MARKER = "stub-marker-value"
AWS = f"""#!/bin/bash
cd "$STUB_DIR"
echo "aws $*" >>calls
if [ -s fault ] && [[ "$*" == *"$(cat fault)"* ]]; then exit 1; fi
case "$*" in
  "sts get-caller-identity"*) echo 111122223333 ;;
  "iam get-user "*) [ -e user ] || {{ echo "$(cat lookup)" >&2; exit 254; }} ;;
  "iam create-policy "*) [ ! -e policy ] || exit 1; touch policy ;;
  "iam create-user "*) touch user ;;
  "iam attach-user-policy "*) touch attachment ;;
  "iam create-access-key "*) touch key; printf 'stub-key-id\\t{MARKER}\\n' ;;
  "iam delete-access-key "*"--access-key-id stub-key-id") rm key ;;
  "iam detach-user-policy "*) rm attachment ;;
  "iam delete-user "*) [ ! -e key ] && [ ! -e attachment ] && rm user ;;
  "iam delete-policy "*) [ ! -e attachment ] && rm policy ;;
  *) echo "unexpected: $*" >&2; exit 9 ;;
esac
"""
SSH = """#!/bin/bash
cd "$STUB_DIR"
echo "ssh $*" >>calls
case "$2" in
  "test ! -e "*) exit "$(cat reach)" ;;
  *"install -d "*) mkdir host; cat >host/credentials
    [ ! -e stop ] || kill -TERM "$PPID"; [ ! -e lost ] ;;
  "rm -f "*) rm -rf host ;;
  *) echo "unexpected: $*" >&2; exit 9 ;;
esac
"""


class CreateIdentityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for name, text in (("aws", AWS), ("ssh", SSH)):
            (self.root / name).write_text(text)
            (self.root / name).chmod(0o755)
        for name, text in (("reach", "0"), ("lookup", "NoSuchEntity"), ("calls", "")):
            (self.root / name).write_text(text)
        self.write_policy("111122223333")

    def write_policy(self, account):
        statement = {"Sid": "S", "Effect": "Allow", "Action": "ec2:RunInstances",
                     "Resource": f"arn:aws:ec2:eu-north-1:{account}:instance/*"}
        (self.root / "policy.json").write_text(json.dumps({"Statement": [statement]}))

    def run_script(self, *last, user="builder", policy=None, host="host",
                   directory="/etc/ci-burst/aws-image", path=None):
        environment = {**os.environ, "PATH": path or f"{self.root}:{os.environ['PATH']}", "STUB_DIR": str(self.root)}
        command = [DEPLOY / "create-identity.sh", user, policy or self.root / "policy.json", host, directory, *last]
        result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=30)
        self.assertNotIn("unexpected", result.stderr)
        self.assertNotIn(MARKER, result.stdout + result.stderr + (self.root / "calls").read_text())
        return result

    def left(self):
        return {name for name in ("policy", "user", "attachment", "key", "host") if (self.root / name).exists()}

    def test_apply_installs_the_key_and_never_prints_it(self):
        result = self.run_script("apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.left(), {"policy", "user", "attachment", "key", "host"})
        self.assertEqual((self.root / "host/credentials").read_text(),
                         f"[default]\naws_access_key_id = stub-key-id\naws_secret_access_key = {MARKER}\n")

    def test_without_apply_it_only_prints_the_plan(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Allow S: ec2:RunInstances", result.stdout)
        self.assertEqual(self.left(), set())

    def test_digits_in_a_longer_resource_id_are_not_an_account(self):
        path = self.root / "policy.json"
        path.write_text(path.read_text().replace("instance/*", "instance/i-444455556666abcde"))
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_it_refuses_an_ssh_host_that_starts_with_a_hyphen(self):
        result = self.run_script("apply", host="-host")
        self.assertEqual(result.returncode, 1)
        self.assertIn("the SSH host", result.stderr)
        self.assertEqual((self.root / "calls").read_text(), "")

    def test_without_jq_it_names_the_tool_and_calls_nothing(self):
        # The stubs name their shell by path, so this PATH holds them and no jq.
        result = self.run_script("apply", path=str(self.root))
        self.assertEqual(result.returncode, 1)
        self.assertIn("jq is not installed", result.stderr)
        self.assertEqual((self.root / "calls").read_text(), "")

    def test_it_refuses_before_the_first_change(self):
        def put(name, text=""):
            return lambda: (self.root / name).write_text(text)

        for reason, prepare, options in (
            ("the user builder exists", put("user"), {}),
            ("cannot check the user", put("lookup", "AccessDenied"), {}),
            ("exists on host", put("reach", "1"), {}),
            ("cannot reach host", put("reach", "255"), {}),
            ("names the account 444455556666", lambda: self.write_policy("444455556666"), {}),
            ("is not a policy", put("policy.json", "text"), {}),
            ("the user name", lambda: None, {"user": "a;b"}),
            ("the directory", lambda: None, {"directory": "/etc/$(id)"}),
            *(("example values", lambda: None, {"policy": path}) for path in sorted(DEPLOY.glob("*.json"))),
        ):
            with self.subTest(reason, **options):
                self.setUp()
                prepare()
                result = self.run_script("apply", **options)
                self.assertEqual(result.returncode, 1)
                self.assertIn(reason, result.stderr)
                self.assertLessEqual(self.left(), {"user"})
                self.assertNotIn("iam create", (self.root / "calls").read_text())

    def test_a_failure_removes_only_what_the_run_created(self):
        for call in ("create-policy", "create-user", "attach-user-policy", "create-access-key"):
            with self.subTest(call):
                self.setUp()
                (self.root / "fault").write_text(call)
                self.assertEqual(self.run_script("apply").returncode, 1)
                self.assertEqual(self.left(), set())
        with self.subTest("the host fails after it took the key"):
            self.setUp()
            (self.root / "lost").touch()
            self.assertEqual(self.run_script("apply").returncode, 1)
            self.assertEqual(self.left(), set())
        with self.subTest("a signal stops the run after the host took the key"):
            self.setUp()
            (self.root / "stop").touch()
            self.assertEqual(self.run_script("apply").returncode, 1)
            self.assertEqual(self.left(), set())
        with self.subTest("a policy of the same name was there before"):
            self.setUp()
            (self.root / "policy").touch()
            self.assertEqual(self.run_script("apply").returncode, 1)
            self.assertEqual(self.left(), {"policy"})

    def test_it_names_what_it_could_not_remove(self):
        (self.root / "lost").touch()
        (self.root / "fault").write_text("delete-access-key")
        result = self.run_script("apply")
        self.assertIn("could not remove the key", result.stderr)
        self.assertIn("by hand", result.stderr)


if __name__ == "__main__":
    unittest.main()
