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
if [ -s fault ] && [[ "$*" == *"$(head -1 fault)"* ]]; then
  action=$(tail -1 fault)
  [ "$action" = always ] && exit 1
  : >fault
  case "$action" in
    fail) exit 1 ;;
    accepted) echo running >state; exit 1 ;;
    *) kill -s "$action" "$PPID" ;;
  esac
fi
if [ -s late ] && grep -q '^ec2 stop-instances' calls && [[ "$*" == *"].$(cat late)" ]]; then exit 1; fi
case "$*" in
  *describe-instance-types*x86.large*) echo x86_64 ;;
  *describe-instance-types*) echo arm64 ;;
  *Name=vpc-id,Values=vpc-1*)
    while read -r id state; do [[ "$*" != *"$state"* ]] || echo "$id"; done <live ;;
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
        self.put(type="t4g.nano", state="running", live="i-router running", address="192.0.2.1", refused="none", calls="")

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
        for state in ("pending", "running", "stopping"):
            with self.subTest(state):
                self.put(live=f"i-router running\ni-worker {state}")
                self.assert_untouched(self.run_script("i-router", "t4g.micro"), "i-worker is live")

    def test_only_the_named_idle_instance_is_accepted(self):
        self.put(live="i-router running\ni-builder running")
        self.assertEqual(self.run_script("i-router", "t4g.micro", "i-builder").returncode, 0)
        self.put(live="i-router running\ni-builder running\ni-build running", type="t4g.nano", calls="")
        self.assert_untouched(self.run_script("i-router", "t4g.micro", "i-builder"), "i-build is live")

    def test_another_architecture_refuses(self):
        self.assert_untouched(self.run_script("i-router", "x86.large"), "another architecture")

    def test_a_router_that_does_not_run_refuses(self):
        self.put(state="stopped")
        for wanted in ("t4g.micro", "t4g.nano"):
            with self.subTest(wanted):
                self.assert_untouched(self.run_script("i-router", wanted), "is stopped")

    def test_a_failure_or_a_signal_leaves_the_router_running(self):
        old, new = "t4g.nano", "t4g.micro"
        for call, action, expected in (
            ("stop-instances", "fail", old),
            ("wait instance-stopped", "fail", old),
            ("modify-instance-attribute", "fail", old),
            ("start-instances", "fail", old),
            ("start-instances", "accepted", new),
            ("wait instance-stopped", "INT", old),
            ("wait instance-stopped", "TERM", old),
            ("wait instance-stopped", "HUP", old),
        ):
            with self.subTest(call=call, action=action):
                self.put(type=old, state="running", address="192.0.2.1", fault=f"{call}\n{action}")
                result = self.run_script("i-router", new)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(self.router(), (expected, "running"))
                self.assertIn(f"is running with the type {expected}", result.stderr)

    def test_a_refused_return_reports_the_real_type(self):
        self.put(fault="start-instances\nfail", refused="t4g.nano")
        result = self.run_script("i-router", "t4g.micro")
        self.assertEqual(result.returncode, 1)
        self.assertIn("is running with the type t4g.micro", result.stderr)

    def test_a_failed_read_is_never_reported_as_a_value(self):
        for field in ("State.Name", "InstanceType", "PublicIpAddress"):
            for start in ("works", "fails"):
                with self.subTest(field=field, start=start):
                    self.put(type="t4g.nano", state="running", late=field, refused="none", calls="")
                    if start == "fails":
                        self.put(refused="t4g.micro")
                    result = self.run_script("i-router", "t4g.micro")
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("cannot read the router", result.stderr)
                    self.assertNotIn("address changed", result.stdout + result.stderr)
                    self.assertNotIn("The router is ", result.stdout + result.stderr)

    def test_an_unreadable_architecture_refuses(self):
        self.put(fault="describe-instance-types\nalways")
        self.assertNotEqual(self.run_script("i-router", "t4g.micro").returncode, 0)
        self.assertEqual(self.router(), ("t4g.nano", "running"))
        self.assertNotIn("stop-instances", (self.root / "calls").read_text())

    def test_a_failed_start_during_recovery_asks_for_a_manual_start(self):
        self.put(fault="start-instances\nalways")
        result = self.run_script("i-router", "t4g.micro")
        self.assertEqual(result.returncode, 1)
        self.assertIn("start i-router by hand", result.stderr)

    def test_failed_status_checks_are_an_error(self):
        self.put(fault="instance-status-ok\nfail", next_address="192.0.2.2")
        result = self.run_script("i-router", "t4g.micro")
        self.assertEqual(result.returncode, 1)
        self.assertIn("status checks did not pass", result.stderr)
        self.assertIn("to 192.0.2.2", result.stdout)

    def test_the_same_type_changes_nothing(self):
        result = self.run_script("i-router", "t4g.nano")
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("stop-instances", (self.root / "calls").read_text())

    def test_a_new_public_address_is_reported(self):
        self.put(next_address="192.0.2.2")
        self.assertIn("from 192.0.2.1 to 192.0.2.2", self.run_script("i-router", "t4g.micro").stdout)
        self.put(type="t4g.nano", state="running", address="192.0.2.1", refused="t4g.micro")
        self.assertIn("from 192.0.2.1 to 192.0.2.2", self.run_script("i-router", "t4g.micro").stderr)


if __name__ == "__main__":
    unittest.main()
