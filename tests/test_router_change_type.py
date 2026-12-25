"""Contract tests for deploy/router/change-type.sh against a stub AWS CLI.

The stub keeps the type and the state of one router in files. Nothing here
proves a real stop, a real start or a network path.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "router" / "change-type.sh"
STUB = """#!/bin/bash
cd "$STUB_DIR"
echo "$*" >>calls
case "$*" in
  *describe-instance-types*x86.large*) echo x86_64 ;;
  *describe-instance-types*) echo arm64 ;;
  *Name=vpc-id,Values=vpc-1*) cat live ;;
  *].InstanceType) cat type ;;
  *].State.Name) cat state ;;
  *].VpcId) echo vpc-1 ;;
  *].PublicIpAddress) cat address ;;
  *stop-instances*) echo stopped >state ;;
  *modify-instance-attribute*)
    all=$* value=${all##*Value=}
    [ "$value" != "$(cat refused)" ] || exit 1
    echo "$value" >type ;;
  *start-instances*) echo running >state; [ ! -f next_address ] || cp next_address address ;;
  *" wait "*) ;;
  *) echo "unexpected: $*" >&2; exit 9 ;;
esac
"""


class ChangeTypeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "aws").write_text(STUB)
        (self.root / "aws").chmod(0o755)
        self.put(type="t4g.nano", state="running", live="i-router", address="192.0.2.1", refused="none", calls="")

    def put(self, **files):
        for name, text in files.items():
            (self.root / name).write_text(text + "\n")

    def run_script(self, *arguments):
        environment = {**os.environ, "PATH": f"{self.root}:{os.environ['PATH']}", "STUB_DIR": str(self.root)}
        result = subprocess.run([SCRIPT, *arguments], env=environment, capture_output=True, text=True, timeout=30)
        self.assertNotIn("unexpected", result.stderr)
        return result

    def router(self):
        return (self.root / "type").read_text().strip(), (self.root / "state").read_text().strip()

    def assert_untouched(self, result, reason):
        self.assertEqual(result.returncode, 1)
        self.assertIn(reason, result.stderr)
        self.assertNotIn("stop-instances", (self.root / "calls").read_text())

    def test_the_type_changes_and_the_router_runs(self):
        result = self.run_script("i-router", "t4g.micro")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.router(), ("t4g.micro", "running"))
        self.assertIn("again with t4g.nano", result.stdout)
        self.assertNotIn("address changed", result.stdout)

    def test_a_live_instance_in_the_vpc_refuses(self):
        self.put(live="i-router\ti-worker")
        self.assert_untouched(self.run_script("i-router", "t4g.micro"), "i-worker is live")

    def test_only_the_named_idle_instance_is_accepted(self):
        self.put(live="i-router\ti-builder")
        self.assertEqual(self.run_script("i-router", "t4g.micro", "i-builder").returncode, 0)
        self.put(live="i-router\ti-builder\ti-build", type="t4g.nano", calls="")
        self.assert_untouched(self.run_script("i-router", "t4g.micro", "i-builder"), "i-build is live")

    def test_another_architecture_refuses(self):
        self.assert_untouched(self.run_script("i-router", "x86.large"), "another architecture")

    def test_a_router_that_does_not_run_refuses(self):
        self.put(state="stopped")
        self.assert_untouched(self.run_script("i-router", "t4g.micro"), "is stopped")

    def test_a_failed_change_starts_the_old_type(self):
        self.put(refused="t4g.micro")
        result = self.run_script("i-router", "t4g.micro")
        self.assertEqual(result.returncode, 1)
        self.assertIn("starting the router with t4g.nano", result.stderr)
        self.assertEqual(self.router(), ("t4g.nano", "running"))

    def test_the_same_type_changes_nothing(self):
        result = self.run_script("i-router", "t4g.nano")
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("stop-instances", (self.root / "calls").read_text())

    def test_a_new_public_address_is_reported(self):
        self.put(next_address="192.0.2.2")
        self.assertIn("from 192.0.2.1 to 192.0.2.2", self.run_script("i-router", "t4g.micro").stdout)


if __name__ == "__main__":
    unittest.main()
