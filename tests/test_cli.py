import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest import mock

from ci_burst.cli import build_parser, main
from ci_burst.controller import Controller
from ci_burst.errors import ConfigRefusal, ImageRefusal, ObservationRefusal, ProviderRefusal, StateRefusal

from support import (
    Clock,
    FakeAws,
    FakeObserver,
    FakeRegistrations,
    instance,
    observation_demand,
    observation_empty,
    private_dns,
    quote,
    registration,
    runners_listing,
    write_config,
)


class CliTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)

    def run_cli(self, arguments):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = main(arguments)
        return code, json.loads(buffer.getvalue())

    def test_plan_without_a_token_refuses_and_exits_two(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            code, payload = self.run_cli(["plan", "--config", str(write_config(self.root))])
        self.assertEqual(code, 2)
        self.assertEqual(payload["decision"], "refused")
        self.assertEqual(payload["refusal"]["reason"], "FORGEJO_TOKEN_MISSING")

    def test_apply_requires_an_operator_qualified_contract(self):
        config = write_config(self.root, config={"forgejo": {"qualification": "fixtures-only"}})
        code, payload = self.run_cli(["apply", "--config", str(config)])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["reason"], "FORGEJO_CONTRACT_UNQUALIFIED")
        self.assertFalse((self.root / "state.sqlite3").exists())

    def test_apply_refuses_another_worker_lifetime_before_the_ledger_and_reap_still_runs(self):
        config = write_config(self.root, config={"aws": {"max_lifetime_seconds": 1800}})
        built = []

        def controller(configuration):
            built.append(configuration)
            return Controller(configuration, aws=FakeAws())

        with mock.patch("ci_burst.cli.Controller", controller):
            code, payload = self.run_cli(["apply", "--config", str(config)])
            self.assertEqual(code, 2)
            self.assertEqual(payload["error"]["reason"], "WORKER_LIFETIME_MISMATCH")
            self.assertFalse((self.root / "state.sqlite3").exists(), "no ledger was opened")
            code, payload = self.run_cli(["reap", "--config", str(config)])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["decision"], "planned")

    def test_exit_codes_follow_the_decision(self):
        cases = [
            ({"decision": "planned"}, 0),
            ({"decision": "launched"}, 0),
            ({"decision": "refused"}, 2),
            ({"decision": "launch_failed"}, 1),
            ({"decision": "uncertain"}, 1),
            ({"decision": "cleanup_failed"}, 1),
            ({"decision": "cleanup_degraded"}, 1),
        ]
        for result, expected in cases:
            with self.subTest(decision=result["decision"]):
                klass = type("StubController", (), {"__init__": lambda self, config: None, "reap": lambda self, apply=False: result})
                with mock.patch("ci_burst.cli.Controller", klass):
                    code, payload = self.run_cli(["reap", "--config", str(write_config(self.root))])
                self.assertEqual(code, expected)
                self.assertEqual(payload["decision"], result["decision"])

    def test_reap_apply_all_refused_exits_one_without_a_mutation(self):
        # End to end through the real Controller and the CLI boundary: the
        # scheduled unit observes the exit status, so a refused inventory must
        # not look like a completed cleanup.
        aws = FakeAws(instances=[instance(instance_id="i-bad-expiry", operation="a")])
        config = write_config(self.root)

        def controller(configuration):
            return Controller(configuration, aws=aws)

        with mock.patch("ci_burst.cli.Controller", controller):
            code, payload = self.run_cli(["reap", "--config", str(config), "--apply"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["decision"], "cleanup_degraded")
        self.assertEqual(payload["termination_requested"], [])
        self.assertNotIn("confirmation", payload)
        self.assertEqual(aws.mutations(), [])
        self.assertFalse((self.root / "state.sqlite3").exists())

    def test_apply_without_the_aws_sdk_reports_the_documented_refusal(self):
        missing = {"boto3": None, "botocore": None, "botocore.config": None}
        with mock.patch.dict(sys.modules, missing):
            code, payload = self.run_cli(["apply", "--config", str(write_config(self.root))])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["reason"], "AWS_SDK_UNAVAILABLE")

    def test_unknown_command_is_a_usage_error(self):
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                main(["unknown"])
        self.assertEqual(raised.exception.code, 2)

    # -- the image group ---------------------------------------------------------------
    def test_the_image_group_has_four_commands_with_the_documented_options(self):
        parse = build_parser().parse_args
        run = parse(["image", "run", "--config", "c.toml", "--apply", "--until-done", "--force"])
        self.assertEqual((run.command, run.image_command), ("image", "run"))
        self.assertEqual((run.apply, run.until_done, run.force), (True, True, True))
        bare = parse(["image", "run", "--config", "c.toml"])
        self.assertEqual((bare.apply, bare.until_done, bare.force), (False, False, False))
        self.assertEqual(parse(["image", "plan", "--config", "c.toml"]).image_command, "plan")
        refresh = parse(["image", "status", "--config", "c.toml", "--refresh"])
        self.assertEqual((refresh.image_command, refresh.refresh), ("status", True))
        self.assertFalse(parse(["image", "status", "--config", "c.toml"]).refresh)
        promote = parse(["image", "promote", "--config", "c.toml", "--version", "5", "--write"])
        self.assertEqual(
            (promote.image_command, promote.version, promote.rollback, promote.write), ("promote", 5, False, True)
        )
        rollback = parse(["image", "promote", "--config", "c.toml", "--rollback"])
        self.assertEqual((rollback.version, rollback.rollback, rollback.write), (None, True, False))

    def test_every_image_command_needs_a_configuration_and_the_group_needs_a_command(self):
        for arguments in (["image"], ["image", "plan"], ["image", "run"], ["image", "status"], ["image", "promote"]):
            with self.subTest(arguments=arguments):
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                    main(arguments)
                self.assertEqual(raised.exception.code, 2)

    def test_the_image_group_maps_a_decision_to_an_exit_code(self):
        config = str(write_config(self.root))
        cases = [
            ({"decision": "disabled"}, 0),
            ({"decision": "planned"}, 0),
            ({"decision": "digest_unchanged"}, 0),
            ({"decision": "building"}, 0),
            ({"decision": "candidate"}, 0),
            ({"decision": "refused"}, 2),
            ({"decision": "failed"}, 1),
        ]
        for result, expected in cases:
            with self.subTest(decision=result["decision"]):
                with mock.patch("ci_burst.cli._image", return_value=result):
                    code, payload = self.run_cli(["image", "run", "--config", config])
                self.assertEqual((code, payload), (expected, result))

    def test_a_refusal_exits_two_and_a_provider_refusal_of_the_image_group_exits_one(self):
        config = str(write_config(self.root))
        cases = [
            (ImageRefusal("IMAGE_EXAMPLE", "example detail"), 2),
            (ConfigRefusal("CONFIG_EXAMPLE"), 2),
            (StateRefusal("STATE_EXAMPLE"), 2),
            (ProviderRefusal("AWS_EXAMPLE", "RequestLimitExceeded", uncertain=True), 1),
        ]
        for refusal, expected in cases:
            with self.subTest(reason=refusal.reason):
                with mock.patch("ci_burst.cli._image", side_effect=refusal):
                    code, payload = self.run_cli(["image", "status", "--config", config])
                self.assertEqual((code, payload), (expected, {"error": refusal.as_dict()}))

    def test_a_provider_refusal_outside_the_image_group_is_still_a_refusal(self):
        def refuse(self):
            raise ProviderRefusal("AWS_EXAMPLE", "RequestLimitExceeded", uncertain=True)

        stub = type("StubController", (), {"__init__": lambda self, config: None, "status": refuse})
        with mock.patch("ci_burst.cli.Controller", stub):
            code, payload = self.run_cli(["status", "--config", str(write_config(self.root))])
        self.assertEqual((code, payload["error"]["reason"]), (2, "AWS_EXAMPLE"))

    def test_an_unexpected_error_in_an_image_command_is_reported_by_its_type_alone(self):
        error = RuntimeError("example-detail-marker")
        with mock.patch("ci_burst.cli._image", side_effect=error):
            code, payload = self.run_cli(["image", "plan", "--config", str(write_config(self.root))])
        self.assertEqual((code, payload), (1, {"error": {"reason": "UNEXPECTED", "detail": "RuntimeError"}}))


    # -- the registration cleanup ------------------------------------------------------
    def cleanup_passes(self, directory, prepare=None):
        """Launch a worker, see it run, then see it end with its registration left offline.

        ``prepare`` may script the write client. Return the exit code and the result of the third pass, which
        is the one that tries to delete the registration, and the client.
        """
        root = self.root / directory
        root.mkdir()
        config = str(write_config(root, config={"registration_cleanup": {"token_env": "CI_BURST_TEST_CLEANUP_TOKEN"}}))
        clock = Clock()
        aws = FakeAws(spot_quote=quote(clock=clock))
        observer = FakeObserver(observation_demand())
        left = registration(7, "burst-ip-10-0-0-1")
        client = FakeRegistrations(left)
        if prepare is not None:
            prepare(client)

        def controller(configuration):
            return Controller(configuration, aws=aws, observer=observer, registrations=client, clock=clock)

        with mock.patch("ci_burst.cli.Controller", controller):
            code, launched = self.run_cli(["apply", "--config", config])
            self.assertEqual((code, launched["decision"]), (0, "launched"))
            # The worker runs and its registration is offline, as a leftover looks: it is not one yet.
            observer.observation = observation_empty()
            observer.runners_snapshot = runners_listing(left)
            running = instance(operation=launched["operation"], private_dns_name=private_dns("ip-10-0-0-1"))
            aws.instances_result = [running]
            clock.advance(60)
            code, second = self.run_cli(["apply", "--config", config])
            self.assertEqual(code, 0)
            self.assertEqual(client.reads, [])
            aws.instances_result = [replace(running, state="terminated")]
            clock.advance(60)
            code, third = self.run_cli(["apply", "--config", config])
        return code, third, client

    def test_a_deleted_registration_is_reported_and_the_exit_code_stays_zero(self):
        code, result, client = self.cleanup_passes("deleted")
        self.assertEqual(code, 0)
        self.assertEqual(client.deletes, [7])
        self.assertEqual(
            result["registration_cleanup"],
            {"enabled": True, "cap": 20, "deleted": 1, "skipped": 0, "failed": 0, "reasons": {}},
        )

    def test_a_failed_registration_delete_leaves_the_decision_and_the_exit_code_unchanged(self):
        def fail(client):
            client.delete_errors[7] = ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 503")

        clean_code, clean, _ = self.cleanup_passes("clean")
        failed_code, failed, client = self.cleanup_passes("failed", fail)
        self.assertEqual(client.deletes, [7])
        self.assertEqual(failed["registration_cleanup"]["failed"], 1)
        self.assertEqual(failed["registration_cleanup"]["reasons"], {"http_503": 1})
        self.assertEqual((failed_code, failed["decision"]), (clean_code, clean["decision"]))
        self.assertEqual(failed_code, 0)

    def test_a_refusal_or_an_exception_in_the_cleanup_is_not_an_error_of_the_command(self):
        def refuse(client):
            client.read_errors[7] = ObservationRefusal("FORGEJO_TOKEN_MISSING", "CI_BURST_TEST_CLEANUP_TOKEN")

        def explode(client):
            def read(runner_id):
                raise RuntimeError("detail of the defect")

            client.on_read = read

        clean_code, clean, _ = self.cleanup_passes("clean")
        for label, prepare, counted in (("refused", refuse, "skipped"), ("raised", explode, "failed")):
            with self.subTest(label):
                code, result, _ = self.cleanup_passes(label, prepare)
                self.assertEqual((code, result["decision"]), (clean_code, clean["decision"]))
                self.assertEqual(result["registration_cleanup"][counted], 1)
                self.assertNotIn("error", result)
                self.assertNotIn("detail of the defect", json.dumps(result))

    def test_a_cleanup_token_variable_equal_to_the_queue_token_is_refused_by_every_command(self):
        config = write_config(self.root, config={"registration_cleanup": {"token_env": "CI_BURST_TEST_TOKEN"}})
        for command in ("plan", "apply", "status"):
            with self.subTest(command):
                code, payload = self.run_cli([command, "--config", str(config)])
                self.assertEqual(code, 2)
                self.assertEqual(payload["error"]["reason"], "CONFIG_INVALID")
                self.assertIn("registration_cleanup.token_env", payload["error"]["detail"])
                self.assertIn("never uses the token of the queue read", payload["error"]["detail"])
        self.assertFalse((self.root / "state.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
