"""``close-intent``: an unresolved launch is closed only on evidence that no instance exists."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from ci_burst.cli import main
from ci_burst.config import load
from ci_burst.controller import CLOSE_WAIT_SECONDS, Controller
from ci_burst.errors import ProviderRefusal, StateRefusal

from support import instance, observation_demand, write_config
from test_controller import ControllerCase


class CloseIntentTests(ControllerCase):
    def uncertain(self, *, wait=3600 + CLOSE_WAIT_SECONDS):
        """Leave one uncertain launch behind and let ``wait`` seconds pass."""
        controller = self.build(observation=observation_demand())
        self.aws.run_error = ProviderRefusal("AWS_UNCERTAIN", "ReadTimeout", uncertain=True)
        operation_id = controller.apply()["operation"]
        self.aws.run_error = None
        self.aws.calls.clear()
        self.clock.advance(wait)
        return controller, operation_id

    def assert_refused(self, controller, operation_id, reason, **evidence):
        before = self.reopened().operation(operation_id)
        for apply in (False, True):
            with self.subTest(reason=reason, apply=apply):
                result = controller.close_intent(operation_id, apply=apply)
                self.assertEqual((result["decision"], result["reasons"]), ("refused", [reason]))
                self.assertEqual({key: result.get(key) for key in evidence}, evidence)
                self.assertEqual(self.reopened().operation(operation_id), before)
        self.assertEqual(self.aws.mutations(), [])

    def test_a_dry_run_reports_and_apply_closes_and_admission_continues(self):
        controller, operation_id = self.uncertain()
        before = self.reopened().operation(operation_id)
        self.assertEqual(controller.apply()["reasons"], ["unresolved_intent_lifetime_elapsed"])
        self.aws.calls.clear()
        self.assertEqual(controller.close_intent(operation_id)["decision"], "would_close")
        self.assertEqual(self.reopened().operation(operation_id), before)

        self.assertEqual(controller.close_intent(operation_id, apply=True)["decision"], "closed")
        closed = self.reopened().operation(operation_id)
        self.assertEqual((closed.state, closed.detail), ("terminal", "closed_no_instance"))
        self.assertEqual(closed.client_token, before.client_token)
        # A worker can have lived and aged out of the provider's records unseen, so the lifetime is charged.
        self.assertEqual(closed.settled_micros, controller.cost.full_lifetime_micros(20_000))
        self.assertEqual(self.aws.mutations(), [])
        # The open requests are read first: one that is fulfilled in between shows in the later instance reads.
        reads = [call[0] for call in self.aws.calls if call[0] != "account_id"]
        self.assertEqual(reads, ["open_spot_requests", "instances_by_token", "owned_instances"] * 2)

        self.aws.spot_quote_value = None
        self.assertEqual(controller.apply()["reasons"], ["spot_price_unavailable", "no_eligible_candidate"])

    def test_a_crash_before_the_send_leaves_an_intent_that_closes_the_same_way(self):
        operation_id = self.seed(state="intent", instance_id=None, age=3600 + CLOSE_WAIT_SECONDS)
        self.assertEqual(self.build().close_intent(operation_id, apply=True)["decision"], "closed")

    def test_the_wait_starts_when_no_send_is_possible_any_more(self):
        controller, operation_id = self.uncertain(wait=3600 + CLOSE_WAIT_SECONDS - 1)
        self.assert_refused(controller, operation_id, "close_too_early", closable_at=self.clock.now + 1)
        self.assertNotIn("open_spot_requests", [call[0] for call in self.aws.calls])
        self.clock.advance(1)
        self.assertEqual(controller.close_intent(operation_id)["decision"], "would_close")

    def test_an_instance_in_any_state_refuses(self):
        for state in ("pending", "running", "terminated"):
            for source in ("token_instances", "instances_result"):
                with self.subTest(state=state, source=source):
                    self.setUp()
                    controller, operation_id = self.uncertain()
                    setattr(self.aws, source, [instance("i-late", state=state, operation=operation_id)])
                    self.assert_refused(controller, operation_id, "instance_found", instances=["i-late"])

    def test_another_workers_instance_does_not_refuse(self):
        controller, operation_id = self.uncertain()
        self.aws.instances_result = [instance(operation="another")]
        self.assertEqual(controller.close_intent(operation_id)["decision"], "would_close")

    def test_an_open_spot_request_refuses(self):
        controller, operation_id = self.uncertain()
        self.aws.spot_requests = ["sir-open"]
        self.assert_refused(controller, operation_id, "spot_request_open", open_spot_requests=["sir-open"])
        created = self.reopened().operation(operation_id).created_at
        self.assertIn(("open_spot_requests", created - CLOSE_WAIT_SECONDS), self.aws.calls)

    def test_an_incomplete_read_changes_nothing(self):
        controller, operation_id = self.uncertain()
        before = self.reopened().operation(operation_id)
        self.aws.owned_instances_error = ProviderRefusal("AWS_INVENTORY_INCOMPLETE", "limit", uncertain=True)
        with self.assertRaises(ProviderRefusal):
            controller.close_intent(operation_id, apply=True)
        self.assertEqual(self.reopened().operation(operation_id), before)

    def test_only_an_unresolved_operation_of_this_scope_closes(self):
        old = 3600 + CLOSE_WAIT_SECONDS
        for state, instance_id in (("running", "i-1"), ("uncertain", "i-1"), ("terminal", None), ("failed", None)):
            self.setUp()
            operation_id = self.seed(state=state, instance_id=instance_id, age=old)
            self.assert_refused(self.build(), operation_id, "operation_not_unresolved")
        self.assert_refused(self.build(), "absent", "operation_not_found")
        self.setUp()
        controller, operation_id = self.uncertain()
        self.aws.account = "999999999999"
        self.assert_refused(controller, operation_id, "SCOPE_CHANGED")
        self.aws.account = "111122223333"
        renamed = load(write_config(self.root, config={"deployment": "another"}))
        self.assert_refused(self.build(aws=self.aws, config=renamed), operation_id, "SCOPE_CHANGED")

    def test_apply_takes_the_writer_lock_before_it_reads(self):
        controller, operation_id = self.uncertain()
        holder = self.reopened().acquire_writer()
        with self.assertRaises(StateRefusal) as raised:
            controller.close_intent(operation_id, apply=True)
        self.assertEqual(raised.exception.reason, "WRITER_LOCKED")
        self.assertEqual(self.aws.calls, [])
        holder.release_writer()

    def test_an_instance_that_appears_after_the_close_blocks_launches(self):
        controller, operation_id = self.uncertain()
        controller.close_intent(operation_id, apply=True)
        self.aws.instances_result = [instance("i-late", operation=operation_id, expires_at=self.clock.now - 1)]
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["slot"]["discrepancies"][0]["reason"], "TERMINAL_OPERATION_STILL_OWNS_INSTANCE")
        self.assertEqual(controller.reap(apply=True)["termination_requested"], ["i-late"])


class CloseIntentCliTests(ControllerCase):
    def run_cli(self, *arguments):
        output = io.StringIO()
        controller = self.build()
        with mock.patch("ci_burst.cli.Controller", return_value=controller), redirect_stdout(output):
            code = main(["close-intent", "--config", str(self.root / "deployment.toml"), *arguments])
        return code, json.loads(output.getvalue())

    def test_exit_codes_and_the_dry_run_default(self):
        operation_id = self.seed(state="uncertain", instance_id=None, age=3600 + CLOSE_WAIT_SECONDS)
        code, result = self.run_cli("--operation", operation_id)
        self.assertEqual((code, result["decision"]), (0, "would_close"))
        self.assertEqual(self.reopened().operation(operation_id).state, "uncertain")
        code, result = self.run_cli("--operation", operation_id, "--apply")
        self.assertEqual((code, result["decision"]), (0, "closed"))
        code, result = self.run_cli("--operation", operation_id, "--apply")
        self.assertEqual((code, result["decision"]), (2, "refused"))

    def test_an_abbreviated_apply_is_a_usage_error(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            self.run_cli("--operation", "x", "--app")
        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
