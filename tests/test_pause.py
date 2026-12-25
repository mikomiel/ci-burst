"""The operator pause: the reader of the state file and the brake in the controller."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ci_burst import pause
from ci_burst.config import load
from ci_burst.controller import Controller
from ci_burst.errors import ProviderRefusal
from ci_burst.explain import explain, render
from ci_burst.ledger import Ledger

from support import Clock, FakeAws, FakeObserver, instance, observation_demand, quote, write_config

ROOT = Path(__file__).resolve().parents[1]
WEEK = 7 * 24 * 60 * 60
CAPACITY = ProviderRefusal("AWS_REFUSED", "InsufficientInstanceCapacity")
LOST = ProviderRefusal("AWS_UNCERTAIN", "ReadTimeout", uncertain=True)


class PauseCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.clock = Clock()
        self.path = self.root / "pause" / "pause.json"
        patcher = mock.patch.object(pause, "PAUSE_FILE", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def state(self, **overrides):
        now = int(self.clock.now)
        return {"version": 1, "since": now - 60, "until": now + 600, "reason": "router work", **overrides}

    def write(self, raw=None, **overrides):
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_bytes(json.dumps(self.state(**overrides)).encode() if raw is None else raw)

    def read(self):
        return pause.read_pause(self.clock)


class ReaderTests(PauseCase):
    def assert_unreadable(self):
        self.assertEqual(self.read(), pause.Pause("pause_unreadable"))
        self.assertEqual(self.read().as_dict(), {"unreadable": True})

    def test_an_absent_directory_or_file_is_no_pause(self):
        self.assertIsNone(self.read())
        self.path.parent.mkdir()
        self.assertIsNone(self.read())

    def test_a_pause_holds_until_its_end(self):
        self.write()
        end = int(self.clock.now) + 600
        self.assertEqual(self.read().as_dict(), {"until": end, "reason": "router work"})
        self.clock.now = end - 0.5
        self.assertEqual(self.read().reason, "paused")
        self.clock.now = end
        self.assertIsNone(self.read())
        self.assertTrue(self.path.exists())

    def test_the_limits_themselves_are_valid(self):
        now = int(self.clock.now)
        self.write(since=now, until=now + WEEK, reason="ż" * 200)
        self.assertEqual(self.read().reason, "paused")

    def test_content_that_is_not_valid_pauses(self):
        now = int(self.clock.now)
        good = json.dumps(self.state())
        missing = self.state()
        del missing["since"]
        cases = {
            "empty": b"",
            "not json": b"{",
            "not utf-8": b"\xff",
            "deeply nested": b"[" * 4096,
            "not an object": b"[]",
            "too large": good.encode() + b" " * 4096,
            "missing member": json.dumps(missing).encode(),
            "repeated member": (good[:-1] + ', "version": 1}').encode(),
        }
        changes = [
            {"extra": 1}, {"version": 2}, {"version": True}, {"version": 1.0}, {"since": False},
            {"since": str(now)}, {"until": now + 600.0}, {"until": None}, {"until": now - 60},
            {"since": now, "until": now + WEEK + 1}, {"since": 10**15, "until": 10**15 + 60},
            {"reason": 1}, {"reason": ""}, {"reason": "x" * 201}, {"reason": "two\nlines"},
            {"reason": "\x1b[2J"}, {"reason": "\ud800"},
        ]
        cases.update((repr(change), json.dumps(self.state(**change)).encode()) for change in changes)
        for name, raw in cases.items():
            with self.subTest(name):
                self.write(raw)
                self.assert_unreadable()

    def test_a_link_is_not_followed(self):
        self.path.parent.mkdir()
        target = self.root / "target.json"
        self.path.symlink_to(target)
        self.assert_unreadable()
        target.write_text(json.dumps(self.state()), encoding="utf-8")
        self.assert_unreadable()

    def test_an_entry_that_is_not_a_file_pauses_and_does_not_block(self):
        self.path.mkdir(parents=True)
        self.assert_unreadable()
        self.path.rmdir()
        os.mkfifo(self.path)
        self.assert_unreadable()

    def test_an_open_or_read_error_pauses(self):
        self.write()
        # A mode does not stop root, so the errors are injected.
        for call, error in (("open", PermissionError()), ("read", OSError())):
            with self.subTest(call), mock.patch.object(pause.os, call, side_effect=error):
                self.assert_unreadable()

    def test_the_read_is_bounded(self):
        self.write(b" " * 1_000_000)
        with mock.patch.object(pause.os, "read", wraps=os.read) as read:
            self.assert_unreadable()
        self.assertEqual({call.args[1] for call in read.call_args_list}, {4097})


class ControllerPauseTests(PauseCase):
    def run_pass(self, command="apply", *, demand=1, limit=2, aws=None, zones=1):
        names = [f"eu-central-1{letter}" for letter in "abc"[:zones]]
        overrides = {"controller": {"max_instances": limit}}
        if zones > 1:
            overrides["aws"] = {
                "availability_zones": [
                    {"zone": name, "subnet_id": f"subnet-0123456789abcdef{index}"} for index, name in enumerate(names)
                ]
            }
        self.config = load(write_config(self.root, config=overrides))
        self.aws = aws or FakeAws()
        self.aws.spot_quote_value = {name: quote(clock=self.clock, availability_zone=name) for name in names}
        self.observer = FakeObserver(observation_demand(demand))
        ledger = Ledger(self.config.state.database, clock=self.clock)
        controller = Controller(self.config, observer=self.observer, aws=self.aws, ledger=ledger, clock=self.clock)
        return getattr(controller, command)()

    def rows(self):
        ledger = Ledger(self.config.state.database, clock=self.clock).connect()
        self.addCleanup(ledger.close)
        return list(ledger.operations())

    def sent(self):
        return sum(call[0] == "run_spot" for call in self.aws.calls)

    def leave_unresolved_intent(self):
        aws = FakeAws()
        aws.run_error = LOST
        self.assertEqual(self.run_pass(aws=aws)["decision"], "uncertain")
        return self.rows()

    def test_waiting_jobs_write_no_intent_and_read_no_price(self):
        for raw, reason in ((None, "paused"), (b"{", "pause_unreadable")):
            with self.subTest(reason):
                self.write(raw)
                result = self.run_pass()
                self.assertEqual((result["decision"], result["reasons"]), ("wait", [reason]))
                self.assertEqual(result["pause"], self.read().as_dict())
                self.assertEqual(result["demand"], 1)
                self.assertTrue(result["fleet"]["available"])
                self.assertEqual({call[0] for call in self.aws.calls}, {"account_id", "owned_instances"})
                self.assertEqual(self.rows(), [])

    def test_without_a_pause_in_force_the_pass_launches(self):
        for name in ("absent", "ended"):
            with self.subTest(name):
                result = self.run_pass()
                self.assertEqual((result["decision"], self.sent()), ("launched", 1))
                self.assertNotIn("pause", result)
            self.write(until=int(self.clock.now))
            self.clock.advance(600)  # Past the claim grace, so the second pass needs a worker too.

    def test_a_pause_in_a_batch_stops_the_next_worker_and_holds_no_cost(self):
        aws = FakeAws()
        aws.on_run = lambda request: self.write()
        result = self.run_pass(demand=3, limit=3, aws=aws)
        self.assertEqual((result["decision"], result["reasons"]), ("launched", ["paused"]))
        self.assertEqual(result["pause"]["reason"], "router work")
        self.assertEqual([entry["decision"] for entry in result["launches"]], ["launched", "wait"])
        self.assertEqual(self.sent(), 1)
        rows = {row.id: row for row in self.rows()}
        first, second = (rows[entry["operation"]] for entry in result["launches"])
        self.assertEqual(first.state, "starting")
        self.assertEqual((second.state, second.detail, second.reservation_micros), ("failed", "paused", 0))

    def test_a_pause_after_the_decision_stops_the_first_request(self):
        original = Controller._launch

        def launch(controller, *arguments):
            self.write()
            return original(controller, *arguments)

        with mock.patch.object(Controller, "_launch", launch):
            result = self.run_pass()
        self.assertEqual((result["decision"], result["reasons"], self.sent()), ("wait", ["paused"], 0))
        self.assertEqual([(row.state, row.reservation_micros) for row in self.rows()], [("failed", 0)])

    def test_a_pause_before_a_capacity_fallback_sends_nothing_more(self):
        def reject(request):
            self.write()
            raise CAPACITY

        aws = FakeAws()
        aws.on_run = reject
        result = self.run_pass(aws=aws, zones=2)
        self.assertEqual((result["decision"], result["reasons"], self.sent()), ("wait", ["paused"], 1))
        self.assertEqual([entry["outcome"] for entry in result["attempts"]], ["capacity_rejected"])
        self.assertEqual([(row.state, row.reservation_micros) for row in self.rows()], [("failed", 0)])

    def test_an_unresolved_intent_keeps_its_row_and_does_not_block_expiry(self):
        self.run_pass()
        worker = self.rows()[0]
        self.clock.advance(3000)
        aws = FakeAws(instances=[instance(worker.instance_id, operation=worker.id, expires_at=worker.expires_at)])
        aws.run_error = LOST
        self.assertEqual(self.run_pass(demand=2, aws=aws)["decision"], "uncertain")
        before = next(row for row in self.rows() if row.id != worker.id)
        self.clock.advance(700)
        self.write()
        aws.run_error = None
        aws.calls.clear()
        result = self.run_pass(aws=aws)
        self.assertEqual(result["reasons"], ["expiry_cleanup_requested"])
        self.assertEqual((aws.terminated, self.sent()), ([worker.instance_id], 0))
        self.assertIn("pause", result)
        self.assertIn(before, self.rows())

    def test_a_pause_directly_before_a_resend_keeps_the_row(self):
        before = self.leave_unresolved_intent()
        original = Controller._resume

        def resume(controller, *arguments):
            self.write()
            return original(controller, *arguments)

        with mock.patch.object(Controller, "_resume", resume):
            result = self.run_pass()
        self.assertEqual((result["decision"], result["reasons"], self.sent()), ("wait", ["paused"], 0))
        self.assertIn("pause", result)
        self.assertEqual(self.rows(), before)

    def test_a_pause_that_ends_within_the_pass_does_not_replace_an_unresolved_intent(self):
        before = self.leave_unresolved_intent()
        self.write()
        aws = FakeAws()
        aws.on_owned_instances = lambda: self.path.unlink()
        result = self.run_pass(demand=2, aws=aws)
        self.assertEqual((result["decision"], result["reasons"], self.sent()), ("wait", ["paused"], 0))
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.run_pass()["decision"], "resumed")

    def test_plan_shows_the_pause_before_an_early_return(self):
        self.write()
        self.assertEqual(self.run_pass("plan")["reasons"], ["paused"])
        with mock.patch.object(FakeObserver, "observe", side_effect=ProviderRefusal("FORGEJO_UNAVAILABLE")):
            result = self.run_pass("plan")
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["pause"]["reason"], "router work")

    def test_explain_shows_the_pause_over_an_unresolved_launch(self):
        self.leave_unresolved_intent()
        self.assertIn("sends the launch again", render(explain(self.run_pass("plan"))))
        end = pause.utc(int(self.clock.now) + 600)
        for raw, expected in ((None, f"until {end}: router work."), (b"{", "cannot be read")):
            with self.subTest(expected):
                self.write(raw)
                report = explain(self.run_pass("plan"))
                self.assertIn(expected, report["summary"])
                self.assertNotIn("sends the launch again", render(report))
                self.assertEqual(report["pause"], self.read().as_dict())


class PackagingTests(unittest.TestCase):
    def test_the_image_declares_the_support(self):
        self.assertIn("\nLABEL ci-burst.pause-file=1\n", (ROOT / "Dockerfile").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
