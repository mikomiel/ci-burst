import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ci_burst.config import load
from ci_burst.controller import INSTANCE_RETENTION_SECONDS, Controller, _frozen_deployment
from ci_burst.credit import CreditSpecification
from ci_burst.errors import (
    ConfigRefusal,
    DeadlineRefusal,
    ObservationRefusal,
    ProviderRefusal,
    StateRefusal,
)
from ci_burst.aws import Aws, DEPLOYMENT_TAG, MANAGED_TAG, OPERATION_TAG, SpotQuote
from ci_burst.export import Exporter
from ci_burst.forgejo import ForgejoObserver, ForgejoRegistrations
from ci_burst.launch_evidence import read_launch_evidence
from ci_burst.ledger import INSTANCE_TERMINATED, Ledger, current_window
from ci_burst.money import format_money

from support import (
    Clock,
    FakeAws,
    FakeObserver,
    FakeRegistrations,
    futile_record,
    instance,
    ledger_holding,
    observation_demand,
    observation_empty,
    private_dns,
    runners_listing,
    runners_snapshot,
    quote,
    registered_record,
    registration,
    template,
    write_config,
    write_observed,
)

#: A registration list with active, idle and offline rows, ephemeral and persistent.
RUNNERS_ALL_STATUSES = Path(__file__).parent / "fixtures" / "forgejo-runners-all-statuses.json"

#: A version-2 ledger row seeded before the writable run upgrades it to version 4.
_V2_SCHEMA = """
    CREATE TABLE operations (
        id TEXT PRIMARY KEY,
        client_token TEXT NOT NULL UNIQUE,
        state TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        reservation_micros INTEGER NOT NULL,
        reservation_window REAL NOT NULL,
        region TEXT NOT NULL,
        account TEXT NOT NULL,
        request_json TEXT NOT NULL,
        request_sha256 TEXT NOT NULL,
        instance_id TEXT,
        detail TEXT NOT NULL DEFAULT '',
        price_micros INTEGER NOT NULL DEFAULT 0,
        launch_time REAL,
        settled_micros INTEGER,
        settled_at REAL
    );
    CREATE INDEX operations_state ON operations (state);
    CREATE INDEX operations_window ON operations (reservation_window);
    PRAGMA user_version = 2;
"""


class ControllerCase(unittest.TestCase):
    #: An age beyond the default claim grace of 300 seconds. A seeded worker of
    #: this age covers no waiting job, so a test that is not about coverage gives
    #: its seeded workers this age and keeps testing the slot limit, the
    #: allowance or the cost instead.
    PAST_THE_GRACE = 600

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.clock = Clock()
        self.config = load(write_config(self.root))

    def build(self, *, observation=None, aws=None, config=None, ledger=None, observer=None):
        self.config = config or self.config
        self.aws = aws or FakeAws(spot_quote=quote(clock=self.clock))
        self.observer = observer or FakeObserver(observation or observation_empty())
        self.ledger = ledger or Ledger(self.config.state.database, clock=self.clock)
        return Controller(
            self.config,
            observer=self.observer,
            aws=self.aws,
            ledger=self.ledger,
            clock=self.clock,
        )

    def reopened(self):
        ledger = Ledger(self.config.state.database, clock=self.clock).connect()
        self.addCleanup(ledger.close)
        return ledger

    def totals(self, controller):
        window = current_window(self.clock.now, controller.config.budget.window_seconds)
        return self.reopened().window_totals(window, controller.cost, self.clock.now)

    def seed(
        self,
        *,
        state="running",
        operation_id="existing-op",
        expires_at=None,
        reservation=1_000_000,
        instance_id="i-seed",
        request=None,
        age=0,
        admitted_lifetime_seconds=3600,
    ):
        """Seed one operation that was created ``age`` seconds ago.

        The whole timeline of the row moves back with its creation, so it has
        the lifetime and the cost of a worker created at that time. A row with
        no age is created at the clock's current time and so, in the state
        ``starting`` or ``running``, is inside the claim grace. The row records
        the configured lifetime it was admitted under; pass another value, or
        ``None`` for a row from before schema 5, to seed a mismatch.
        """
        created = self.clock.now - age
        ledger = Ledger(self.config.state.database, clock=lambda: created).connect()
        with ledger.transaction():
            ledger.new_operation(
                operation_id=operation_id,
                client_token="ci-burst-" + operation_id,
                request={"seed": True} if request is None else request,
                request_sha256="0" * 64,
                expires_at=expires_at if expires_at is not None else created + 3600,
                reservation_micros=reservation,
                window_start=current_window(created, self.config.budget.window_seconds),
                region=self.config.aws.region,
                account="111122223333",
                admitted_lifetime_seconds=admitted_lifetime_seconds,
            )
        if state != "intent" or instance_id:
            ledger.set_state(operation_id, state, instance_id=instance_id)
        ledger.close()
        return operation_id


class PlanTests(ControllerCase):
    def test_plan_with_demand_would_launch_without_mutation(self):
        controller = self.build(observation=observation_demand())
        result = controller.plan()
        self.assertEqual(result["decision"], "would_launch")
        self.assertEqual(result["observation"]["demand_attempts"], ["handle-0"])
        self.assertEqual(result["price"]["cap"], "0.040000")
        self.assertEqual(self.aws.mutations(), [])
        self.assertFalse(self.config.state.database.exists())

    def test_plan_without_demand_waits(self):
        result = self.build(observation=observation_empty()).plan()
        self.assertEqual(result["decision"], "wait")
        self.assertIn("no_runnable_demand", result["reasons"])
        self.assertEqual(self.aws.mutations(), [])

    def test_plan_with_busy_slot_waits(self):
        self.seed(state="running")
        result = self.build(observation=observation_demand()).plan()
        self.assertEqual(result["decision"], "wait")
        self.assertIn("slot_busy", result["reasons"])

    def test_plan_reports_unreadable_queue_as_refused(self):
        controller = self.build()
        controller.observer = FakeObserver(error=ProviderRefusal("FORGEJO_UNAVAILABLE"))
        result = controller.plan()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["refusal"]["reason"], "FORGEJO_UNAVAILABLE")
        self.assertEqual(self.aws.mutations(), [])

    def test_plan_refuses_price_above_cap(self):
        aws = FakeAws(spot_quote=quote(price_micros=50_000, clock=self.clock))
        result = self.build(observation=observation_demand(), aws=aws).plan()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("spot_price_above_cap", result["reasons"])

    def test_plan_refuses_stale_price(self):
        # Staleness is the age of the observation, not of the provider's record.
        aws = FakeAws(
            spot_quote=quote(price_micros=20_000, observed_at=self.clock.now - 4000)
        )
        result = self.build(observation=observation_demand(), aws=aws).plan()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("spot_price_stale", result["reasons"])

    def test_plan_accepts_a_stable_price_observed_now(self):
        # A Spot price can be hours old and still current: the provider's
        # timestamp is when the price last changed.
        aws = FakeAws(
            spot_quote=quote(
                price_micros=20_000,
                timestamp=self.clock.now - 12_793,
                observed_at=self.clock.now,
            )
        )
        result = self.build(observation=observation_demand(), aws=aws).plan()
        self.assertEqual(result["decision"], "would_launch", result)
        self.assertNotIn("spot_price_stale", result.get("reasons", []))
        self.assertNotIn(
            "spot_price_stale",
            [candidate.get("reason") for candidate in result["candidates"]],
        )

    def test_plan_refuses_missing_price(self):
        aws = FakeAws(spot_quote=None)
        result = self.build(observation=observation_demand(), aws=aws).plan()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("spot_price_unavailable", result["reasons"])

    def test_plan_refuses_exhausted_allowance(self):
        config = load(
            write_config(
                self.root, config={"budget": {"allowance": "0.50"}, "controller": {"max_instances": 4}}
            )
        )
        # The worker is past the claim grace, so it covers no waiting job and
        # this test stays about the allowance, not about coverage.
        self.seed(
            state="running",
            operation_id="live",
            reservation=540_000,
            age=self.PAST_THE_GRACE,
        )
        result = self.build(observation=observation_demand(), config=config).plan()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("budget_allowance_exhausted", result["reasons"])
        self.assertEqual(result["budget"]["remaining"].startswith("-"), True)

    def test_admission_recomputes_time_after_a_slow_quote_read(self):
        # A read longer than the lifetime itself cannot happen in one pass: the pass deadline, at most 290 seconds,
        # ends it first. The slow read stays short, and the expiry must still count from the end of the read.
        aws = FakeAws(spot_quote=quote(clock=self.clock))
        started = self.clock.now
        aws.on_quote = lambda: self.clock.advance(70)
        controller = self.build(observation=observation_demand(), aws=aws)
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        operation = self.reopened().operation(result["operation"])
        self.assertGreater(operation.expires_at, self.clock.now)
        self.assertEqual(operation.expires_at, started + 70 + 3600)

    def test_a_slow_quote_read_cannot_keep_stale_price_evidence(self):
        aws = FakeAws(spot_quote=quote(clock=self.clock))
        aws.on_quote = lambda: self.clock.advance(1000)
        result = self.build(observation=observation_demand(), aws=aws).plan()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("spot_price_stale", result["reasons"])

    def test_plan_refuses_a_template_pinned_to_another_zone(self):
        aws = FakeAws(template_facts=template(placement_zone="us-east-1a"), spot_quote=quote(clock=self.clock))
        result = self.build(observation=observation_demand(), aws=aws).plan()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("template_placement_mismatch", result["reasons"])

    def test_plan_refuses_a_quote_from_another_zone(self):
        wrong = SpotQuote(
            price_micros=20_000,
            timestamp=self.clock.now,
            price_display="0.020000",
            instance_type="t4g.small",
            availability_zone="us-east-1a",
            observed_at=self.clock.now,
        )
        result = self.build(observation=observation_demand(), aws=FakeAws(spot_quote=wrong)).plan()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("spot_price_wrong_scope", result["reasons"])

    def test_plan_refuses_template_without_bootstrap(self):
        aws = FakeAws(template_facts=template(has_user_data=False), spot_quote=quote(clock=self.clock))
        result = self.build(observation=observation_demand(), aws=aws).plan()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("template_bootstrap_missing", result["reasons"])

    def test_plan_refuses_an_invalid_state_instead_of_computing_from_zero(self):
        import sqlite3

        sqlite3.connect(self.config.state.database).close()
        result = self.build(observation=observation_demand()).plan()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["refusal"]["reason"], "STATE_UNINITIALIZED")
        probe = sqlite3.connect(self.config.state.database)
        try:
            self.assertEqual(probe.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertIsNone(probe.execute("SELECT name FROM sqlite_master WHERE name='operations'").fetchone())
        finally:
            probe.close()

    def test_plan_reports_cost_residuals(self):
        result = self.build(observation=observation_demand()).plan()
        self.assertIn("does not bound EBS", result["cost_scope"])
        self.assertIn("not a guaranteed cap", result["cost_scope"])
        self.assertIn("surplus CPU credits", result["cost_scope"])


class CreditEvidenceTests(ControllerCase):
    """Burstable CPU credits are reported evidence, never a pricing control."""

    def test_burstable_candidate_reports_the_unlimited_default(self):
        result = self.build(observation=observation_demand()).plan()
        self.assertEqual(result["decision"], "would_launch")
        self.assertEqual(
            result["candidates"][0]["credit"],
            {
                "burstable": True,
                "mode": "unlimited",
                "mode_source": "aws-default",
                "surplus_credits": "unquantified",
            },
        )
        self.assertEqual(result["selected"]["credit"], result["candidates"][0]["credit"])

    def test_template_credit_specification_outranks_the_default(self):
        aws = FakeAws(
            template_facts=template(credit_specification=CreditSpecification(present=True, value="standard")),
            spot_quote=quote(clock=self.clock),
        )
        result = self.build(observation=observation_demand(), aws=aws).plan()
        self.assertEqual(result["candidates"][0]["credit"]["mode"], "standard")
        self.assertEqual(result["candidates"][0]["credit"]["mode_source"], "template")

    def test_unrecognized_template_credit_specification_is_not_the_default(self):
        # The template set a value, so reporting the family default here would
        # invent evidence about a launch the provider would refuse.
        aws = FakeAws(
            template_facts=template(credit_specification=CreditSpecification(present=True, value="burst")),
            spot_quote=quote(clock=self.clock),
        )
        result = self.build(observation=observation_demand(), aws=aws).plan()
        self.assertEqual(
            result["candidates"][0]["credit"],
            {
                "burstable": True,
                "mode": None,
                "mode_source": "template-unrecognized",
                "surplus_credits": "unknown",
            },
        )
        self.assertEqual(result["selected"]["credit"], result["candidates"][0]["credit"])

    def test_adapter_output_with_an_invalid_template_mode_is_not_the_default(self):
        # The plan reads the template through the adapter, so this exercises
        # the adapter's own parse of a provider response: an over-long value is
        # present but not representable, and it must not become the default.
        now = self.clock.now

        class Client:
            def describe_instances(self, **kwargs):
                return {"Reservations": []}

            def describe_launch_template_versions(self, **kwargs):
                return {
                    "LaunchTemplateVersions": [
                        {
                            "LaunchTemplateId": "lt-adapter",
                            "VersionNumber": 3,
                            "LaunchTemplateData": {
                                "ImageId": "ami-0123456789abcdef0",
                                "InstanceType": "t4g.small",
                                "InstanceInitiatedShutdownBehavior": "terminate",
                                "UserData": "AAAA",
                                "CreditSpecification": {"CpuCredits": "x" * 40},
                            },
                        }
                    ]
                }

            def describe_spot_price_history(self, **kwargs):
                return {
                    "SpotPriceHistory": [
                        {
                            "InstanceType": "t4g.small",
                            "AvailabilityZone": "eu-central-1a",
                            "ProductDescription": "Linux/UNIX",
                            "SpotPrice": "0.020000",
                            "Timestamp": datetime.fromtimestamp(now, timezone.utc),
                        }
                    ]
                }

        aws = Aws(self.config, client=Client(), clock=self.clock)
        result = self.build(observation=observation_demand(), aws=aws).plan()
        self.assertEqual(result["decision"], "would_launch")
        self.assertEqual(
            result["candidates"][0]["credit"],
            {
                "burstable": True,
                "mode": None,
                "mode_source": "template-unrecognized",
                "surplus_credits": "unknown",
            },
        )

    def test_non_burstable_candidate_reports_not_applicable(self):
        aws = FakeAws(
            template_facts=template(instance_type="m7g.xlarge"),
            spot_quote=quote(instance_type="m7g.xlarge", clock=self.clock),
        )
        result = self.build(observation=observation_demand(), aws=aws).plan()
        self.assertEqual(
            result["candidates"][0]["credit"],
            {
                "burstable": False,
                "mode": None,
                "mode_source": "not-applicable",
                "surplus_credits": "not-applicable",
            },
        )

    def test_non_burstable_candidate_reports_a_pinned_template_mode(self):
        aws = FakeAws(
            template_facts=template(
                instance_type="m7g.xlarge",
                credit_specification=CreditSpecification(present=True, value="standard"),
            ),
            spot_quote=quote(instance_type="m7g.xlarge", clock=self.clock),
        )
        result = self.build(observation=observation_demand(), aws=aws).plan()
        self.assertEqual(
            result["candidates"][0]["credit"],
            {
                "burstable": False,
                "mode": "standard",
                "mode_source": "template",
                "surplus_credits": "not-applicable",
            },
        )

    def test_unknown_family_reports_unknown_instead_of_guessing(self):
        aws = FakeAws(
            template_facts=template(instance_type="z9.medium"),
            spot_quote=quote(instance_type="z9.medium", clock=self.clock),
        )
        result = self.build(observation=observation_demand(), aws=aws).plan()
        self.assertEqual(
            result["candidates"][0]["credit"],
            {
                "burstable": None,
                "mode": None,
                "mode_source": "unknown",
                "surplus_credits": "unknown",
            },
        )

    def test_credit_evidence_does_not_change_pricing_or_the_launch_request(self):
        controller = self.build(observation=observation_demand())
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        run = [call for call in self.aws.calls if call[0] == "run_spot"]
        self.assertEqual(len(run), 1)
        request = run[0][1]
        self.assertNotIn("CreditSpecification", json.dumps(request))
        self.assertNotIn("CpuCredits", json.dumps(request))
        self.assertEqual(request["InstanceMarketOptions"]["SpotOptions"]["MaxPrice"], "0.040000")
        self.assertEqual(result["price"]["price_display"], "0.020000")
        self.assertEqual(result["reservation_micros"], controller.cost.per_launch_micros())


class ApplyTests(ControllerCase):
    def test_launch_uses_the_pinned_template_and_one_spot_instance(self):
        controller = self.build(observation=observation_demand())
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        run = [call for call in self.aws.calls if call[0] == "run_spot"]
        self.assertEqual(len(run), 1)
        request = run[0][1]
        self.assertEqual(request["LaunchTemplate"], {"LaunchTemplateId": "lt-0123456789abcdef0", "Version": "3"})
        self.assertEqual((request["MinCount"], request["MaxCount"]), (1, 1))
        self.assertEqual(request["InstanceMarketOptions"]["MarketType"], "spot")
        self.assertEqual(request["InstanceMarketOptions"]["SpotOptions"]["SpotInstanceType"], "one-time")
        self.assertEqual(request["InstanceMarketOptions"]["SpotOptions"]["MaxPrice"], "0.040000")
        self.assertNotIn("OnDemand", json.dumps(request))
        tags = {tag["Key"]: tag["Value"] for tag in request["TagSpecifications"][0]["Tags"]}
        self.assertEqual(tags["ci-burst:managed"], "true")
        self.assertEqual(tags["ci-burst:deployment"], "test-deployment")
        self.assertIn("ci-burst:expires-at", tags)
        operation = self.reopened().operation_by_token(request["ClientToken"])
        self.assertEqual(tags["ci-burst:operation"], operation.id)
        self.assertEqual(operation.state, "starting")
        self.assertEqual(operation.instance_id, "i-0123456789abcdef0")

    def test_intent_is_committed_before_the_aws_call(self):
        controller = self.build(observation=observation_demand())
        observed = {}

        def check(request):
            probe = Ledger(self.config.state.database).connect()
            try:
                row = probe.operation_by_token(request["ClientToken"])
            finally:
                probe.close()
            observed["state"] = row.state
            observed["operation"] = row.id

        self.aws.on_run = check
        controller.apply()
        self.assertEqual(observed["state"], "intent")

    def test_apply_requires_live_qualification(self):
        config = load(write_config(self.root, config={"forgejo": {"qualification": "fixtures-only"}}))
        controller = self.build(observation=observation_demand(), config=config)
        with self.assertRaises(ConfigRefusal):
            controller.apply()
        self.assertEqual(self.aws.calls, [])
        self.assertFalse(self.config.state.database.exists())

    def test_second_apply_does_not_launch_into_a_busy_slot(self):
        controller = self.build(observation=observation_demand())
        first = controller.apply()
        self.aws.instances_result = [instance(operation=first["operation"], state="running")]
        result = controller.apply()
        self.assertEqual(result["decision"], "wait")
        self.assertIn("slot_busy", result["reasons"])
        self.assertEqual(len([call for call in self.aws.calls if call[0] == "run_spot"]), 1)

    def test_apply_records_the_fleet_snapshot(self):
        controller = self.build(
            observation=observation_demand(),
            observer=FakeObserver(observation_demand(), runners=runners_snapshot(active=2, offline=1)),
        )
        result = controller.apply()
        self.assertEqual(result["fleet"]["contract"], "forgejo-17.0.1-runners")
        self.assertEqual(result["fleet"]["active_registrations"], 2)
        self.assertEqual(result["fleet"]["offline_registrations"], 1)
        self.assertEqual(result["fleet"]["idle_registrations"], 2)
        self.assertTrue(result["fleet"]["persisted"])
        self.assertEqual(self.observer.runner_calls, 1)
        latest = self.reopened().latest_fleet_observation()
        self.assertEqual(latest["active_registrations"], 2)

    def test_fleet_estimate_uses_running_attempts(self):
        observation = replace(observation_demand(), running=2)
        controller = self.build(
            observation=observation,
            observer=FakeObserver(observation, runners=runners_snapshot(active=3)),
        )
        result = controller.apply()
        self.assertEqual(result["fleet"]["running_attempts"], 2)
        self.assertEqual(result["fleet"]["idle_registrations"], 1)

    def test_idle_registrations_count_as_active_in_the_fleet_estimate(self):
        # The real observer parses the list: the ephemeral rows are one `active`, two
        # `idle` and one `offline`, so three are connected. With two running attempts
        # the estimate is one, and the stored active count is the connected one.
        observation = replace(observation_demand(), running=2)
        runners = ForgejoObserver(
            self.config,
            transport=SimpleNamespace(get=lambda url, headers: RUNNERS_ALL_STATUSES.read_bytes()),
            environ={"CI_BURST_TEST_TOKEN": "secret-token"},
        )
        observer = FakeObserver(observation)
        observer.runners = runners.runners
        controller = self.build(observation=observation, observer=observer)
        result = controller.apply()
        self.assertTrue(result["fleet"]["available"])
        self.assertEqual(result["fleet"]["running_attempts"], 2)
        self.assertEqual(result["fleet"]["active_registrations"], 3)
        self.assertEqual(result["fleet"]["offline_registrations"], 1)
        self.assertEqual(result["fleet"]["idle_registrations"], 1)
        self.assertEqual(self.reopened().latest_fleet_observation()["active_registrations"], 3)

    def test_fleet_read_failure_does_not_refuse_the_pass(self):
        observer = FakeObserver(
            observation_demand(),
            runners_error=ObservationRefusal("FORGEJO_UNAVAILABLE", "OSError"),
        )
        controller = self.build(observer=observer)
        result = controller.apply()
        self.assertNotEqual(result["decision"], "refused")
        self.assertFalse(result["fleet"]["available"])
        self.assertEqual(result["fleet"]["refusal"]["reason"], "FORGEJO_UNAVAILABLE")
        self.assertEqual(len(self.aws.mutations()), 1)

    def test_status_reports_the_latest_fleet_snapshot(self):
        controller = self.build(
            observer=FakeObserver(observation_empty(), runners=runners_snapshot(active=2))
        )
        controller.apply()
        status = controller.status()
        self.assertTrue(status["fleet"]["available"])
        self.assertEqual(status["fleet"]["active_registrations"], 2)
        self.assertEqual(status["fleet"]["running_attempts"], 0)

    def test_more_running_attempts_than_registrations_is_a_note(self):
        observation = replace(observation_demand(), running=3)
        controller = self.build(
            observation=observation,
            observer=FakeObserver(observation, runners=runners_snapshot(active=2)),
        )
        result = controller.apply()
        self.assertEqual(result["fleet"]["idle_registrations"], 0)
        self.assertIn("note", result["fleet"])

    def test_a_fleet_write_failure_does_not_refuse_the_launch(self):
        controller = self.build(observation=observation_demand())
        with mock.patch.object(
            controller.ledger,
            "record_fleet_observation",
            side_effect=StateRefusal("STATE_WRITE_FAILED", "disk"),
        ):
            result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(len(self.aws.mutations()), 1)
        self.assertFalse(result["fleet"]["persisted"])
        self.assertEqual(result["fleet"]["persist_refusal"]["reason"], "STATE_WRITE_FAILED")

    def test_a_slow_fleet_read_does_not_prevent_the_launch(self):
        config = load(
            write_config(self.root, config={"controller": {"pass_deadline_seconds": 30}})
        )
        clock = self.clock
        observed = {}

        class SlowObserver(FakeObserver):
            def runners(inner):
                observed["mutations_before_read"] = len(self.aws.mutations())
                clock.advance(31)
                return super().runners()

        observer = SlowObserver(observation_demand(), runners=runners_snapshot(active=1))
        controller = self.build(config=config, observer=observer)
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(observer.runner_calls, 1)
        # The launch mutation was already recorded when the auxiliary read began:
        # the read cannot have influenced admission.
        self.assertEqual(observed["mutations_before_read"], 1)

    def test_fleet_read_is_skipped_when_the_budget_cannot_cover_the_timeout(self):
        config = load(
            write_config(
                self.root,
                config={
                    "controller": {"pass_deadline_seconds": 30},
                    "forgejo": {"timeout_seconds": 60},
                },
            )
        )
        observer = FakeObserver(observation_demand(), runners=runners_snapshot(active=1))
        controller = self.build(config=config, observer=observer)
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(observer.runner_calls, 0)
        self.assertFalse(result["fleet"]["available"])

    def test_definite_launch_failure_releases_the_slot_and_the_allowance(self):
        # A definite rejection proves no instance was created, so the attempt
        # must not consume the window: five capacity rejections used to exhaust
        # a pilot's whole allowance without launching anything.
        controller = self.build(observation=observation_demand())
        self.aws.run_error = ProviderRefusal("AWS_REFUSED", "InsufficientInstanceCapacity")
        result = controller.apply()
        self.assertEqual(result["decision"], "launch_failed")
        self.assertEqual(result["refusal"], {"reason": "AWS_REFUSED", "detail": "InsufficientInstanceCapacity"})
        operation = self.reopened().operation(result["operation"])
        self.assertEqual(operation.state, "failed")
        # One write records the failure and the release together, so a restart
        # between them cannot leave a failed operation still charging the window.
        self.assertEqual(operation.reservation_micros, 0)
        self.assertEqual(operation.detail, "AWS_REFUSED")
        self.assertEqual(self.totals(controller)["committed"], 0)

    def test_a_definite_non_capacity_refusal_releases_the_allowance(self):
        controller = self.build(observation=observation_demand())
        self.aws.run_error = ProviderRefusal("AWS_REFUSED", "UnauthorizedOperation")
        result = controller.apply()
        self.assertEqual(result["decision"], "launch_failed")
        self.assertEqual(self.totals(controller)["committed"], 0)

    def test_an_uncertain_launch_keeps_the_allowance(self):
        # The provider may have created the instance: the reservation stays
        # outstanding until the intent is resolved.
        controller = self.build(observation=observation_demand())
        self.aws.run_error = ProviderRefusal("AWS_UNCERTAIN", "ReadTimeout", uncertain=True)
        result = controller.apply()
        self.assertEqual(result["decision"], "uncertain")
        operation = self.reopened().operation(result["operation"])
        self.assertGreater(operation.reservation_micros, 0)
        # No instance was confirmed, so the whole lifetime stays committed.
        self.assertEqual(self.totals(controller)["committed"], controller.cost.per_launch_micros())

    def test_lost_response_is_uncertain_then_adopted_without_a_second_launch(self):
        controller = self.build(observation=observation_demand())
        self.aws.run_error = ProviderRefusal("AWS_UNCERTAIN", "ReadTimeout", uncertain=True)
        first = controller.apply()
        self.assertEqual(first["decision"], "uncertain")
        operation = self.reopened().operation(first["operation"])
        self.assertEqual(operation.state, "uncertain")
        self.aws.run_error = None
        self.aws.instances_result = [instance(operation=operation.id, state="running")]
        second = controller.apply()
        self.assertEqual(second["decision"], "wait")
        self.assertIn("slot_busy", second["reasons"])
        self.assertEqual(len([call for call in self.aws.calls if call[0] == "run_spot"]), 1)
        self.assertEqual(self.reopened().operation(operation.id).state, "running")

    def test_uncertain_operation_is_resumed_with_the_same_client_token(self):
        controller = self.build(observation=observation_demand())
        self.aws.run_error = ProviderRefusal("AWS_UNCERTAIN", "ReadTimeout", uncertain=True)
        first = controller.apply()
        self.assertEqual(first["decision"], "uncertain")
        self.aws.run_error = None
        # A fresh controller and ledger model a restarted process.
        second = self.build(observation=observation_demand(), aws=self.aws).apply()
        self.assertEqual(second["decision"], "resumed")
        runs = [call for call in self.aws.calls if call[0] == "run_spot"]
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0][1], runs[1][1])
        self.assertEqual(second["operation"], first["operation"])
        ledger = self.reopened()
        self.assertEqual(len(ledger.operations()), 1)
        self.assertEqual(ledger.operation(first["operation"]).state, "starting")

    def test_rejected_resume_keeps_unresolved_ownership(self):
        controller = self.build(observation=observation_demand())
        self.aws.run_error = ProviderRefusal("AWS_UNCERTAIN", "ReadTimeout", uncertain=True)
        first = controller.apply()
        self.aws.run_error = ProviderRefusal("AWS_REFUSED", "Throttling")
        second = controller.apply()
        self.assertEqual(second["decision"], "uncertain")
        self.assertEqual(second["operation"], first["operation"])
        ledger = self.reopened()
        self.assertEqual(ledger.operation(first["operation"]).state, "uncertain")
        self.assertEqual(len(ledger.operations()), 1)
        self.aws.run_error = None
        third = self.build(observation=observation_demand(), aws=self.aws).apply()
        self.assertEqual(third["decision"], "resumed")
        self.assertEqual(third["operation"], first["operation"])

    def test_unresolved_intent_older_than_the_token_window_is_refused(self):
        self.seed(state="intent", instance_id=None, expires_at=self.clock.now + 30 * 3600)
        self.clock.advance(25 * 3600)
        controller = self.build(observation=observation_demand())
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("unresolved_intent_expired", result["reasons"])
        self.assertEqual([call for call in self.aws.calls if call[0] == "run_spot"], [])

    def test_unresolved_intent_past_its_lifetime_is_not_sent(self):
        self.seed(state="intent", instance_id=None, expires_at=self.clock.now + 60)
        self.clock.advance(120)
        controller = self.build(observation=observation_demand())
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("unresolved_intent_lifetime_elapsed", result["reasons"])
        self.assertEqual([call for call in self.aws.calls if call[0] == "run_spot"], [])

    def test_changed_placement_cannot_replace_an_unresolved_intent(self):
        controller = self.build(observation=observation_demand())
        self.aws.run_error = ProviderRefusal("AWS_UNCERTAIN", "ReadTimeout", uncertain=True)
        first = controller.apply()
        self.aws.run_error = None
        changed = load(write_config(self.root, config={"aws": {"availability_zone": "eu-central-1b"}}))
        result = self.build(observation=observation_demand(), aws=self.aws, config=changed).apply()
        self.assertEqual(result["decision"], "resumed")
        self.assertEqual(result["operation"], first["operation"])
        run = [call for call in self.aws.calls if call[0] == "run_spot"][-1][1]
        self.assertEqual(run["Placement"]["AvailabilityZone"], "eu-central-1a")
        self.assertEqual(len(self.reopened().operations()), 1)

    def test_recently_absent_instance_keeps_the_slot(self):
        operation_id = self.seed(state="running")
        controller = self.build(observation=observation_empty())
        self.aws.instances_result = []
        result = controller.apply()
        self.assertEqual(result["decision"], "wait")
        self.assertIn("slot_busy", result["reasons"])
        self.assertEqual(self.reopened().operation(operation_id).state, "running")

    def test_response_parser_failure_keeps_the_operation_and_token(self):
        import datetime as dt

        from ci_burst.aws import Aws

        class FlakyClient:
            def __init__(self):
                self.tokens = []
                self.fail = True

            def describe_instances(self, **kwargs):
                return {"Reservations": []}

            def describe_launch_template_versions(self, **kwargs):
                return {
                    "LaunchTemplateVersions": [
                        {
                            "LaunchTemplateId": "lt-1",
                            "VersionNumber": 3,
                            "LaunchTemplateData": {
                                "ImageId": "ami-1",
                                "InstanceType": "t4g.small",
                                "InstanceInitiatedShutdownBehavior": "terminate",
                                "UserData": "AAAA",
                            },
                        }
                    ]
                }

            def describe_spot_price_history(self, **kwargs):
                return {
                    "SpotPriceHistory": [
                        {
                            "InstanceType": "t4g.small",
                            "AvailabilityZone": "eu-central-1a",
                            "ProductDescription": "Linux/UNIX",
                            "SpotPrice": "0.020000",
                            "Timestamp": dt.datetime.fromtimestamp(self_clock.now, dt.timezone.utc),
                        }
                    ]
                }

            def run_instances(self, **kwargs):
                self.tokens.append(kwargs["ClientToken"])
                if self.fail:
                    self.fail = False
                    raise RuntimeError("ResponseParserError")
                return {"Instances": [{"InstanceId": "i-real"}]}

        self_clock = self.clock
        client = FlakyClient()
        aws = Aws(self.config, client=client, clock=self.clock, account="111122223333")
        controller = Controller(
            self.config,
            observer=FakeObserver(observation_demand()),
            aws=aws,
            ledger=Ledger(self.config.state.database, clock=self.clock),
            clock=self.clock,
        )
        first = controller.apply()
        self.assertEqual(first["decision"], "uncertain")
        second = self.build(observation=observation_demand(), aws=aws).apply()
        self.assertEqual(second["decision"], "resumed")
        self.assertEqual(second["operation"], first["operation"])
        self.assertEqual(len(client.tokens), 2)
        self.assertEqual(client.tokens[0], client.tokens[1])

    def test_region_change_while_an_operation_is_outstanding_is_refused(self):
        operation_id = self.seed(state="running")
        controller = self.build(observation=observation_demand())
        self.aws.instances_result = []
        self.clock.advance(3601)
        changed = load(write_config(self.root, config={"aws": {"region": "us-east-1", "availability_zone": "us-east-1a"}}))
        result = self.build(observation=observation_demand(), aws=self.aws, config=changed).apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("owned_state_discrepancy", result["reasons"])
        self.assertEqual(result["slot"]["discrepancies"][0]["reason"], "SCOPE_CHANGED")
        self.assertEqual(self.aws.mutations(), [])
        operation = self.reopened().operation(operation_id)
        self.assertEqual(operation.state, "running")
        self.assertEqual(operation.instance_id, "i-seed")

    def test_account_change_is_refused_while_an_operation_is_outstanding(self):
        operation_id = self.seed(state="running")
        controller = self.build(observation=observation_demand())
        self.aws.instances_result = []
        self.clock.advance(3601)
        self.aws.account = "999988887777"
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("owned_state_discrepancy", result["reasons"])
        self.assertEqual(result["slot"]["discrepancies"][0]["reason"], "SCOPE_CHANGED")
        self.assertEqual(self.aws.mutations(), [])
        self.assertEqual(self.reopened().operation(operation_id).state, "running")

    def test_plan_refuses_a_region_change_and_retains_the_operation(self):
        operation_id = self.seed(state="running")
        changed = load(write_config(self.root, config={"aws": {"region": "us-east-1", "availability_zone": "us-east-1a"}}))
        result = self.build(observation=observation_demand(), config=changed).plan()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["refusal"]["reason"], "SCOPE_CHANGED")
        self.assertEqual(self.aws.mutations(), [])
        self.assertEqual(self.reopened().operation(operation_id).state, "running")

    def test_tagged_record_cannot_replace_a_confirmed_instance(self):
        operation_id = self.seed(state="running")
        controller = self.build(observation=observation_demand())
        self.aws.instances_result = [instance(instance_id="i-other", operation=operation_id, state="terminated")]
        self.aws.instances_by_id = {
            "i-seed": instance(instance_id="i-seed", operation=operation_id, state="running")
        }
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("owned_state_discrepancy", result["reasons"])
        self.assertEqual(self.aws.mutations(), [])
        operation = self.reopened().operation(operation_id)
        self.assertEqual(operation.state, "running")
        self.assertEqual(operation.instance_id, "i-seed")

    def test_shutting_down_instance_keeps_the_slot(self):
        operation_id = self.seed(state="running")
        controller = self.build(observation=observation_demand())
        self.aws.instances_result = [instance(instance_id="i-seed", operation=operation_id, state="shutting-down")]
        result = controller.apply()
        self.assertEqual(result["decision"], "wait")
        self.assertIn("slot_busy", result["reasons"])
        self.assertEqual(self.reopened().operation(operation_id).state, "terminating")
        self.assertEqual(self.aws.terminated, [])

    def test_terminal_operation_with_a_live_instance_blocks_admission(self):
        operation_id = self.seed(state="terminal")
        controller = self.build(observation=observation_demand())
        self.aws.instances_result = [instance(operation=operation_id, state="running")]
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("owned_state_discrepancy", result["reasons"])
        self.assertEqual(self.aws.mutations(), [])

    def test_lingering_terminated_record_does_not_block_the_next_launch(self):
        self.seed(state="terminal", operation_id="old-operation")
        controller = self.build(observation=observation_demand())
        self.aws.instances_result = [instance(instance_id="i-seed", operation="old-operation", state="terminated")]
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")

    def test_duplicate_instances_for_one_operation_are_refused(self):
        operation_id = self.seed(state="running")
        controller = self.build(observation=observation_demand())
        self.aws.instances_result = [
            instance(instance_id="i-a", operation=operation_id),
            instance(instance_id="i-b", operation=operation_id),
        ]
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("owned_state_discrepancy", result["reasons"])
        self.assertEqual(self.aws.mutations(), [])

    def test_unrecorded_owned_instance_blocks_a_launch(self):
        controller = self.build(observation=observation_demand())
        self.aws.instances_result = [instance(operation="unknown-operation")]
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("owned_state_discrepancy", result["reasons"])
        self.assertEqual(self.aws.mutations(), [])

    def test_a_terminated_unrecorded_instance_does_not_block_admission(self):
        # A tagged instance that the ledger never recorded, already terminated:
        # EC2 keeps listing it for a while, but it holds nothing. Report it and
        # launch, instead of refusing until the provider prunes the record.
        controller = self.build(observation=observation_demand())
        self.aws.instances_result = [
            instance(instance_id="i-gone", operation="unknown-operation", state="terminated")
        ]
        result = controller.apply()
        self.assertEqual(result["decision"], "launched", result)
        self.assertNotIn("owned_state_discrepancy", result.get("reasons", []))
        self.assertEqual(
            result["slot"]["ignored_discrepancies"][0]["reason"], "UNRECORDED_OWNED_INSTANCE"
        )
        self.assertEqual(result["slot"]["ignored_discrepancies"][0]["instance_id"], "i-gone")

    def test_a_terminated_unrecorded_instance_is_reported_by_status(self):
        controller = self.build()
        self.aws.instances_result = [
            instance(instance_id="i-gone", operation="unknown-operation", state="terminated")
        ]
        result = controller.status()
        self.assertEqual(result["decision"], "reported")
        self.assertEqual(result["slot"]["discrepancies"], [])
        self.assertEqual(
            result["slot"]["ignored_discrepancies"][0]["instance_id"], "i-gone"
        )

    def test_an_unusable_operation_tag_blocks_in_any_state(self):
        # The exception is narrow on purpose: a real operation id the ledger
        # never recorded, on a terminated instance. A missing, empty or
        # `pending` tag says nothing about ownership, so it blocks whichever
        # state the instance is in.
        for operation in (None, "", "pending"):
            for state in ("running", "terminated"):
                with self.subTest(operation=operation, state=state):
                    controller = self.build(observation=observation_demand())
                    self.aws.instances_result = [
                        instance(instance_id="i-odd", operation=operation, state=state)
                    ]
                    result = controller.apply()
                    self.assertEqual(result["decision"], "refused", result)
                    self.assertIn("owned_state_discrepancy", result["reasons"])
                    self.assertEqual(
                        result["slot"]["discrepancies"][0]["reason"],
                        "OWNED_INSTANCE_WITHOUT_OPERATION",
                    )
                    self.assertNotIn("ignored_discrepancies", result["slot"])
                    self.assertEqual(self.aws.mutations(), [])

    def test_status_reports_an_unusable_operation_tag_as_blocking(self):
        controller = self.build()
        self.aws.instances_result = [instance(instance_id="i-odd", operation="pending", state="terminated")]
        result = controller.status()
        self.assertEqual(
            result["slot"]["discrepancies"][0]["reason"], "OWNED_INSTANCE_WITHOUT_OPERATION"
        )
        self.assertNotIn("ignored_discrepancies", result["slot"])

    def test_a_live_unrecorded_instance_still_blocks_beside_a_terminated_one(self):
        controller = self.build(observation=observation_demand())
        self.aws.instances_result = [
            instance(instance_id="i-gone", operation="unknown-gone", state="terminated"),
            instance(instance_id="i-live", operation="unknown-live", state="running"),
        ]
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("owned_state_discrepancy", result["reasons"])
        self.assertEqual(
            [entry["instance_id"] for entry in result["slot"]["discrepancies"]], ["i-live"]
        )
        self.assertEqual(
            [entry["instance_id"] for entry in result["slot"]["ignored_discrepancies"]],
            ["i-gone"],
        )
        self.assertEqual(self.aws.mutations(), [])

    def test_expired_instance_is_terminated_before_new_admission(self):
        operation_id = self.seed(state="running", expires_at=self.clock.now - 10)
        controller = self.build(observation=observation_demand())
        self.aws.instances_result = [
            instance(instance_id="i-seed", operation=operation_id, expires_at=self.clock.now - 10)
        ]
        result = controller.apply()
        self.assertEqual(self.aws.terminated, ["i-seed"])
        self.assertEqual(self.reopened().operation(operation_id).state, "terminating")
        self.assertIn("expiry_cleanup", result)
        self.assertEqual(len([call for call in self.aws.calls if call[0] == "run_spot"]), 0)

    def test_denied_expiry_cleanup_stays_unresolved(self):
        operation_id = self.seed(state="running", expires_at=self.clock.now - 10)
        controller = self.build(observation=observation_demand())
        self.aws.instances_result = [
            instance(instance_id="i-seed", operation=operation_id, expires_at=self.clock.now - 10)
        ]
        self.aws.terminate_error = ProviderRefusal("AWS_REFUSED", "UnauthorizedOperation")
        result = controller.apply()
        self.assertEqual(result["decision"], "cleanup_failed")
        self.assertEqual(self.reopened().operation(operation_id).state, "running")
        self.assertEqual(self.aws.mutations(), [("terminate", ["i-seed"])])

    def test_tag_stripped_instance_blocks_replacement(self):
        operation_id = self.seed(state="running")
        controller = self.build(observation=observation_demand())
        self.aws.instances_result = []
        self.aws.instances_by_id = {"i-seed": instance(instance_id="i-seed", operation=operation_id, state="running")}
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("owned_state_discrepancy", result["reasons"])
        self.assertEqual(self.aws.mutations(), [])

    def test_terminated_instance_reconciles_to_terminal(self):
        operation_id = self.seed(state="running")
        controller = self.build(observation=observation_empty())
        self.aws.instances_result = [instance(instance_id="i-seed", operation=operation_id, state="terminated")]
        controller.apply()
        self.assertEqual(self.reopened().operation(operation_id).state, "terminal")

    def test_absent_confirmed_instance_reconciles_to_terminal(self):
        operation_id = self.seed(state="running")
        controller = self.build(observation=observation_empty())
        self.aws.instances_result = []
        self.clock.advance(3601)
        controller.apply()
        self.assertEqual(self.reopened().operation(operation_id).state, "terminal")

    def test_a_mixed_not_found_batch_keeps_the_live_operation_and_slot(self):
        from ci_burst.aws import Aws

        class NotFound(Exception):
            response = {"Error": {"Code": "InvalidInstanceID.NotFound"}}

        class MixedClient:
            """The filtered inventory misses both; the live one is still running."""

            def describe_instances(self, **kwargs):
                identifiers = kwargs.get("InstanceIds")
                if identifiers is None:  # the deployment-filtered inventory
                    return {"Reservations": []}
                if len(identifiers) > 1:
                    raise NotFound()
                if identifiers == ["i-old"]:
                    raise NotFound()
                return {
                    "Reservations": [
                        {"Instances": [{"InstanceId": "i-live", "State": {"Name": "running"}}]}
                    ]
                }

        aged = self.seed(
            operation_id="op-aged",
            instance_id="i-old",
            expires_at=self.clock.now + 2 * INSTANCE_RETENTION_SECONDS,
        )
        live = self.seed(
            operation_id="op-live",
            instance_id="i-live",
            expires_at=self.clock.now + 2 * INSTANCE_RETENTION_SECONDS,
        )
        self.clock.advance(INSTANCE_RETENTION_SECONDS + 1)
        controller = self.build(
            observation=observation_empty(),
            aws=Aws(self.config, client=MixedClient(), clock=self.clock, account="111122223333"),
        )
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("owned_state_discrepancy", result["reasons"])
        self.assertEqual(
            [entry["reason"] for entry in result["slot"]["discrepancies"]],
            ["OWNERSHIP_TAGS_MISSING"],
        )
        self.assertEqual(result["slot"]["discrepancies"][0]["instance_id"], "i-live")
        # The live operation keeps its slot; the refused decision is not proof
        # of termination.
        self.assertEqual([entry["operation"] for entry in result["slot"]["operations"]], [live])
        ledger = self.reopened()
        self.assertEqual(ledger.operation(live).state, "running")
        self.assertIsNone(ledger.operation(live).settled_micros)
        # The genuinely aged-out identifier keeps the conservative settlement.
        self.assertEqual(ledger.operation(aged).state, "terminal")
        self.assertEqual(ledger.operation(aged).detail, "instance_not_retained")
        self.assertIsNotNone(ledger.operation(aged).settled_micros)

    def test_no_secret_or_user_data_in_launch_output(self):
        controller = self.build(observation=observation_demand())
        result = controller.apply()
        dumped = json.dumps(result)
        self.assertNotIn("UserData", dumped)
        self.assertNotIn("Authorization", dumped)


class SlowRefusingObserver:
    """An observer whose refusal arrives only after the pass budget is spent."""

    def __init__(self, clock, seconds=300):
        self.clock = clock
        self.seconds = seconds
        self.calls = 0

    def observe(self):
        self.calls += 1
        self.clock.advance(self.seconds)
        raise ObservationRefusal("FORGEJO_UNREACHABLE", "slow read")


class PassDeadlineTests(ControllerCase):
    def slow_quote(self, seconds=300):
        aws = FakeAws(spot_quote=quote(clock=self.clock), clock=self.clock)
        aws.on_quote = lambda: self.clock.advance(seconds)
        return aws

    def test_a_slow_quote_read_defers_the_launch_without_mutation(self):
        controller = self.build(observation=observation_demand(), aws=self.slow_quote())
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["reasons"], ["pass_deadline_exceeded"])
        self.assertEqual(result["phases_deferred"], ["launch"])
        self.assertEqual(self.aws.mutations(), [])

    def test_a_deadline_between_candidate_quotes_defers_admission(self):
        config = load(
            write_config(
                self.root,
                config={
                    "aws": {
                        "availability_zones": [
                            {"zone": "eu-central-1a", "subnet_id": "subnet-0123456789abcdef0"},
                            {"zone": "eu-central-1b", "subnet_id": "subnet-0123456789abcdef1"},
                        ]
                    }
                },
            )
        )
        quotes = {
            ("t4g.small", "eu-central-1a"): quote(clock=self.clock),
            ("t4g.small", "eu-central-1b"): quote(clock=self.clock),
        }
        aws = FakeAws(spot_quote=quotes, clock=self.clock)
        aws.on_quote = lambda: self.clock.advance(300)
        controller = self.build(observation=observation_demand(), aws=aws, config=config)
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["reasons"], ["pass_deadline_exceeded"])
        self.assertEqual(result["phases_deferred"], ["admission", "launch"])
        self.assertEqual(aws.mutations(), [])

    def slow_final_read(self, seconds=300, **overrides):
        """A pass whose last Spot read returns after the deadline."""
        aws = FakeAws(clock=self.clock, **overrides)
        aws.on_quote = lambda: self.clock.advance(seconds)
        return aws

    def test_a_final_slow_read_without_a_quote_defers_admission(self):
        aws = self.slow_final_read(spot_quote=None)
        result = self.build(observation=observation_demand(), aws=aws).apply()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["reasons"], ["pass_deadline_exceeded"])
        self.assertEqual(result["phases_deferred"], ["admission", "launch"])
        self.assertNotIn("refusal", result)
        self.assertEqual(aws.mutations(), [])

    def test_a_final_slow_read_with_an_above_cap_quote_defers_admission(self):
        aws = self.slow_final_read(spot_quote=quote(price_micros=50_000, clock=self.clock))
        result = self.build(observation=observation_demand(), aws=aws).apply()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["reasons"], ["pass_deadline_exceeded"])
        self.assertEqual(result["phases_deferred"], ["admission", "launch"])
        self.assertNotIn("refusal", result)
        self.assertEqual(aws.mutations(), [])

    def test_a_provider_refusal_during_the_final_slow_read_defers_admission(self):
        aws = self.slow_final_read(
            spot_quote=ProviderRefusal("AWS_REFUSED", "DescribeSpotPriceHistory")
        )
        result = self.build(observation=observation_demand(), aws=aws).apply()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["reasons"], ["pass_deadline_exceeded"])
        self.assertEqual(result["phases_deferred"], ["admission", "launch"])
        self.assertNotIn("refusal", result)
        self.assertEqual(aws.mutations(), [])

    def test_a_refusal_before_the_deadline_is_unchanged(self):
        aws = FakeAws(spot_quote=quote(price_micros=50_000, clock=self.clock), clock=self.clock)
        result = self.build(observation=observation_demand(), aws=aws).apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("spot_price_above_cap", result["reasons"])
        self.assertNotIn("pass_deadline_exceeded", result["reasons"])
        self.assertNotIn("phases_deferred", result)

    def test_a_deadline_refusal_from_the_by_id_read_rolls_back_reconciliation(self):
        operation_id = self.seed(state="running", expires_at=self.clock.now + 3600)
        aws = FakeAws(spot_quote=quote(clock=self.clock), clock=self.clock)

        def refuse_by_id(instance_ids, *, deadline=None):
            aws.calls.append(("instances", list(instance_ids)))
            raise DeadlineRefusal("DescribeInstances by-id read")

        aws.instances = refuse_by_id
        result = self.build(observation=observation_demand(), aws=aws).apply()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["reasons"], ["pass_deadline_exceeded"])
        self.assertEqual(result["phases_deferred"][0], "reconcile")
        operation = self.reopened().operation(operation_id)
        self.assertEqual(operation.state, "running")
        self.assertIsNone(operation.settled_micros)
        self.assertEqual(operation.reservation_micros, 1_000_000)

    def test_a_deadline_before_expiry_cleanup_terminates_nothing(self):
        operation_id = self.seed(state="running", expires_at=self.clock.now - 10)
        aws = FakeAws(spot_quote=quote(clock=self.clock), clock=self.clock)
        aws.instances_result = [
            instance(instance_id="i-seed", operation=operation_id, expires_at=self.clock.now - 10)
        ]
        aws.on_owned_instances = lambda: self.clock.advance(300)
        controller = self.build(observation=observation_demand(), aws=aws)
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["reasons"], ["pass_deadline_exceeded"])
        self.assertIn("expire", result["phases_deferred"])
        self.assertEqual(aws.terminated, [])
        self.assertEqual([call for call in aws.calls if call[0] == "terminate"], [])

    def test_a_deadline_after_a_possibly_accepted_launch_keeps_the_intent_for_resume(self):
        aws = FakeAws(spot_quote=quote(clock=self.clock), clock=self.clock)
        aws.on_run = lambda request: self.clock.advance(300)
        aws.run_error = ProviderRefusal("AWS_UNCERTAIN", "ReadTimeout", uncertain=True)
        controller = self.build(observation=observation_demand(), aws=aws)
        first = controller.apply()
        self.assertEqual(first["decision"], "uncertain")
        self.assertNotIn("pass_deadline_exceeded", first.get("reasons", []))
        operation = self.reopened().operation(first["operation"])
        self.assertEqual(operation.state, "uncertain")
        token = operation.client_token
        aws.run_error = None
        aws.on_run = None
        second = self.build(observation=observation_demand(), aws=aws).apply()
        self.assertEqual(second["decision"], "resumed")
        runs = [call for call in aws.calls if call[0] == "run_spot"]
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0][1], runs[1][1])
        self.assertEqual(runs[1][1]["ClientToken"], token)

    def test_a_fast_pass_is_unchanged(self):
        result = self.build(observation=observation_demand()).apply()
        self.assertEqual(result["decision"], "launched")
        self.assertNotIn("phases_deferred", result)

    def test_a_slow_observation_refusal_reports_the_deadline(self):
        controller = self.build(observer=SlowRefusingObserver(self.clock))
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["reasons"], ["pass_deadline_exceeded"])
        self.assertEqual(result["phases_deferred"], ["observe", "admission", "launch"])
        self.assertEqual(result["refusal"]["reason"], "FORGEJO_UNREACHABLE")
        self.assertEqual(self.aws.mutations(), [])

    def test_a_by_id_read_that_ends_after_the_deadline_reports_both_truths(self):
        operation_id = self.seed(state="running")
        controller = self.build(observation=observation_demand())
        self.aws.instances_result = []
        self.aws.instances_by_id = {"i-seed": instance(instance_id="i-seed", state="running")}
        self.aws.on_instances = lambda: self.clock.advance(300)

        result = controller.apply()

        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["reasons"], ["pass_deadline_exceeded", "owned_state_discrepancy"])
        self.assertEqual(
            result["phases_deferred"],
            ["reconcile", "resume", "expire", "observe", "admission", "launch"],
        )
        self.assertEqual(result["slot"]["discrepancies"][0]["reason"], "OWNERSHIP_TAGS_MISSING")
        self.assertEqual(self.aws.mutations(), [])
        self.assertEqual(self.reopened().operation(operation_id).state, "running")


class InventoryClient:
    """One queued response per EC2 call, so a defect path can run to completion."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def _respond(self, name, kwargs):
        self.calls.append((name, dict(kwargs)))
        entry = self.responses.pop(0)
        if isinstance(entry, Exception):
            raise entry
        return entry

    def describe_instances(self, **kwargs):
        return self._respond("describe_instances", kwargs)

    def describe_launch_template_versions(self, **kwargs):
        return self._respond("describe_launch_template_versions", kwargs)

    def describe_spot_price_history(self, **kwargs):
        return self._respond("describe_spot_price_history", kwargs)

    def run_instances(self, **kwargs):
        return self._respond("run_instances", kwargs)


class InventoryIntegrityTests(ControllerCase):
    """A response that cannot be parsed is a refusal, not an empty fleet."""

    def controller_with(self, *responses):
        from ci_burst.aws import Aws

        client = InventoryClient(responses)
        aws = Aws(self.config, client=client, clock=self.clock, account="111122223333")
        controller = Controller(
            self.config,
            observer=FakeObserver(observation_demand()),
            aws=aws,
            ledger=Ledger(self.config.state.database, clock=self.clock),
            clock=self.clock,
        )
        return controller, client

    def launch_template_response(self):
        return {
            "LaunchTemplateVersions": [
                {
                    "LaunchTemplateId": "lt-0123456789abcdef0",
                    "VersionNumber": 3,
                    "LaunchTemplateData": {
                        "ImageId": "ami-0123456789abcdef0",
                        "InstanceType": "t4g.small",
                        "InstanceInitiatedShutdownBehavior": "terminate",
                        "UserData": "AAAA",
                    },
                }
            ]
        }

    def spot_history_response(self):
        return {
            "SpotPriceHistory": [
                {
                    "InstanceType": "t4g.small",
                    "AvailabilityZone": "eu-central-1a",
                    "ProductDescription": "Linux/UNIX",
                    "SpotPrice": "0.020000",
                    "Timestamp": datetime.fromtimestamp(self.clock.now, timezone.utc),
                }
            ]
        }

    def test_a_malformed_inventory_cannot_release_a_running_operation(self):
        operation_id = self.seed(state="running")
        self.clock.advance(3601)
        controller, client = self.controller_with(
            {},  # owned inventory: no Reservations
            {},  # by-id read for the confirmed instance
            self.launch_template_response(),
            self.spot_history_response(),
            {"Instances": [{"InstanceId": "i-replacement"}]},
        )
        with self.assertRaises(ProviderRefusal) as raised:
            controller.apply()
        self.assertEqual(raised.exception.reason, "AWS_INVENTORY_INCOMPLETE")
        self.assertTrue(raised.exception.uncertain)
        self.assertEqual([name for name, _ in client.calls], ["describe_instances"])
        operation = self.reopened().operation(operation_id)
        self.assertEqual(operation.state, "running")
        self.assertIsNone(operation.settled_micros)
        self.assertEqual(len(self.reopened().operations()), 1)

    def test_a_malformed_reservation_cannot_release_a_running_operation(self):
        operation_id = self.seed(state="running")
        self.clock.advance(3601)
        controller, client = self.controller_with(
            {"Reservations": [{}]},
            {},
            self.launch_template_response(),
            self.spot_history_response(),
            {"Instances": [{"InstanceId": "i-replacement"}]},
        )
        with self.assertRaises(ProviderRefusal) as raised:
            controller.apply()
        self.assertEqual(raised.exception.reason, "AWS_INVENTORY_INCOMPLETE")
        self.assertEqual([name for name, _ in client.calls], ["describe_instances"])
        operation = self.reopened().operation(operation_id)
        self.assertEqual(operation.state, "running")
        self.assertIsNone(operation.settled_micros)

    def test_an_entry_without_an_instance_id_cannot_be_adopted(self):
        operation_id = self.seed(state="uncertain", instance_id=None, operation_id="uncertain")
        inventory = {
            "Reservations": [
                {
                    "Instances": [
                        {
                            "State": {"Name": "running"},
                            "Tags": [
                                {"Key": MANAGED_TAG, "Value": "true"},
                                {"Key": DEPLOYMENT_TAG, "Value": "test-deployment"},
                                {"Key": OPERATION_TAG, "Value": operation_id},
                                {"Key": "ci-burst:expires-at", "Value": str(int(self.clock.now) + 3600)},
                            ],
                        }
                    ]
                }
            ]
        }
        controller, client = self.controller_with(
            inventory,
            {"Instances": [{"InstanceId": "i-resumed"}]},
        )
        with self.assertRaises(ProviderRefusal) as raised:
            controller.apply()
        self.assertEqual(raised.exception.reason, "AWS_INVENTORY_INCOMPLETE")
        self.assertTrue(raised.exception.uncertain)
        self.assertEqual([name for name, _ in client.calls], ["describe_instances"])
        operation = self.reopened().operation(operation_id)
        self.assertEqual(operation.state, "uncertain")
        self.assertIsNone(operation.instance_id)

    def test_an_empty_reservations_list_is_a_verified_empty_inventory(self):
        operation_id = self.seed(state="running")
        self.clock.advance(3601)
        controller, client = self.controller_with(
            {"Reservations": []},
            {"Reservations": []},
            self.launch_template_response(),
            self.spot_history_response(),
            {"Instances": [{"InstanceId": "i-replacement"}]},
        )
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(
            [name for name, _ in client.calls],
            [
                "describe_instances",
                "describe_instances",
                "describe_launch_template_versions",
                "describe_spot_price_history",
                "run_instances",
            ],
        )
        operations = self.reopened().operations()
        self.assertEqual(len(operations), 2)
        settled = self.reopened().operation(operation_id)
        self.assertEqual(settled.state, "terminal")
        self.assertEqual(settled.detail, "instance_not_retained")
        self.assertIsNotNone(settled.settled_micros)


class IntentScopeTests(ControllerCase):
    def test_a_deployment_rename_refuses_the_frozen_intent(self):
        controller = self.build(observation=observation_demand())
        self.aws.run_error = ProviderRefusal("AWS_UNCERTAIN", "ReadTimeout", uncertain=True)
        first = controller.apply()
        self.assertEqual(first["decision"], "uncertain")
        operation_id = first["operation"]
        frozen = self.reopened().operation(operation_id)
        sends_before = len([call for call in self.aws.calls if call[0] == "run_spot"])

        changed = load(write_config(self.root, config={"deployment": "different-deployment"}))
        self.aws.run_error = None
        result = self.build(observation=observation_empty(), aws=self.aws, config=changed).apply()

        self.assertEqual(result["decision"], "refused")
        self.assertIn("owned_state_discrepancy", result["reasons"])
        scope = [
            entry for entry in result["slot"]["discrepancies"] if entry["reason"] == "SCOPE_CHANGED"
        ]
        self.assertEqual(
            scope,
            [
                {
                    "operation": operation_id,
                    "reason": "SCOPE_CHANGED",
                    "region": "eu-central-1",
                    "account": "111122223333",
                    "deployment": "test-deployment",
                }
            ],
        )
        # The refusal names the scope without disclosing the frozen request.
        self.assertNotIn(frozen.client_token, json.dumps(result))
        self.assertNotIn("TagSpecifications", json.dumps(result))
        self.assertEqual(
            len([call for call in self.aws.calls if call[0] == "run_spot"]), sends_before
        )
        self.assertEqual(self.aws.terminated, [])
        self.assertNotIn("resumes", result)
        self.assertNotIn("operation", result)

        unchanged = self.reopened().operation(operation_id)
        self.assertEqual(unchanged.state, "uncertain")
        self.assertEqual(unchanged.updated_at, frozen.updated_at)
        self.assertEqual(unchanged.client_token, frozen.client_token)
        self.assertEqual(unchanged.request_sha256, frozen.request_sha256)
        self.assertEqual(unchanged.request_json, frozen.request_json)

    def test_plan_refuses_a_deployment_rename_without_an_aws_call(self):
        controller = self.build(observation=observation_demand())
        self.aws.run_error = ProviderRefusal("AWS_UNCERTAIN", "ReadTimeout", uncertain=True)
        first = controller.apply()
        operation_id = first["operation"]
        frozen = self.reopened().operation(operation_id)
        calls_before = list(self.aws.calls)

        changed = load(write_config(self.root, config={"deployment": "different-deployment"}))
        result = self.build(observation=observation_demand(), aws=self.aws, config=changed).plan()

        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["refusal"]["reason"], "SCOPE_CHANGED")
        self.assertEqual(self.aws.calls, calls_before)
        unchanged = self.reopened().operation(operation_id)
        self.assertEqual(unchanged.state, "uncertain")
        self.assertEqual(unchanged.updated_at, frozen.updated_at)
        self.assertEqual(unchanged.client_token, frozen.client_token)
        self.assertEqual(unchanged.request_sha256, frozen.request_sha256)
        self.assertEqual(unchanged.request_json, frozen.request_json)

    def test_the_same_deployment_still_resumes_idempotently(self):
        controller = self.build(observation=observation_demand())
        self.aws.run_error = ProviderRefusal("AWS_UNCERTAIN", "ReadTimeout", uncertain=True)
        first = controller.apply()
        self.assertEqual(first["decision"], "uncertain")
        self.aws.run_error = None
        second = self.build(observation=observation_demand(), aws=self.aws).apply()
        self.assertEqual(second["decision"], "resumed")
        self.assertEqual(second["operation"], first["operation"])
        sends = [call[1] for call in self.aws.calls if call[0] == "run_spot"]
        self.assertEqual(len(sends), 2)
        self.assertEqual(sends[0], sends[1])
        ledger = self.reopened()
        self.assertEqual(len(ledger.operations()), 1)
        self.assertEqual(ledger.operation(first["operation"]).state, "starting")

    def test_a_drained_ledger_serves_a_new_deployment_and_keeps_a_bound_history(self):
        frozen_request = {
            "TagSpecifications": [
                {
                    "ResourceType": "instance",
                    "Tags": [
                        {"Key": MANAGED_TAG, "Value": "true"},
                        {"Key": DEPLOYMENT_TAG, "Value": "test-deployment"},
                        {"Key": OPERATION_TAG, "Value": "old-op"},
                    ],
                }
            ]
        }
        old = self.seed(
            state="terminal",
            operation_id="old-op",
            instance_id="i-old",
            request=frozen_request,
        )
        self.reopened().settle(old, 2_500_000, self.clock.now)
        retained = self.reopened().operation(old)
        # The retained row carries a real deployment tag, not an unbound seed.
        self.assertEqual(_frozen_deployment(retained), "test-deployment")
        changed = load(write_config(self.root, config={"deployment": "different-deployment"}))

        result = self.build(observation=observation_demand(), config=changed).apply()

        self.assertEqual(result["decision"], "launched")
        self.assertEqual(len(result["launches"]), 1)
        request = [call[1] for call in self.aws.calls if call[0] == "run_spot"][0]
        tags = {tag["Key"]: tag["Value"] for tag in request["TagSpecifications"][0]["Tags"]}
        self.assertEqual(tags[DEPLOYMENT_TAG], "different-deployment")
        ledger = self.reopened()
        self.assertEqual(len(ledger.operations()), 2)
        old_row = ledger.operation(old)
        self.assertEqual(old_row.state, "terminal")
        self.assertEqual(old_row.request_json, retained.request_json)
        self.assertEqual(old_row.request_sha256, retained.request_sha256)
        self.assertEqual(old_row.reservation_micros, retained.reservation_micros)
        self.assertEqual(old_row.settled_micros, retained.settled_micros)
        self.assertEqual(old_row.settled_at, retained.settled_at)
        self.assertEqual(json.loads(old_row.request_json), frozen_request)

    def test_a_drained_ledger_tolerates_an_unbound_history_row(self):
        old = self.seed(state="failed", operation_id="unbound-op", instance_id=None)
        retained = self.reopened().operation(old)
        self.assertIsNone(_frozen_deployment(retained))
        changed = load(write_config(self.root, config={"deployment": "different-deployment"}))

        result = self.build(observation=observation_demand(), config=changed).apply()

        self.assertEqual(result["decision"], "launched")
        self.assertEqual(len(result["launches"]), 1)
        ledger = self.reopened()
        self.assertEqual(len(ledger.operations()), 2)
        self.assertEqual(ledger.operation(old).state, "failed")
        self.assertEqual(ledger.operation(old).request_json, retained.request_json)
        self.assertEqual(ledger.operation(old).request_sha256, retained.request_sha256)

    def test_a_history_row_nested_past_the_json_limit_does_not_stop_a_pass(self):
        # The reader of the rows for the launch evidence decodes terminal ones too, to
        # see whether a frozen request names another deployment. A request that the
        # decoder cannot take is unbound there, like any other that does not decode.
        old = self.seed(
            state="terminal",
            operation_id="nested-op",
            instance_id=None,
            reservation=0,
            age=10 * self.config.budget.window_seconds,
        )
        nested = "[" * 100_000 + "]" * 100_000
        connection = sqlite3.connect(self.config.state.database)
        self.addCleanup(connection.close)
        connection.execute("UPDATE operations SET request_json = ? WHERE id = ?", (nested, old))
        connection.commit()
        with self.assertRaises(RecursionError):
            self.reopened().operation(old).request()
        self.assertFalse((self.config.state.database.parent / "export" / "observed.json").exists())
        no_record = {"state": "missing", "considered": 0, "futile": 0}

        planned = self.build(observation=observation_demand()).plan()
        self.assertEqual(planned["decision"], "would_launch")
        self.assertEqual(planned["launch_evidence"], no_record)

        result = self.build(observation=observation_demand()).apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(result["launch_evidence"], no_record)
        self.assertEqual(len(result["launches"]), 1)
        self.assertEqual(self.reopened().operation(old).request_json, nested)


class FrozenDeploymentTests(unittest.TestCase):
    """``_frozen_deployment`` reads only a well-formed deployment tag."""

    @staticmethod
    def operation(request_json):
        return SimpleNamespace(request=lambda: json.loads(request_json))

    @staticmethod
    def tagged(tags):
        return json.dumps(
            {"TagSpecifications": [{"ResourceType": "instance", "Tags": tags}]}
        )

    def test_a_tagged_request_returns_its_deployment(self):
        request = self.tagged(
            [
                {"Key": MANAGED_TAG, "Value": "true"},
                {"Key": DEPLOYMENT_TAG, "Value": "test-deployment"},
            ]
        )
        self.assertEqual(_frozen_deployment(self.operation(request)), "test-deployment")

    def test_a_request_without_tag_specifications_is_unbound(self):
        request = json.dumps({"InstanceType": "t3.micro"})
        self.assertIsNone(_frozen_deployment(self.operation(request)))

    def test_null_tags_are_unbound(self):
        self.assertIsNone(_frozen_deployment(self.operation(self.tagged(None))))

    def test_numeric_tags_are_unbound(self):
        self.assertIsNone(_frozen_deployment(self.operation(self.tagged(42))))

    def test_a_tag_entry_that_is_not_a_dict_is_ignored(self):
        self.assertIsNone(_frozen_deployment(self.operation(self.tagged(["not-a-tag"]))))

    def test_a_deployment_tag_with_an_empty_value_is_unbound(self):
        self.assertIsNone(
            _frozen_deployment(
                self.operation(self.tagged([{"Key": DEPLOYMENT_TAG, "Value": ""}]))
            )
        )

    def test_invalid_request_json_is_unbound(self):
        self.assertIsNone(_frozen_deployment(self.operation("not json")))

    def test_a_request_that_is_not_text_is_unbound(self):
        self.assertIsNone(_frozen_deployment(self.operation(42)))

    def test_a_request_that_is_not_utf8_is_unbound(self):
        self.assertIsNone(_frozen_deployment(self.operation(b"\x80\x81")))


class FleetTests(ControllerCase):
    def fleet_config(self, max_instances=4):
        return load(write_config(self.root, config={"controller": {"max_instances": max_instances}}))

    def zone_config(
        self,
        *,
        max_instances=2,
        zones=("eu-central-1a", "eu-central-1b"),
        instance_types=None,
    ):
        aws = {
            "availability_zones": [
                {"zone": zone, "subnet_id": f"subnet-0123456789abcdef{index:x}"}
                for index, zone in enumerate(zones)
            ]
        }
        if instance_types is not None:
            aws["instance_types"] = list(instance_types)
        return load(
            write_config(
                self.root,
                config={"controller": {"max_instances": max_instances}, "aws": aws},
            )
        )

    def seed_intent(self, operation_id, *, expires_at, reservation, admitted_lifetime_seconds=3600):
        """Seed one unresolved intent, advancing the clock after each seed."""
        self.seed(
            state="intent",
            instance_id=None,
            operation_id=operation_id,
            expires_at=expires_at,
            reservation=reservation,
            admitted_lifetime_seconds=admitted_lifetime_seconds,
        )
        self.clock.advance(1)

    def test_plan_reports_the_batch_size_for_a_backlog(self):
        controller = self.build(observation=observation_demand(5), config=self.fleet_config(3))
        result = controller.plan()
        self.assertEqual(result["decision"], "would_launch")
        self.assertEqual(result["demand"], 5)
        self.assertEqual(result["free_instances"], 3)
        self.assertEqual(result["launch_count"], 3)
        self.assertEqual(result["budget"]["launch_count"], 3)
        self.assertEqual(self.aws.mutations(), [])

    def test_demand_two_within_a_four_slot_fleet_launches_two(self):
        controller = self.build(observation=observation_demand(2), config=self.fleet_config(4))
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(len(result["launches"]), 2)
        self.assertEqual(len(self.reopened().operations()), 2)

    def test_a_backlog_beyond_the_limit_launches_the_limit(self):
        controller = self.build(observation=observation_demand(6), config=self.fleet_config(4))
        result = controller.apply()
        self.assertEqual(len(result["launches"]), 4)
        self.assertEqual(len(self.reopened().operations()), 4)
        self.assertEqual(len([call for call in self.aws.calls if call[0] == "run_spot"]), 4)

    def test_the_supported_ceiling_admits_twelve_distinct_workers(self):
        controller = self.build(observation=observation_demand(20), config=self.fleet_config(12))
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(len(result["launches"]), 12)
        self.assertEqual(len([call for call in self.aws.calls if call[0] == "run_spot"]), 12)
        operations = self.reopened().operations()
        self.assertEqual(len(operations), 12)
        self.assertEqual(len({operation.id for operation in operations}), 12)
        self.assertEqual(len({operation.client_token for operation in operations}), 12)
        self.assertEqual({operation.reservation_micros for operation in operations}, {result["reservation_micros"]})
        self.assertEqual(controller.status()["budget"]["hourly_ceiling"], "0.480000")

    def test_existing_workers_leave_only_the_free_slots(self):
        # Both workers are past the claim grace, so the free slots are the bound
        # that this test is about, not the coverage of the waiting jobs.
        self.seed(
            state="running",
            operation_id="busy-a",
            instance_id="i-busy-a",
            age=self.PAST_THE_GRACE,
        )
        self.seed(
            state="running",
            operation_id="busy-b",
            instance_id="i-busy-b",
            age=self.PAST_THE_GRACE,
        )
        controller = self.build(observation=observation_demand(4), config=self.fleet_config(4))
        result = controller.apply()
        self.assertEqual(result["launch_count"], 2)
        self.assertEqual(len(result["launches"]), 2)
        self.assertEqual(len(self.reopened().operations()), 4)

    def test_a_three_zone_batch_rotates_through_the_candidate_order(self):
        config = load(
            write_config(
                self.root,
                config={
                    "controller": {"max_instances": 3},
                    "aws": {
                        "availability_zones": [
                            {"zone": "eu-central-1a", "subnet_id": "subnet-0123456789abcdef0"},
                            {"zone": "eu-central-1b", "subnet_id": "subnet-0123456789abcdef1"},
                            {"zone": "eu-central-1c", "subnet_id": "subnet-0123456789abcdef2"},
                        ]
                    },
                },
            )
        )
        quotes = {
            zone: quote(clock=self.clock, availability_zone=zone)
            for zone in ("eu-central-1a", "eu-central-1b", "eu-central-1c")
        }
        controller = self.build(
            observation=observation_demand(3),
            aws=FakeAws(spot_quote=quotes),
            config=config,
        )
        result = controller.apply()
        runs = [call[1] for call in self.aws.calls if call[0] == "run_spot"]
        self.assertEqual(
            [run["Placement"]["AvailabilityZone"] for run in runs],
            ["eu-central-1a", "eu-central-1b", "eu-central-1c"],
        )
        self.assertEqual(
            [run["SubnetId"] for run in runs],
            ["subnet-0123456789abcdef0", "subnet-0123456789abcdef1", "subnet-0123456789abcdef2"],
        )
        self.assertEqual(len({run["ClientToken"] for run in runs}), 3)
        self.assertEqual(len(result["launches"]), 3)
        self.assertEqual(
            [[attempt["zone"] for attempt in entry["attempts"]] for entry in result["launches"]],
            [["eu-central-1a"], ["eu-central-1b"], ["eu-central-1c"]],
        )

    def test_a_later_worker_is_not_committed_after_the_shared_expiry_elapses(self):
        config = load(write_config(self.root, config={"controller": {"max_instances": 2}}))
        controller = self.build(observation=observation_demand(2), config=config)
        self.aws.on_run = lambda request: self.clock.advance(3700)
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertIn("admission_expired", result["reasons"])
        self.assertEqual(len(result["launches"]), 1)
        self.assertEqual(len([call for call in self.aws.calls if call[0] == "run_spot"]), 1)
        self.assertEqual(len(self.reopened().operations()), 1)

    def test_a_stale_first_choice_skips_to_the_next_fresh_candidate(self):
        config = self.zone_config(max_instances=2)
        quotes = {
            "eu-central-1a": quote(clock=self.clock, availability_zone="eu-central-1a"),
            "eu-central-1b": quote(
                clock=self.clock,
                availability_zone="eu-central-1b",
                observed_at=self.clock.now - 100,
            ),
        }
        controller = self.build(
            observation=observation_demand(2),
            aws=FakeAws(spot_quote=quotes),
            config=config,
        )
        self.aws.on_run = lambda request: self.clock.advance(850)
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(len(result["launches"]), 2)
        second = result["launches"][1]
        self.assertEqual(second["zone"], "eu-central-1a")
        self.assertEqual(
            second["attempts"],
            [
                {
                    "zone": "eu-central-1b",
                    "instance_type": "t4g.small",
                    "outcome": "skipped",
                    "reason": "spot_price_stale",
                },
                {"zone": "eu-central-1a", "instance_type": "t4g.small", "outcome": "accepted"},
            ],
        )

    def test_a_capacity_fallback_reports_the_accepted_zone(self):
        config = self.zone_config(max_instances=1)
        quotes = {
            zone: quote(clock=self.clock, availability_zone=zone)
            for zone in ("eu-central-1a", "eu-central-1b")
        }
        aws = FakeAws(spot_quote=quotes)

        def reject_first(request):
            if request["Placement"]["AvailabilityZone"] == "eu-central-1a":
                raise ProviderRefusal("AWS_REFUSED", "InsufficientInstanceCapacity")

        aws.on_run = reject_first
        controller = self.build(observation=observation_demand(1), aws=aws, config=config)
        result = controller.apply()
        launch = result["launches"][0]
        self.assertEqual(launch["zone"], "eu-central-1b")
        self.assertEqual(launch["instance_type"], "t4g.small")
        self.assertEqual(
            launch["attempts"],
            [
                {
                    "zone": "eu-central-1a",
                    "instance_type": "t4g.small",
                    "outcome": "capacity_rejected",
                    "reason": "AWS_REFUSED",
                    "detail": "InsufficientInstanceCapacity",
                },
                {"zone": "eu-central-1b", "instance_type": "t4g.small", "outcome": "accepted"},
            ],
        )
        operation = self.reopened().operation(result["operation"])
        self.assertEqual(operation.request()["Placement"]["AvailabilityZone"], "eu-central-1b")

    def test_four_workers_over_two_zones_start_alternately(self):
        config = self.zone_config(max_instances=4)
        quotes = {
            zone: quote(clock=self.clock, availability_zone=zone)
            for zone in ("eu-central-1a", "eu-central-1b")
        }
        controller = self.build(
            observation=observation_demand(4),
            aws=FakeAws(spot_quote=quotes),
            config=config,
        )
        result = controller.apply()
        runs = [call[1] for call in self.aws.calls if call[0] == "run_spot"]
        self.assertEqual(
            [run["Placement"]["AvailabilityZone"] for run in runs],
            ["eu-central-1a", "eu-central-1b", "eu-central-1a", "eu-central-1b"],
        )
        self.assertEqual(
            [entry["zone"] for entry in result["launches"]],
            ["eu-central-1a", "eu-central-1b", "eu-central-1a", "eu-central-1b"],
        )
        self.assertEqual(len({entry["instance_id"] for entry in result["launches"]}), 4)

    def test_a_batch_stays_on_the_preferred_type_and_still_alternates_zones(self):
        config = self.zone_config(
            max_instances=4, instance_types=["t4g.small", "c7g.large"]
        )
        quotes = {
            (instance_type, zone): quote(
                clock=self.clock, availability_zone=zone, instance_type=instance_type
            )
            for instance_type in ("t4g.small", "c7g.large")
            for zone in ("eu-central-1a", "eu-central-1b")
        }
        controller = self.build(
            observation=observation_demand(4),
            aws=FakeAws(spot_quote=quotes),
            config=config,
        )
        result = controller.apply()
        runs = [call[1] for call in self.aws.calls if call[0] == "run_spot"]
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(
            [(run["InstanceType"], run["Placement"]["AvailabilityZone"]) for run in runs],
            [
                ("t4g.small", "eu-central-1a"),
                ("t4g.small", "eu-central-1b"),
                ("t4g.small", "eu-central-1a"),
                ("t4g.small", "eu-central-1b"),
            ],
        )
        self.assertEqual(
            [entry["instance_type"] for entry in result["launches"]],
            ["t4g.small"] * 4,
        )

    def test_allowance_caps_a_batch_and_notes_the_cap(self):
        config = load(
            write_config(
                self.root,
                config={
                    "controller": {"max_instances": 4},
                    "budget": {"allowance": "1.08"},
                },
            )
        )
        controller = self.build(observation=observation_demand(6), config=config)
        result = controller.apply()
        self.assertEqual(result["launch_count"], 2)
        self.assertEqual(len(result["launches"]), 2)
        self.assertIn("budget_capped_batch", result["notes"])
        totals = self.totals(controller)
        self.assertEqual(totals["committed"], 1_079_336)
        self.assertLess(totals["spend"], 2_000)
        window = current_window(self.clock.now, config.budget.window_seconds)
        self.assertEqual(self.reopened().window_launches(window), 2)

    def test_unresolved_intents_resume_in_creation_order(self):
        expiries = {}
        reservations = {"third": 640_000, "second": 540_000, "first": 440_000}
        for operation_id in ("third", "second", "first"):
            expiries[operation_id] = self.clock.now + 3600
            self.seed_intent(
                operation_id,
                expires_at=expiries[operation_id],
                reservation=reservations[operation_id],
            )
        controller = self.build(observation=observation_demand())
        result = controller.apply()
        self.assertEqual(result["decision"], "resumed")
        self.assertEqual(len([call for call in self.aws.calls if call[0] == "run_spot"]), 3)
        resumes = result["resumes"]
        self.assertEqual(
            [entry["operation"] for entry in resumes], ["third", "second", "first"]
        )
        self.assertEqual(
            [entry["expires_at"] for entry in resumes],
            [expiries["third"], expiries["second"], expiries["first"]],
        )
        self.assertEqual(
            [entry["reservation"] for entry in resumes],
            ["0.640000", "0.540000", "0.440000"],
        )
        self.assertEqual([entry["reasons"] for entry in resumes], [[], [], []])
        self.assertEqual([entry["attempts"] for entry in resumes], [[], [], []])
        self.assertEqual(len({entry["instance_id"] for entry in resumes}), 3)
        self.assertEqual(
            set(resumes[0]),
            {
                "operation",
                "decision",
                "reasons",
                "instance_id",
                "expires_at",
                "reservation",
                "attempts",
            },
        )
        # The top level names the last resumed intent with its own fields.
        self.assertEqual(result["operation"], "first")
        self.assertEqual(result["expires_at"], expiries["first"])
        self.assertEqual(result["reservation"], "0.440000")
        self.assertIsNotNone(result["instance_id"])
        self.assertEqual(result["instance_id"], resumes[-1]["instance_id"])
        self.assertNotIn("reasons", result)
        self.assertNotIn("refusal", result)
        self.assertNotIn("attempts", result)
        operations = self.reopened().operations()
        self.assertEqual({operation.state for operation in operations}, {"starting"})

    def test_resume_uncertainty_keeps_the_deciding_intents_own_expiry(self):
        # Distinct expiries within the configured lifetime, so that each intent is told apart and is sent.
        first_expiry = self.clock.now + 3600
        self.seed_intent("third", expires_at=first_expiry, reservation=440_000)
        second_expiry = self.clock.now + 3540
        self.seed_intent("second", expires_at=second_expiry, reservation=540_000)
        self.seed_intent("first", expires_at=self.clock.now + 3480, reservation=640_000)
        controller = self.build(observation=observation_demand())
        runs = []

        def second_is_uncertain(request):
            runs.append(request)
            if len(runs) == 2:
                self.aws.run_error = ProviderRefusal("AWS_UNCERTAIN", "ReadTimeout", uncertain=True)

        self.aws.on_run = second_is_uncertain
        result = controller.apply()
        self.assertEqual(result["decision"], "uncertain")
        self.assertEqual(result["operation"], "second")
        self.assertEqual(result["expires_at"], second_expiry)
        self.assertEqual(result["reservation"], "0.540000")
        self.assertNotIn("instance_id", result)
        self.assertNotIn("reasons", result)
        self.assertNotIn("attempts", result)
        self.assertEqual(result["refusal"]["reason"], "AWS_UNCERTAIN")
        # The third intent is not retried after the unsuccessful one.
        self.assertEqual(len(runs), 2)
        resumed, uncertain = result["resumes"]
        self.assertEqual([resumed["operation"], uncertain["operation"]], ["third", "second"])
        self.assertEqual(resumed["decision"], "resumed")
        self.assertEqual(resumed["expires_at"], first_expiry)
        self.assertEqual(resumed["reservation"], "0.440000")
        self.assertIsNotNone(resumed["instance_id"])
        self.assertIsNone(uncertain["instance_id"])
        self.assertEqual(uncertain["expires_at"], second_expiry)
        self.assertEqual(uncertain["reservation"], "0.540000")
        self.assertEqual(uncertain["reasons"], [])
        self.assertEqual(uncertain["decision"], "uncertain")
        self.assertEqual(uncertain["refusal"]["reason"], "AWS_UNCERTAIN")
        self.assertEqual(
            set(uncertain),
            {
                "operation",
                "decision",
                "reasons",
                "instance_id",
                "expires_at",
                "reservation",
                "attempts",
                "refusal",
            },
        )
        ledger = self.reopened()
        self.assertEqual(ledger.operation("third").state, "starting")
        self.assertEqual(ledger.operation("third").instance_id, resumed["instance_id"])
        self.assertEqual(ledger.operation("second").state, "uncertain")
        self.assertEqual(ledger.operation("first").state, "intent")

    def assert_resume_refused_for_lifetime(
        self, operation_id, expires_at, reason="unresolved_intent_lifetime_mismatch"
    ):
        """Apply with one seeded intent and check the refusal left it untouched."""
        before = self.reopened().operation(operation_id)
        controller = self.build(observation=observation_demand())
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["reasons"], [reason])
        self.assertEqual(result["operation"], operation_id)
        self.assertEqual(result["expires_at"], expires_at)
        self.assertEqual([call for call in self.aws.calls if call[0] == "run_spot"], [])
        self.assertEqual(self.aws.mutations(), [])
        after = self.reopened().operation(operation_id)
        self.assertEqual(after.state, "intent", "the unresolved ownership stays")
        self.assertEqual(after.request_json, before.request_json)
        self.assertEqual(after.client_token, before.client_token)
        self.assertEqual(after, before)

    def test_resume_refuses_an_intent_admitted_under_another_lifetime(self):
        # An intent that an earlier configuration admitted for 1800 seconds keeps its frozen expiry tag. Once the file
        # says 3600, apply passes the CLI check, but the intent's tag would not match the worker's own timers (#138).
        for seconds in (1800, 7200):
            with self.subTest(seconds=seconds):
                self.setUp()
                expiry = self.clock.now + seconds
                self.seed_intent("earlier", expires_at=expiry, reservation=440_000, admitted_lifetime_seconds=seconds)
                self.assert_resume_refused_for_lifetime("earlier", expiry)

    def test_resume_refuses_an_intent_that_records_no_lifetime(self):
        # A row from before schema 5 records no admitted lifetime, and its expiry less its creation time cannot stand
        # in for one: 3400 seconds is a 3400-second intent or a 3600-second one written 200 seconds into its pass.
        for seconds in (3400, 3600):
            with self.subTest(seconds=seconds):
                self.setUp()
                expiry = self.clock.now + seconds
                self.seed_intent("legacy", expires_at=expiry, reservation=440_000, admitted_lifetime_seconds=None)
                self.assertIsNone(self.reopened().operation("legacy").admitted_lifetime_seconds)
                self.assert_resume_refused_for_lifetime("legacy", expiry)

    def test_resume_sends_an_intent_admitted_under_the_configured_lifetime_whenever_it_was_written(self):
        # Written 400 seconds into its pass, so its expiry is 3200 seconds after its creation: the recorded lifetime,
        # not the arithmetic on the timestamps, decides.
        expiry = self.clock.now + 3600 - 400
        self.seed_intent("current", expires_at=expiry, reservation=440_000)
        before = self.reopened().operation("current")
        self.assertEqual(before.admitted_lifetime_seconds, 3600)
        self.assertEqual(before.expires_at - before.created_at, 3200)
        result = self.build(observation=observation_demand()).apply()
        self.assertEqual(len([call for call in self.aws.calls if call[0] == "run_spot"]), 1)
        self.assertEqual(result["resumes"][0]["decision"], "resumed")
        self.assertEqual(result["resumes"][0]["expires_at"], expiry)

    def test_resume_refuses_an_intent_older_than_the_resume_age(self):
        # The expiry tag counts from the batch's admission and the worker's own lifetime from its boot, so every late
        # send shortens the tag; past 900 seconds of intent age the resume is refused instead of sent (#222).
        # The intent is refused with its ownership kept, although the provider would accept the request. 3599 seconds
        # is the last age before the intent's own lifetime elapses.
        for age in (900.5, 901, 1800, 3599):
            with self.subTest(age=age):
                self.setUp()
                self.seed(state="intent", instance_id=None, operation_id="late", age=age)
                self.assert_resume_refused_for_lifetime(
                    "late", self.clock.now - age + 3600, reason="unresolved_intent_lifetime_short"
                )

    def test_resume_sends_an_intent_up_to_the_resume_age(self):
        # The limit is exclusive of its own value: an intent exactly 900 seconds old is still sent, a greater age is
        # not (#222).
        for age in (0, 60, 350, 899, 900):
            with self.subTest(age=age):
                self.setUp()
                self.seed(state="intent", instance_id=None, operation_id="prompt", age=age)
                self.assertEqual(self.clock.now - self.reopened().operation("prompt").created_at, age)
                result = self.build(observation=observation_demand()).apply()
                self.assertEqual(len([call for call in self.aws.calls if call[0] == "run_spot"]), 1)
                self.assertEqual(result["decision"], "resumed")
                self.assertEqual(result["resumes"][0]["decision"], "resumed")
                self.assertEqual(self.reopened().operation("prompt").state, "starting")

    def test_resume_reports_the_lifetime_mismatch_before_the_resume_age(self):
        # A legacy row that is also older than the resume age keeps the reason that the upgrade documentation names.
        # The row is 901 seconds old and its own lifetime has not elapsed, so the age check and the mismatch check both
        # apply and only their order decides the reason.
        age = 901
        self.seed(state="intent", instance_id=None, operation_id="legacy", age=age, admitted_lifetime_seconds=None)
        legacy = self.reopened().operation("legacy")
        self.assertIsNone(legacy.admitted_lifetime_seconds)
        self.assertGreater(self.clock.now - legacy.created_at, 900, "older than the resume age")
        self.assertGreater(legacy.expires_at, self.clock.now, "its own lifetime has not elapsed")
        self.assert_resume_refused_for_lifetime("legacy", self.clock.now - age + 3600)

    def test_apply_refuses_another_worker_lifetime_before_any_state_or_provider_call(self):
        config = load(write_config(self.root, config={"aws": {"max_lifetime_seconds": 1800}}))
        controller = self.build(observation=observation_demand(), config=config)
        with self.assertRaises(ConfigRefusal) as raised:
            controller.apply()
        self.assertEqual(raised.exception.reason, "WORKER_LIFETIME_MISMATCH")
        self.assertEqual(self.aws.calls, [])
        database = config.state.database
        self.assertFalse(database.exists(), "no ledger was created")
        self.assertFalse(Path(str(database) + ".lock").exists(), "no writer lock was taken")
        # Only admission refuses: the other commands still run under the same file.
        planned = controller.plan()
        self.assertEqual(planned["decision"], "would_launch")
        self.assertEqual(self.build(config=config).status()["command"], "status")
        self.assertEqual(self.build(config=config).reap()["decision"], "planned")
        self.assertFalse(database.exists(), "nothing but apply may create the ledger")

    def test_a_new_admission_records_the_configured_lifetime(self):
        result = self.build(observation=observation_demand()).apply()
        self.assertEqual(result["decision"], "launched")
        operation = self.reopened().operation(result["launches"][0]["operation"])
        self.assertEqual(operation.admitted_lifetime_seconds, 3600)
        self.assertEqual(operation.expires_at - operation.created_at, 3600)

    def test_resume_stops_at_an_intent_whose_lifetime_elapsed(self):
        first_expiry = self.clock.now + 3600
        self.seed_intent("third", expires_at=first_expiry, reservation=440_000)
        second_expiry = self.clock.now + 30
        self.seed_intent("second", expires_at=second_expiry, reservation=540_000)
        self.seed_intent("first", expires_at=self.clock.now + 10800, reservation=640_000)
        controller = self.build(observation=observation_demand())
        self.aws.on_run = lambda request: self.clock.advance(120)
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["reasons"], ["unresolved_intent_lifetime_elapsed"])
        self.assertEqual(result["operation"], "second")
        self.assertEqual(result["expires_at"], second_expiry)
        self.assertEqual(result["reservation"], "0.540000")
        self.assertNotIn("instance_id", result)
        self.assertNotIn("refusal", result)
        self.assertNotIn("attempts", result)
        runs = [call for call in self.aws.calls if call[0] == "run_spot"]
        self.assertEqual(len(runs), 1)
        resumed, elapsed = result["resumes"]
        self.assertEqual([resumed["operation"], elapsed["operation"]], ["third", "second"])
        self.assertEqual(resumed["expires_at"], first_expiry)
        self.assertEqual(resumed["reservation"], "0.440000")
        self.assertEqual(elapsed["expires_at"], second_expiry)
        self.assertEqual(elapsed["reservation"], "0.540000")
        self.assertEqual(elapsed["decision"], "refused")
        self.assertEqual(elapsed["reasons"], ["unresolved_intent_lifetime_elapsed"])
        self.assertIsNone(elapsed["instance_id"])
        self.assertEqual(elapsed["attempts"], [])
        self.assertEqual(
            set(elapsed),
            {
                "operation",
                "decision",
                "reasons",
                "instance_id",
                "expires_at",
                "reservation",
                "attempts",
            },
        )
        self.assertNotIn("attempts", result)
        ledger = self.reopened()
        self.assertEqual(ledger.operation("third").state, "starting")
        self.assertEqual(ledger.operation("second").state, "intent")
        self.assertEqual(ledger.operation("first").state, "intent")

    def test_resume_stops_at_an_intent_whose_client_token_expired(self):
        first_expiry = self.clock.now + 3600
        self.seed_intent("third", expires_at=first_expiry, reservation=440_000)
        second_expiry = self.clock.now + 100_000
        self.seed_intent("second", expires_at=second_expiry, reservation=540_000)
        self.seed_intent("first", expires_at=self.clock.now + 200_000, reservation=640_000)
        controller = self.build(observation=observation_demand())
        self.aws.on_run = lambda request: self.clock.advance(25 * 3600)
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["reasons"], ["unresolved_intent_expired"])
        self.assertEqual(result["operation"], "second")
        self.assertEqual(result["expires_at"], second_expiry)
        self.assertEqual(result["reservation"], "0.540000")
        self.assertNotIn("instance_id", result)
        self.assertNotIn("refusal", result)
        self.assertNotIn("attempts", result)
        runs = [call for call in self.aws.calls if call[0] == "run_spot"]
        self.assertEqual(len(runs), 1)
        resumed, expired = result["resumes"]
        self.assertEqual([resumed["operation"], expired["operation"]], ["third", "second"])
        self.assertEqual(resumed["expires_at"], first_expiry)
        self.assertEqual(resumed["reservation"], "0.440000")
        self.assertEqual(expired["expires_at"], second_expiry)
        self.assertEqual(expired["reservation"], "0.540000")
        self.assertEqual(expired["decision"], "refused")
        self.assertEqual(expired["reasons"], ["unresolved_intent_expired"])
        self.assertIsNone(expired["instance_id"])
        self.assertEqual(expired["attempts"], [])
        self.assertEqual(
            set(expired),
            {
                "operation",
                "decision",
                "reasons",
                "instance_id",
                "expires_at",
                "reservation",
                "attempts",
            },
        )
        self.assertNotIn("attempts", result)
        ledger = self.reopened()
        self.assertEqual(ledger.operation("third").state, "starting")
        self.assertEqual(ledger.operation("second").state, "intent")
        self.assertEqual(ledger.operation("first").state, "intent")

    def test_lowered_limit_waits_and_never_terminates(self):
        self.seed(state="running", operation_id="busy-a", instance_id="i-busy-a")
        self.seed(state="running", operation_id="busy-b", instance_id="i-busy-b")
        controller = self.build(observation=observation_demand(4), config=self.fleet_config(1))
        self.aws.instances_result = [
            instance(instance_id="i-busy-a", operation="busy-a", expires_at=self.clock.now + 3000),
            instance(instance_id="i-busy-b", operation="busy-b", expires_at=self.clock.now + 3000),
        ]
        result = controller.apply()
        self.assertEqual(result["decision"], "wait")
        self.assertIn("slot_busy", result["reasons"])
        self.assertIn("above_configured_limit", result["notes"])
        self.assertEqual(self.aws.mutations(), [])
        self.assertEqual(self.aws.terminated, [])

    def test_a_failed_launch_stops_the_rest_of_the_batch(self):
        controller = self.build(observation=observation_demand(3), config=self.fleet_config(3))
        runs = []

        def fail_second(request):
            runs.append(request)
            if len(runs) == 2:
                self.aws.run_error = ProviderRefusal("AWS_REFUSED", "UnauthorizedOperation")

        self.aws.on_run = fail_second
        result = controller.apply()
        self.assertEqual(result["decision"], "launch_failed")
        self.assertEqual(len([call for call in self.aws.calls if call[0] == "run_spot"]), 2)
        self.assertEqual(
            [entry["decision"] for entry in result["launches"]],
            ["launched", "launch_failed"],
        )
        self.assertIsNone(result["launches"][1]["instance_id"])
        operations = self.reopened().operations()
        self.assertEqual(len(operations), 2)
        self.assertEqual({operation.state for operation in operations}, {"starting", "failed"})

    def test_status_reports_the_controller_limit_and_window_budget(self):
        config = self.fleet_config(4)
        controller = self.build(config=config)
        self.seed(state="running", reservation=540_000)
        result = controller.status()
        self.assertEqual(result["controller"], {"max_instances": 4})
        self.assertEqual(
            result["budget"]["window_start"],
            current_window(self.clock.now, config.budget.window_seconds),
        )
        self.assertEqual(result["budget"]["window_seconds"], 86400)
        self.assertEqual(result["budget"]["allowance"], "10.000000")
        self.assertEqual(result["budget"]["spend"], "0.000667")
        self.assertEqual(result["budget"]["committed"], "0.540001")
        self.assertEqual(result["budget"]["remaining"], "9.459999")
        self.assertEqual(result["budget"]["launches"], 1)
        self.assertEqual(result["budget"]["busy_instances"], 1)
        self.assertEqual(result["budget"]["hourly_ceiling"], "0.160000")


class ClaimGraceTests(ControllerCase):
    """A recent launch covers one waiting job until the claim grace ends.

    The default limit of 1 ends in ``slot_busy`` before the grace matters, so
    every case that expects ``awaiting_claim`` or a launch raises the limit
    above the number of seeded operations.
    """

    GRACE = 300

    def fleet(self, max_instances=4, **controller):
        values = {"max_instances": max_instances, **controller}
        return load(write_config(self.root, config={"controller": values}))

    def seed_worker(self, name, state="running"):
        """Seed one owned operation, created at the clock's current time."""
        return self.seed(state=state, operation_id=name, instance_id="i-" + name)

    def report(self, *workers):
        """List each ``(name, provider state)`` so that the ledger matches the provider."""
        self.aws.instances_result = [
            instance(instance_id="i-" + name, operation=name, state=state)
            for name, state in workers
        ]

    def launches(self):
        return [call for call in self.aws.calls if call[0] == "run_spot"]

    def operation_ids(self):
        return [operation.id for operation in self.reopened().operations()]

    # -- a recent launch covers a job ------------------------------------
    def assert_a_worker_covers_its_job(self, state, provider_state):
        self.seed_worker("booting", state)
        controller = self.build(observation=observation_demand(1), config=self.fleet())
        self.report(("booting", provider_state))
        result = controller.apply()
        self.assertEqual(result["decision"], "wait")
        self.assertIn("awaiting_claim", result["reasons"])
        self.assertNotIn("slot_busy", result["reasons"])
        self.assertEqual(result["demand"], 1)
        self.assertEqual(result["recent_launches"], 1)
        self.assertEqual(result["launch_count"], 0)
        # No launch intent, reservation or instance is created.
        self.assertEqual(self.aws.mutations(), [])
        self.assertEqual(self.operation_ids(), ["booting"])

    def test_a_starting_worker_covers_its_job(self):
        self.assert_a_worker_covers_its_job("starting", "pending")

    def test_a_running_worker_covers_its_job(self):
        self.assert_a_worker_covers_its_job("running", "running")

    def test_demand_above_the_recent_launches_requests_the_rest(self):
        self.seed_worker("first", "starting")
        self.seed_worker("second", "running")
        controller = self.build(observation=observation_demand(3), config=self.fleet())
        self.report(("first", "pending"), ("second", "running"))
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(result["demand"], 3)
        self.assertEqual(result["recent_launches"], 2)
        self.assertEqual(result["free_instances"], 2)
        self.assertEqual(result["launch_count"], 1)
        self.assertEqual(len(result["launches"]), 1)
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(len(self.operation_ids()), 3)

    def test_waiting_jobs_fewer_than_the_recent_launches_wait(self):
        self.seed_worker("first", "starting")
        self.seed_worker("second", "running")
        controller = self.build(observation=observation_demand(1), config=self.fleet())
        self.report(("first", "pending"), ("second", "running"))
        result = controller.apply()
        # The demand left uncovered is zero, never negative: nothing is requested.
        self.assertEqual(result["decision"], "wait")
        self.assertIn("awaiting_claim", result["reasons"])
        self.assertEqual(result["demand"], 1)
        self.assertEqual(result["recent_launches"], 2)
        self.assertEqual(result["free_instances"], 2)
        self.assertEqual(result["launch_count"], 0)
        self.assertEqual(self.aws.mutations(), [])
        self.assertEqual(len(self.operation_ids()), 2)

    def test_a_repeat_tick_does_not_launch_a_second_worker_for_the_same_job(self):
        controller = self.build(observation=observation_demand(1), config=self.fleet())
        first = controller.apply()
        self.assertEqual(first["decision"], "launched")
        self.aws.instances_result = [instance(operation=first["operation"], state="running")]
        self.clock.advance(60)
        repeat = controller.apply()
        self.assertEqual(repeat["decision"], "wait")
        self.assertIn("awaiting_claim", repeat["reasons"])
        self.assertEqual(repeat["recent_launches"], 1)
        self.assertEqual(len(self.launches()), 1)
        # The worker never claims the job: once the grace has ended from the
        # launch, the job that is still waiting gets a replacement.
        self.clock.advance(self.GRACE - 60)
        replacement = controller.apply()
        self.assertEqual(replacement["decision"], "launched")
        self.assertEqual(replacement["recent_launches"], 0)
        self.assertEqual(len(self.launches()), 2)

    # -- what covers nothing ----------------------------------------------
    def test_a_terminating_worker_covers_no_job_but_keeps_its_slot(self):
        operation_id = self.seed_worker("ending", "running")
        controller = self.build(observation=observation_demand(1), config=self.fleet())
        self.report(("ending", "shutting-down"))
        result = controller.apply()
        # Reconciliation moves the row to terminating before admission counts.
        self.assertEqual(self.reopened().operation(operation_id).state, "terminating")
        self.assertEqual(result["decision"], "launched")
        self.assertNotIn("awaiting_claim", result["reasons"])
        self.assertEqual(result["recent_launches"], 0)
        self.assertEqual(result["free_instances"], 3)
        self.assertEqual(result["launch_count"], 1)
        self.assertEqual(len(self.launches()), 1)

    def test_a_terminating_worker_still_fills_the_last_slot(self):
        self.seed_worker("ending", "terminating")
        controller = self.build(observation=observation_demand(1), config=self.fleet(max_instances=1))
        result = controller.plan()
        self.assertEqual(result["decision"], "wait")
        self.assertIn("slot_busy", result["reasons"])
        self.assertEqual(result["recent_launches"], 0)

    def test_a_recent_worker_that_reaches_a_terminal_state_covers_no_job(self):
        operation_id = self.seed_worker("failed-boot", "starting")
        controller = self.build(observation=observation_demand(1), config=self.fleet())
        self.report(("failed-boot", "terminated"))
        result = controller.apply()
        self.assertEqual(self.reopened().operation(operation_id).state, "terminal")
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(result["recent_launches"], 0)
        self.assertEqual(result["free_instances"], 4)
        self.assertEqual(result["launch_count"], 1)

    def test_only_a_starting_or_running_worker_covers_a_job(self):
        # plan reads the ledger as stored, so every state is counted unreconciled.
        for name, state in (
            ("booting", "starting"),
            ("busy", "running"),
            ("ending", "terminating"),
            ("pending", "intent"),
            ("unknown", "uncertain"),
            ("finished", "terminal"),
            ("rejected", "failed"),
        ):
            self.seed(
                state=state,
                operation_id=name,
                instance_id=None if state in ("intent", "uncertain") else "i-" + name,
            )
        # Five operations are not terminal or failed, so seven slots stay free.
        controller = self.build(observation=observation_demand(7), config=self.fleet(max_instances=12))
        result = controller.plan()
        self.assertEqual(result["decision"], "would_launch")
        self.assertEqual(result["free_instances"], 7)
        self.assertEqual(result["recent_launches"], 2)
        self.assertEqual(result["launch_count"], 5)

    # -- the grace ends ---------------------------------------------------
    def apply_for_a_worker_of_age(self, age, **controller):
        """Apply for one waiting job when the only owned worker is ``age`` seconds old."""
        self.seed_worker("aged", "running")
        self.clock.advance(age)
        built = self.build(observation=observation_demand(1), config=self.fleet(**controller))
        self.report(("aged", "running"))
        return built.apply()

    def test_a_worker_just_inside_the_default_grace_still_covers_its_job(self):
        result = self.apply_for_a_worker_of_age(self.GRACE - 1)
        self.assertEqual(result["decision"], "wait")
        self.assertIn("awaiting_claim", result["reasons"])
        self.assertEqual(result["recent_launches"], 1)

    def test_a_worker_at_the_default_grace_covers_nothing(self):
        # The age must be less than the grace, so equal is no longer recent.
        result = self.apply_for_a_worker_of_age(self.GRACE)
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(result["recent_launches"], 0)
        self.assertEqual(result["free_instances"], 3)
        self.assertEqual(result["launch_count"], 1)
        self.assertEqual(len(self.operation_ids()), 2)

    def test_a_shorter_configured_grace_ends_sooner(self):
        result = self.apply_for_a_worker_of_age(60, claim_grace_seconds=60)
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(result["recent_launches"], 0)

    def test_a_worker_just_inside_a_shorter_configured_grace_still_covers(self):
        result = self.apply_for_a_worker_of_age(59, claim_grace_seconds=60)
        self.assertEqual(result["decision"], "wait")
        self.assertEqual(result["recent_launches"], 1)

    def test_a_longer_configured_grace_outlasts_the_default(self):
        result = self.apply_for_a_worker_of_age(self.GRACE * 2, claim_grace_seconds=1800)
        self.assertEqual(result["decision"], "wait")
        self.assertIn("awaiting_claim", result["reasons"])
        self.assertEqual(result["recent_launches"], 1)

    def test_the_age_is_the_recorded_creation_time_not_the_provider_launch_time(self):
        operation_id = self.seed_worker("booting", "running")
        controller = self.build(observation=observation_demand(1), config=self.fleet())
        # The provider reports a launch an hour ago: reconciliation records it,
        # and the grace still ages from the ledger's own creation time.
        self.aws.instances_result = [
            replace(
                instance(instance_id="i-booting", operation="booting", state="running"),
                launch_time=self.clock.now - 3600,
            )
        ]
        result = controller.apply()
        self.assertEqual(self.reopened().operation(operation_id).launch_time, self.clock.now - 3600)
        self.assertEqual(result["decision"], "wait")
        self.assertIn("awaiting_claim", result["reasons"])
        self.assertEqual(result["recent_launches"], 1)

    def test_a_restart_inside_the_grace_neither_forgets_nor_extends_the_launch(self):
        config = self.fleet()
        first = self.build(observation=observation_demand(1), config=config).apply()
        self.assertEqual(first["decision"], "launched")
        created_at = self.reopened().operation(first["operation"]).created_at
        self.aws.instances_result = [instance(operation=first["operation"], state="running")]
        # A fresh controller and ledger model a restarted process.
        self.clock.advance(200)
        restarted = self.build(observation=observation_demand(1), aws=self.aws, config=config)
        held = restarted.apply()
        self.assertEqual(held["decision"], "wait")
        self.assertIn("awaiting_claim", held["reasons"])
        self.assertEqual(held["recent_launches"], 1)
        self.assertEqual(self.reopened().operation(first["operation"]).created_at, created_at)
        # The second restart starts only 100 seconds after the first, but the
        # launch is 300 seconds old: the grace ran from its creation.
        self.clock.advance(100)
        again = self.build(observation=observation_demand(1), aws=self.aws, config=config)
        replaced = again.apply()
        self.assertEqual(replaced["decision"], "launched")
        self.assertEqual(replaced["recent_launches"], 0)
        self.assertEqual(len(self.launches()), 2)

    # -- the existing reasons keep precedence ------------------------------
    def test_an_owned_state_discrepancy_keeps_precedence(self):
        self.seed_worker("booting", "running")
        controller = self.build(observation=observation_demand(1), config=self.fleet())
        self.aws.instances_result = [
            instance(instance_id="i-booting", operation="booting", state="running"),
            instance(instance_id="i-stray", operation="unknown-operation", state="running"),
        ]
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("owned_state_discrepancy", result["reasons"])
        self.assertNotIn("awaiting_claim", result["reasons"])
        # The pass ends before admission computes a decision, so it adds no count.
        self.assertNotIn("recent_launches", result)
        self.assertEqual(self.aws.mutations(), [])

    def test_a_busy_slot_keeps_precedence_and_reports_the_recent_launches(self):
        self.seed_worker("first", "running")
        self.seed_worker("second", "starting")
        controller = self.build(
            observation=observation_demand(1), config=self.fleet(max_instances=2)
        )
        self.report(("first", "running"), ("second", "pending"))
        result = controller.apply()
        self.assertEqual(result["decision"], "wait")
        self.assertIn("slot_busy", result["reasons"])
        self.assertNotIn("awaiting_claim", result["reasons"])
        self.assertEqual(result["free_instances"], 0)
        self.assertEqual(result["recent_launches"], 2)
        self.assertEqual(self.aws.mutations(), [])

    def test_the_default_limit_of_one_ends_in_a_busy_slot_first(self):
        self.seed_worker("booting", "running")
        controller = self.build(observation=observation_demand(1))
        self.assertEqual(self.config.controller.max_instances, 1)
        self.report(("booting", "running"))
        result = controller.apply()
        self.assertEqual(result["decision"], "wait")
        self.assertIn("slot_busy", result["reasons"])
        self.assertNotIn("awaiting_claim", result["reasons"])
        self.assertEqual(result["recent_launches"], 1)

    def test_no_runnable_demand_keeps_precedence_and_reports_the_recent_launches(self):
        self.seed_worker("booting", "running")
        controller = self.build(observation=observation_empty(), config=self.fleet())
        self.report(("booting", "running"))
        result = controller.apply()
        self.assertEqual(result["decision"], "wait")
        self.assertIn("no_runnable_demand", result["reasons"])
        self.assertNotIn("awaiting_claim", result["reasons"])
        self.assertEqual(result["demand"], 0)
        self.assertEqual(result["recent_launches"], 1)
        self.assertEqual(self.aws.mutations(), [])

    # -- the bounds do not change -------------------------------------------
    def test_a_decision_that_refuses_for_the_price_reports_the_recent_launches(self):
        self.seed_worker("booting", "running")
        aws = FakeAws(spot_quote=quote(price_micros=50_000, clock=self.clock))
        controller = self.build(observation=observation_demand(2), aws=aws, config=self.fleet())
        self.report(("booting", "running"))
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("spot_price_above_cap", result["reasons"])
        self.assertEqual(result["recent_launches"], 1)
        self.assertEqual(self.aws.mutations(), [])

    def test_a_decision_that_refuses_for_the_template_reports_the_recent_launches(self):
        self.seed_worker("booting", "running")
        aws = FakeAws(
            template_facts=ProviderRefusal("TEMPLATE_NOT_FOUND"),
            spot_quote=quote(clock=self.clock),
        )
        controller = self.build(observation=observation_demand(2), aws=aws, config=self.fleet())
        self.report(("booting", "running"))
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("template_unusable", result["reasons"])
        self.assertEqual(result["recent_launches"], 1)
        self.assertEqual(self.aws.mutations(), [])

    def test_the_allowance_still_bounds_the_demand_that_no_launch_covers(self):
        config = load(
            write_config(
                self.root,
                config={"budget": {"allowance": "0.50"}, "controller": {"max_instances": 4}},
            )
        )
        self.seed(state="running", operation_id="live", reservation=540_000)
        result = self.build(observation=observation_demand(2), config=config).plan()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("budget_allowance_exhausted", result["reasons"])
        self.assertEqual(result["recent_launches"], 1)
        self.assertEqual(result["launch_count"], 0)

    def test_the_slot_limit_still_bounds_the_demand_that_no_launch_covers(self):
        # The allowance affords four more workers, so only the two free slots
        # bind, and the batch is not reported as capped by the budget.
        config = load(
            write_config(
                self.root,
                config={"controller": {"max_instances": 3}, "budget": {"allowance": "3.00"}},
            )
        )
        self.seed(
            state="running", operation_id="booting", instance_id="i-booting", reservation=540_000
        )
        controller = self.build(observation=observation_demand(10), config=config)
        self.report(("booting", "running"))
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(result["recent_launches"], 1)
        self.assertEqual(result["free_instances"], 2)
        self.assertEqual(result["launch_count"], 2)
        self.assertNotIn("budget_capped_batch", result["notes"])
        self.assertEqual(len(self.operation_ids()), 3)

    # -- plan reports what apply uses -----------------------------------------
    def plan_then_apply(self, demand, *workers):
        """Plan, then apply from a fresh controller, over a ledger that matches the provider.

        Each worker is ``(name, ledger state, provider state)``.
        """
        for name, state, _ in workers:
            self.seed_worker(name, state)
        before = [operation.as_dict() for operation in self.reopened().operations()]
        planner = self.build(observation=observation_demand(demand), config=self.fleet())
        self.report(*[(name, provider) for name, _, provider in workers])
        planned = planner.plan()
        self.assertEqual(self.aws.mutations(), [])
        self.assertEqual([operation.as_dict() for operation in self.reopened().operations()], before)
        applier = self.build(observation=observation_demand(demand), aws=self.aws, config=self.config)
        return planned, applier.apply()

    def test_plan_reports_a_held_launch_as_apply_uses_it(self):
        planned, applied = self.plan_then_apply(1, ("booting", "running", "running"))
        self.assertEqual(planned["decision"], "wait")
        self.assertEqual(applied["decision"], "wait")
        for result in (planned, applied):
            self.assertIn("awaiting_claim", result["reasons"])
            self.assertEqual(result["recent_launches"], 1)
            self.assertEqual(result["launch_count"], 0)

    def test_plan_reports_the_batch_after_coverage_as_apply_uses_it(self):
        planned, applied = self.plan_then_apply(
            3, ("first", "starting", "pending"), ("second", "running", "running")
        )
        self.assertEqual(planned["decision"], "would_launch")
        self.assertEqual(applied["decision"], "launched")
        for result in (planned, applied):
            self.assertEqual(result["demand"], 3)
            self.assertEqual(result["recent_launches"], 2)
            self.assertEqual(result["launch_count"], 1)


class FutileLaunchTests(ControllerCase):
    """Repeated futile launches hold admission until their evidence ages out.

    The record that ``export`` writes sits beside the ledger. The fake clock is
    not wall time, so every record file gets an explicit modification time.
    """

    WINDOW = 3600

    def setUp(self):
        super().setUp()
        #: The operations that the fixture recorded in the ledger, in the order it did.
        self.recorded = []

    def fleet(self, max_instances=4, **sections):
        values = {"controller": {"max_instances": max_instances}}
        values.update(sections)
        return load(write_config(self.root, config=values))

    def record_path(self):
        return self.config.state.database.parent / "export" / "observed.json"

    def write_records(self, records, *, mtime=None, ledger=True):
        """Write the record file, and by default the ledger rows that go with its workers.

        A worker counts only when the ledger holds its operation. The default is
        the state of a deployment that launched those workers and has since
        reconciled their ended instances: one terminal row per operation, with no
        instance identifier and no cost. ``ledger=False`` writes the file alone.
        """
        path = write_observed(self.record_path(), records, mtime=self.clock.now if mtime is None else mtime)
        if ledger:
            self.record_in_ledger(records)
        return path

    def record_in_ledger(self, records, *, instance_ids=None):
        """Record the operation of each record as an ended one, once, whatever the file says.

        ``instance_ids`` maps an operation to the instance that the row names; a
        row that has no entry names none.
        """
        for record in records:
            operation = record["operation"]
            if operation is not None and operation not in self.recorded:
                self.seed(
                    state="terminal",
                    operation_id=operation,
                    instance_id=(instance_ids or {}).get(operation),
                    reservation=0,
                )
                self.recorded.append(operation)

    def record_under(self, deployment, records):
        """Record the operation of each record as an ended one that ``deployment`` launched.

        The frozen request carries the deployment tag, as ``apply`` writes it. The
        rows of ``record_in_ledger`` carry none.
        """
        request = {
            "TagSpecifications": [
                {"ResourceType": "instance", "Tags": [{"Key": DEPLOYMENT_TAG, "Value": deployment}]}
            ]
        }
        for record in records:
            operation = record["operation"]
            self.seed(state="terminal", operation_id=operation, instance_id=None, reservation=0, request=request)
            self.recorded.append(operation)

    def three_futile(self, newest_age=60):
        return [futile_record(self.clock.now - newest_age - 60 * index, index=index) for index in range(3)]

    def assert_no_launch_work(self):
        names = [call[0] for call in self.aws.calls]
        self.assertNotIn("template", names)
        self.assertNotIn("spot_quote", names)
        self.assertEqual(self.aws.mutations(), [])
        self.assert_no_operation_of_its_own()

    def assert_no_operation_of_its_own(self):
        """The pass recorded no operation: the ledger holds the fixture's rows and nothing else."""
        held = [operation.id for operation in self.reopened().operations()]
        self.assertEqual(sorted(held), sorted(self.recorded))

    def assert_held(self, result):
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(result["reasons"], ["recent_launches_futile"])
        self.assertEqual(result["launch_count"], 0)
        self.assertEqual(result["launch_evidence"], {"state": "fresh", "considered": 3, "futile": 3})
        for key in ("candidates", "budget", "selected", "template", "price"):
            self.assertNotIn(key, result)

    # -- the hold ------------------------------------------------------------
    def test_a_heartbeat_refreshed_while_the_gate_opens_the_record_still_holds(self):
        # ``export`` can refresh the record after the pass starts its gate check
        # and before the reader takes the file's status. The reader reads the
        # clock after that status, so the new modification time is not after it
        # and the record stays fresh.
        path = self.write_records(self.three_futile(), mtime=self.clock.now - 30)
        real_fstat = os.fstat
        refreshed = []

        def refresh_then_fstat(descriptor):
            status = real_fstat(descriptor)
            if not refreshed and status.st_ino == os.stat(path).st_ino:
                refreshed.append(status.st_ino)
                self.clock.advance(5)
                os.utime(path, (self.clock.now, self.clock.now))
                status = real_fstat(descriptor)
            return status

        controller = self.build(observation=observation_demand(1), config=self.fleet())
        with mock.patch("ci_burst.launch_evidence.os.fstat", refresh_then_fstat):
            result = controller.apply()
        self.assertEqual(len(refreshed), 1)
        self.assert_held(result)
        self.assert_no_launch_work()

    def test_three_futile_workers_hold_admission(self):
        self.write_records(self.three_futile())
        controller = self.build(observation=observation_demand(1), config=self.fleet())
        result = controller.apply()
        self.assert_held(result)
        self.assert_no_launch_work()

    def test_a_hold_reaches_the_command_as_a_refusal(self):
        from ci_burst import cli

        self.write_records(self.three_futile())
        controller = self.build(observation=observation_demand(1), config=self.fleet())
        buffer = io.StringIO()
        with mock.patch.object(cli, "Controller", lambda config: controller), redirect_stdout(buffer):
            code = cli.main(["plan", "--config", str(self.root / "deployment.toml")])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(buffer.getvalue())["reasons"], ["recent_launches_futile"])

    def test_two_futile_and_one_registered_admit(self):
        now = self.clock.now
        self.write_records(
            [
                futile_record(now - 60, index=1),
                registered_record(now - 120, index=2),
                futile_record(now - 180, index=3),
            ]
        )
        controller = self.build(observation=observation_demand(1), config=self.fleet())
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertNotIn("recent_launches_futile", result["reasons"])
        self.assertEqual(result["launch_evidence"], {"state": "fresh", "considered": 3, "futile": 2})
        self.assertEqual(len([call for call in self.aws.calls if call[0] == "run_spot"]), 1)

    def test_records_that_are_not_evidence_do_not_count(self):
        now = self.clock.now
        self.write_records(
            [
                futile_record(now - 60, index=1),
                futile_record(now - 120, index=2),
                # The console was never read to the end, the instance still
                # runs, or the record names no operation of this deployment.
                futile_record(now - 30, index=3, exit_code=None),
                futile_record(now - 30, index=4, state="running"),
                futile_record(now - 30, index=5, state="shutting-down"),
                futile_record(now - 30, index=6, operation=None),
            ]
        )
        controller = self.build(observation=observation_demand(1), config=self.fleet())
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(result["launch_evidence"], {"state": "fresh", "considered": 2, "futile": 2})

    def test_a_worker_outside_the_window_does_not_count(self):
        now = self.clock.now
        self.write_records(
            [
                futile_record(now - 60, index=1),
                futile_record(now - 120, index=2),
                futile_record(now - self.WINDOW - 1, index=3),
            ]
        )
        controller = self.build(observation=observation_demand(1), config=self.fleet())
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(result["launch_evidence"], {"state": "fresh", "considered": 2, "futile": 2})

    def test_the_newest_workers_by_end_time_decide(self):
        now = self.clock.now
        older_registered = registered_record(now - 900, index=9)
        self.write_records([older_registered] + self.three_futile())
        held = self.build(observation=observation_demand(1), config=self.fleet()).apply()
        self.assert_held(held)
        newer_registered = registered_record(now - 10, index=9)
        self.write_records(self.three_futile() + [newer_registered])
        admitted = self.build(observation=observation_demand(1), config=self.fleet()).apply()
        self.assertEqual(admitted["decision"], "launched")
        self.assertEqual(admitted["launch_evidence"], {"state": "fresh", "considered": 3, "futile": 2})

    def test_a_hold_ends_when_its_evidence_ages_out(self):
        self.write_records(self.three_futile(newest_age=60))
        held = self.build(observation=observation_demand(1), config=self.fleet()).apply()
        self.assert_held(held)
        # The oldest of the three was read 180 seconds ago. Move it past the
        # window and keep the file fresh, as a running export would.
        self.clock.advance(self.WINDOW - 180 + 1)
        os.utime(self.record_path(), (self.clock.now, self.clock.now))
        result = self.build(observation=observation_demand(1), config=self.fleet()).apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(result["launch_evidence"], {"state": "fresh", "considered": 2, "futile": 2})
        self.assertEqual(len(result["launches"]), 1)

    # -- the gate fails open ----------------------------------------------------
    def assert_admits_as_before(self, state):
        controller = self.build(observation=observation_demand(1), config=self.fleet())
        result = controller.apply()
        self.assertEqual(result["decision"], "launched", result)
        self.assertEqual(result["launch_evidence"], {"state": state, "considered": 0, "futile": 0})
        self.assertEqual(len(result["launches"]), 1)

    def test_a_missing_record_admits_and_reports_it(self):
        self.assertFalse(self.record_path().exists())
        self.assert_admits_as_before("missing")

    def test_an_unreadable_record_admits_and_reports_it(self):
        self.record_path().mkdir(parents=True)
        self.assert_admits_as_before("unreadable")

    def test_a_stale_record_admits_and_reports_it(self):
        self.write_records(self.three_futile(), mtime=self.clock.now - 601)
        self.assert_admits_as_before("stale")

    def test_a_record_dated_in_the_future_admits_and_reports_it(self):
        self.write_records(self.three_futile(), mtime=self.clock.now + 60)
        self.assert_admits_as_before("stale")

    def test_a_malformed_record_admits_and_reports_it(self):
        records = self.three_futile() + [futile_record(self.clock.now - 30, index=7, steps="register")]
        self.write_records(records)
        self.assert_admits_as_before("malformed")

    def test_evidence_returns_when_export_writes_again(self):
        self.write_records(self.three_futile(), mtime=self.clock.now - 601)
        planned = self.build(observation=observation_demand(1), config=self.fleet()).plan()
        self.assertEqual(planned["decision"], "would_launch")
        self.assertEqual(planned["launch_evidence"], {"state": "stale", "considered": 0, "futile": 0})
        os.utime(self.record_path(), (self.clock.now, self.clock.now))
        held = self.build(observation=observation_demand(1), config=self.fleet()).apply()
        self.assert_held(held)

    # -- precedence ------------------------------------------------------------
    def test_earlier_reasons_keep_precedence_and_carry_no_evidence(self):
        cases = {
            "no_runnable_demand": dict(observation=observation_empty()),
            "slot_busy": dict(observation=observation_demand(1), max_instances=1, seed="busy"),
            "awaiting_claim": dict(observation=observation_demand(1), seed="booting"),
        }
        for reason, case in cases.items():
            with self.subTest(reason):
                self.setUp()
                self.write_records(self.three_futile())
                if case.get("seed"):
                    self.seed(operation_id=case["seed"], instance_id="i-" + case["seed"])
                controller = self.build(
                    observation=case["observation"], config=self.fleet(case.get("max_instances", 4))
                )
                if case.get("seed"):
                    self.aws.instances_result = [
                        instance(instance_id="i-" + case["seed"], operation=case["seed"], state="running")
                    ]
                result = controller.apply()
                self.assertIn(reason, result["reasons"])
                self.assertNotIn("recent_launches_futile", result["reasons"])
                self.assertNotIn("launch_evidence", result)

    def test_an_owned_state_discrepancy_keeps_precedence(self):
        self.write_records(self.three_futile())
        controller = self.build(observation=observation_demand(1), config=self.fleet())
        self.aws.instances_result = [instance(instance_id="i-stray", operation="unknown-operation", state="running")]
        result = controller.apply()
        self.assertEqual(result["decision"], "refused")
        self.assertIn("owned_state_discrepancy", result["reasons"])
        self.assertNotIn("recent_launches_futile", result["reasons"])
        self.assertNotIn("launch_evidence", result)

    def test_a_hold_precedes_the_later_reasons(self):
        later = {
            "template_unusable": dict(aws=lambda: FakeAws(template_facts=ProviderRefusal("TEMPLATE_NOT_FOUND"))),
            "spot_price_unavailable": dict(aws=lambda: FakeAws(spot_quote=None)),
            "budget_allowance_exhausted": dict(budget={"allowance": "0.01"}),
        }
        for reason, case in later.items():
            with self.subTest(reason):
                self.setUp()
                self.write_records(self.three_futile())
                aws = case["aws"]() if "aws" in case else None
                config = self.fleet(**({"budget": case["budget"]} if "budget" in case else {}))
                result = self.build(observation=observation_demand(1), aws=aws, config=config).apply()
                self.assert_held(result)
                self.assert_no_launch_work()

    def test_an_open_gate_leaves_the_later_reasons_unchanged(self):
        later = {
            "template_unusable": dict(aws=lambda: FakeAws(template_facts=ProviderRefusal("TEMPLATE_NOT_FOUND"))),
            "spot_price_unavailable": dict(aws=lambda: FakeAws(spot_quote=None)),
            "budget_allowance_exhausted": dict(budget={"allowance": "0.01"}),
        }
        for reason, case in later.items():
            with self.subTest(reason):
                self.setUp()
                now = self.clock.now
                self.write_records([futile_record(now - 60, index=1), futile_record(now - 120, index=2)])
                aws = case["aws"]() if "aws" in case else None
                config = self.fleet(**({"budget": case["budget"]} if "budget" in case else {}))
                result = self.build(observation=observation_demand(1), aws=aws, config=config).apply()
                self.assertEqual(result["decision"], "refused")
                self.assertIn(reason, result["reasons"])
                self.assertNotIn("recent_launches_futile", result["reasons"])
                self.assertEqual(result["launch_evidence"], {"state": "fresh", "considered": 2, "futile": 2})

    # -- plan and the record ------------------------------------------------------
    def test_plan_and_apply_agree_on_the_same_record(self):
        self.write_records(self.three_futile())
        planned = self.build(observation=observation_demand(1), config=self.fleet()).plan()
        self.assertEqual(self.aws.mutations(), [])
        applied = self.build(observation=observation_demand(1), config=self.fleet()).apply()
        for result in (planned, applied):
            self.assertEqual(result["decision"], "refused")
            self.assertEqual(result["reasons"], ["recent_launches_futile"])
            self.assertEqual(result["launch_count"], 0)
            self.assertEqual(result["launch_evidence"], {"state": "fresh", "considered": 3, "futile": 3})
        self.assert_no_operation_of_its_own()

    def test_plan_reports_an_unreadable_record_and_plans_as_if_open(self):
        self.record_path().mkdir(parents=True)
        result = self.build(observation=observation_demand(1), config=self.fleet()).plan()
        self.assertEqual(result["decision"], "would_launch")
        self.assertEqual(result["launch_evidence"], {"state": "unreadable", "considered": 0, "futile": 0})
        self.assertEqual(self.aws.mutations(), [])

    def test_plan_and_apply_leave_the_record_alone(self):
        path = self.write_records(self.three_futile(), mtime=self.clock.now - 30)
        before = (path.read_bytes(), os.stat(path).st_mtime_ns)
        self.build(observation=observation_demand(1), config=self.fleet()).plan()
        self.build(observation=observation_demand(1), config=self.fleet()).apply()
        self.assertEqual((path.read_bytes(), os.stat(path).st_mtime_ns), before)
        self.assertEqual(sorted(os.listdir(path.parent)), ["observed.json"])

    def test_the_gate_reads_only_the_default_record_path(self):
        # A record elsewhere in the state directory is not looked for.
        write_observed(self.root / "export" / "elsewhere.json", self.three_futile(), mtime=self.clock.now)
        self.assert_admits_as_before("missing")

    # -- the ledger gates the evidence ---------------------------------------------
    def test_workers_that_no_ledger_operation_names_are_no_evidence(self):
        # ``export`` writes the operation tag of any owned instance that the
        # provider lists, and reconciliation ignores a terminated instance that
        # no operation names. The brake ignores it as well.
        self.write_records(self.three_futile(), ledger=False)
        result = self.build(observation=observation_demand(1), config=self.fleet()).apply()
        self.assertEqual(result["decision"], "launched")
        self.assertNotIn("recent_launches_futile", result["reasons"])
        self.assertEqual(result["launch_evidence"], {"state": "fresh", "considered": 0, "futile": 0})

    def test_the_same_workers_hold_once_the_ledger_names_their_operations(self):
        records = self.three_futile()
        self.write_records(records, ledger=False)
        before = self.build(observation=observation_demand(1), config=self.fleet()).plan()
        self.assertEqual(before["decision"], "would_launch")
        self.assertEqual(before["launch_evidence"], {"state": "fresh", "considered": 0, "futile": 0})
        self.record_in_ledger(records)
        after = self.build(observation=observation_demand(1), config=self.fleet()).plan()
        self.assertEqual(after["decision"], "refused")
        self.assertEqual(after["reasons"], ["recent_launches_futile"])
        self.assertEqual(after["launch_evidence"], {"state": "fresh", "considered": 3, "futile": 3})
        self.assertEqual(self.aws.mutations(), [])

    def test_plan_and_apply_agree_when_the_ledger_names_none_of_the_workers(self):
        self.write_records(self.three_futile(), ledger=False)
        planned = self.build(observation=observation_demand(1), config=self.fleet()).plan()
        applied = self.build(observation=observation_demand(1), config=self.fleet()).apply()
        for result, decision in ((planned, "would_launch"), (applied, "launched")):
            with self.subTest(command=result["command"]):
                self.assertEqual(result["decision"], decision)
                self.assertEqual(result["launch_evidence"], {"state": "fresh", "considered": 0, "futile": 0})

    def test_a_worker_counts_only_under_the_instance_that_the_ledger_names(self):
        # ``write_observed`` files the three records under ``WORKERS``.
        first, second, _ = self.WORKERS
        elsewhere = "i-0123456789abcdf99"
        cases = (
            ("the ledger names the instance of every worker", list(self.WORKERS), 3),
            ("the ledger names no instance", [None, None, None], 3),
            ("the ledger names another instance for one worker", [first, second, elsewhere], 2),
        )
        for name, named, considered in cases:
            with self.subTest(name):
                self.setUp()
                records = self.three_futile()
                self.write_records(records, ledger=False)
                self.record_in_ledger(
                    records,
                    instance_ids={r["operation"]: n for r, n in zip(records, named) if n is not None},
                )
                result = self.build(observation=observation_demand(1), config=self.fleet()).plan()
                self.assertEqual(
                    result["launch_evidence"], {"state": "fresh", "considered": considered, "futile": considered}
                )
                self.assertEqual(result["decision"], "refused" if considered == 3 else "would_launch")

    # -- the deployment that a ledger row belongs to ---------------------------------------
    def test_a_renamed_deployment_does_not_inherit_the_hold_of_its_predecessor(self):
        # docs/deployment.md, "Change the deployment name": the rows of the old name
        # stay in the ledger as history, and ``export`` keeps the records of their
        # workers until retention drops them. Those workers are no evidence for the
        # deployment that replaced the old one.
        records = self.three_futile()
        self.write_records(records, ledger=False)
        self.record_under("test-deployment", records)
        control = self.build(observation=observation_demand(1), config=self.fleet()).plan()
        self.assertEqual(control["decision"], "refused")
        self.assertEqual(control["launch_evidence"], {"state": "fresh", "considered": 3, "futile": 3})
        renamed = self.fleet(deployment="different-deployment")

        planned = self.build(observation=observation_demand(1), config=renamed).plan()
        applied = self.build(observation=observation_demand(1), config=renamed).apply()

        for result, decision in ((planned, "would_launch"), (applied, "launched")):
            with self.subTest(command=result["command"]):
                self.assertEqual(result["decision"], decision)
                self.assertNotIn("recent_launches_futile", result["reasons"])
                self.assertEqual(result["launch_evidence"], {"state": "fresh", "considered": 0, "futile": 0})
        # The old rows stay as history, and the pass added its own row.
        self.assertEqual(len(self.reopened().operations()), len(records) + 1)

    def test_only_a_row_that_names_another_deployment_is_left_out(self):
        # Each row is judged by the deployment in its frozen request, as the scope
        # check judges it. A row that names none is not evidence of another
        # deployment, so its worker still counts after a rename.
        current, other = "test-deployment", "old-deployment"
        cases = (
            ("every row names the deployment", current, [current] * 3, 3),
            ("one row names another deployment", current, [current, current, other], 2),
            ("every row names another deployment", "different-deployment", [current] * 3, 0),
            ("no row names a deployment and the name changed", "different-deployment", [None] * 3, 3),
        )
        for name, deployment, rows, considered in cases:
            with self.subTest(name):
                self.setUp()
                records = self.three_futile()
                self.write_records(records, ledger=False)
                for record, row in zip(records, rows):
                    if row is None:
                        self.record_in_ledger([record])
                    else:
                        self.record_under(row, [record])
                config = self.fleet(deployment=deployment)

                result = self.build(observation=observation_demand(1), config=config).plan()

                self.assertEqual(
                    result["launch_evidence"], {"state": "fresh", "considered": considered, "futile": considered}
                )
                self.assertEqual(result["decision"], "refused" if considered == 3 else "would_launch")

    # -- the Region and the account that a ledger row belongs to ---------------------------
    def test_a_move_to_another_region_does_not_carry_the_hold_over(self):
        for command, decision in (("plan", "would_launch"), ("apply", "launched")):
            with self.subTest(command):
                self.setUp()
                self.write_records(self.three_futile())
                control = self.build(observation=observation_demand(1), config=self.fleet())
                self.assert_held(getattr(control, command)())
                moved = self.fleet(aws={"region": "us-east-1", "availability_zone": "us-east-1a"})

                aws = FakeAws(spot_quote=quote(clock=self.clock, availability_zone="us-east-1a"))
                result = getattr(self.build(observation=observation_demand(1), aws=aws, config=moved), command)()

                self.assertEqual(result["launch_evidence"], {"state": "fresh", "considered": 0, "futile": 0})
                self.assertEqual(result["decision"], decision)

    def test_a_move_to_another_account_does_not_carry_the_hold_over(self):
        # ``plan`` resolves no account, so it compares the Region only.
        self.write_records(self.three_futile())
        self.assert_held(self.build(observation=observation_demand(1), config=self.fleet()).apply())
        moved = self.build(observation=observation_demand(1))
        self.aws.account = "999988887777"

        planned = moved.plan()
        self.assert_held(planned)
        self.assertEqual(self.aws.calls, [])
        applied = self.build(observation=observation_demand(1), aws=self.aws).apply()

        self.assertEqual(applied["launch_evidence"], {"state": "fresh", "considered": 0, "futile": 0})
        self.assertEqual(applied["decision"], "launched")

    def test_a_row_whose_request_the_decoder_cannot_take_still_counts(self):
        # The request is nested past the decoder's limit, so it names no deployment
        # and its worker counts, as that of any row with no readable tag does.
        self.write_records(self.three_futile())
        connection = sqlite3.connect(self.config.state.database)
        self.addCleanup(connection.close)
        connection.execute("UPDATE operations SET request_json = ?", ("[" * 100_000 + "]" * 100_000,))
        connection.commit()
        for command in ("plan", "apply"):
            with self.subTest(command):
                controller = self.build(observation=observation_demand(1), config=self.fleet())
                self.assert_held(getattr(controller, command)())

    # -- the record that export writes, read by the next pass ------------------------------
    WORKERS = tuple(f"i-0123456789abcde{index:02x}" for index in range(3))

    #: The console of a worker that registered and ran one job, and of one that
    #: never registered, as the shipped first-boot script prints them.
    REGISTERED_CONSOLE = (
        "cloud-init: STEP mount-options\n"
        "cloud-init: STEP register\n"
        "cloud-init: bootstrap one-job completed rc=0\n"
        "cloud-init: bootstrap exiting rc=0\n"
    )
    FAILED_CONSOLE = "cloud-init: STEP mount-options\ncloud-init: bootstrap exiting rc=1\n"

    #: A one-job outcome that the exporter cannot have written.
    DAMAGED_MARKERS = (["completed", 1], ["completed", "0"], ["unknown", 0], [], "completed")

    #: The fields that show whether a worker registered, and that the reader requires.
    REGISTRATION_FIELDS = ("registered", "steps", "job_process", "spot_interruption")

    #: The two ways in which the first worker's record loses what shows its
    #: registration, as the arguments of ``finished_workers``.
    DAMAGES = (
        *({"damaged": marker} for marker in DAMAGED_MARKERS),
        *({"absent": field} for field in REGISTRATION_FIELDS),
    )

    def export_run(self, listed, consoles):
        """Run the real exporter over the state directory that this controller reads.

        The fake clock is not wall time, so the modification time that the run's own
        write would carry is stated.
        """
        aws = FakeAws(instances=listed)
        aws.consoles = consoles
        result = Exporter(self.config, aws=aws, clock=self.clock).run(
            events_file=self.root / "export" / "worker-events.ndjson",
            metrics_file=self.root / "textfile" / "ci-burst.prom",
            state_file=self.record_path(),
        )
        os.utime(self.record_path(), (self.clock.now, self.clock.now))
        return result, aws

    def exported_records(self):
        return json.loads(self.record_path().read_text())["instances"]

    def finished_workers(self, *, damaged=None, absent=None, state="terminated"):
        """Write the record of three workers, the first one damaged and in ``state``, and list them.

        The first worker registered and ran one job, but its marker is damaged
        (``damaged``) or its record lacks a field (``absent``), and no other field
        of its record shows registration, so the record reads as one that never
        registered once the loader has given a default to the marker or the field.
        The other two ended and never registered. The provider lists all three as
        terminated.
        """
        now = self.clock.now
        self.config = self.fleet()
        first = futile_record(now - 300, index=1, state=state, exit_code=0, errors=[], job_process=damaged)
        if absent is not None:
            del first[absent]
        records = [
            first,
            futile_record(now - 240, index=2),
            futile_record(now - 180, index=3),
        ]
        self.write_records(records, mtime=now - 30, ledger=False)
        self.record_in_ledger(
            records, instance_ids={record["operation"]: worker for worker, record in zip(self.WORKERS, records)}
        )
        listed = [
            instance(worker, state="terminated", operation=record["operation"], zone="eu-central-1a")
            for worker, record in zip(self.WORKERS, records)
        ]
        return records, listed

    def test_a_damaged_record_of_an_ended_worker_cannot_turn_into_a_hold(self):
        # The reader refuses a file with a marker that ``export`` cannot write, or
        # with a record that lacks a field, so the gate is open. ``export`` then loads
        # the record and never reads an ended worker again. A loader that kept the exit
        # marker would rewrite the file with a fresh heartbeat, so the next pass would
        # hold on two real failures and one worker that registered.
        for damage in self.DAMAGES:
            for is_listed in (True, False):
                with self.subTest(listed=is_listed, **damage):
                    self.setUp()
                    _, listed = self.finished_workers(**damage)
                    consoles = {worker: self.FAILED_CONSOLE for worker in self.WORKERS}
                    before = read_launch_evidence(
                        self.record_path(), self.clock.now, ledger_holding(self.record_path())
                    )
                    self.assertEqual(before.state, "malformed")

                    run, aws = self.export_run(listed if is_listed else listed[1:], consoles)

                    self.assertIn("state_rebuilt", run["notes"])
                    self.assertEqual(aws.calls, [("owned_instances", "test-deployment")])
                    self.assertEqual(sorted(self.exported_records()), sorted(self.WORKERS))
                    result = self.build(observation=observation_demand(1), config=self.config).apply()
                    self.assertEqual(result["decision"], "launched")
                    self.assertNotIn("recent_launches_futile", result["reasons"])
                    self.assertEqual(result["launch_evidence"], {"state": "fresh", "considered": 2, "futile": 2})

    def test_a_damaged_record_of_a_worker_that_had_not_ended_takes_what_its_console_shows(self):
        # The run reads that console, and the read is a new observation: a worker that
        # registered clears the hold, and one that never registered is counted.
        for damage in self.DAMAGES:
            for console, futile in ((self.REGISTERED_CONSOLE, 2), (self.FAILED_CONSOLE, 3)):
                with self.subTest(futile=futile, **damage):
                    self.setUp()
                    _, listed = self.finished_workers(state="shutting-down", **damage)

                    run, aws = self.export_run(listed, {self.WORKERS[0]: console})

                    self.assertIn("state_rebuilt", run["notes"])
                    reads = [call[1] for call in aws.calls if call[0] == "console_output"]
                    self.assertEqual(reads, [[self.WORKERS[0]]])
                    result = self.build(observation=observation_demand(1), config=self.config).apply()
                    self.assertEqual(
                        result["launch_evidence"], {"state": "fresh", "considered": 3, "futile": futile}
                    )
                    if futile == 3:
                        self.assert_held(result)
                    else:
                        self.assertEqual(result["decision"], "launched")

    def test_three_workers_that_never_registered_still_hold_after_an_export_run(self):
        # The control of the tests above: nothing is damaged, so the run keeps the
        # three ended records without reading them again, and the pass holds.
        now = self.clock.now
        self.config = self.fleet()
        records = [futile_record(now - 60 - 60 * index, index=index + 1) for index in range(3)]
        self.write_records(records, mtime=now - 30, ledger=False)
        self.record_in_ledger(
            records, instance_ids={record["operation"]: worker for worker, record in zip(self.WORKERS, records)}
        )
        listed = [
            instance(worker, state="terminated", operation=record["operation"], zone="eu-central-1a")
            for worker, record in zip(self.WORKERS, records)
        ]

        run, aws = self.export_run(listed, {worker: self.FAILED_CONSOLE for worker in self.WORKERS})

        self.assertNotIn("state_rebuilt", run["notes"])
        self.assertEqual(run["console_reads"], 0)
        self.assertEqual(sorted(self.exported_records()), sorted(self.WORKERS))
        result = self.build(observation=observation_demand(1), config=self.config).apply()
        self.assert_held(result)
        self.assert_no_launch_work()

    def test_a_registered_worker_whose_record_is_dated_after_the_clock_cannot_turn_into_a_hold(self):
        # A backward clock step left the record of a live worker dated after the
        # clock. The worker then ended, and its console holds only the exit marker.
        now = self.clock.now
        self.config = self.fleet()
        stored = registered_record(now + 3600, index=3, state="running", exit_code=None, job_process=None)
        records = [futile_record(now - 60 - 60 * index, index=index + 1) for index in range(2)]
        records.append(stored)
        self.write_records(records, mtime=now - 30)
        listed = [
            instance(worker, state="terminated", operation=record["operation"], zone="eu-central-1a")
            for worker, record in zip(self.WORKERS, records)
        ]

        run, aws = self.export_run(listed, {self.WORKERS[2]: "cloud-init: bootstrap exiting rc=0\n"})

        self.assertEqual([call[1] for call in aws.calls if call[0] == "console_output"], [[self.WORKERS[2]]])
        result = self.build(observation=observation_demand(1), config=self.config).apply()
        self.assertEqual(result["decision"], "launched")
        self.assertNotIn("recent_launches_futile", result["reasons"])
        self.assertEqual(result["launch_evidence"], {"state": "fresh", "considered": 3, "futile": 2})


class BudgetHeadroomTests(ControllerCase):
    def headroom_config(self, *, max_instances, allowance):
        return load(
            write_config(
                self.root,
                config={
                    "controller": {"max_instances": max_instances},
                    "budget": {"allowance": allowance},
                },
            )
        )

    def test_a_zero_worker_plan_reports_the_unspent_allowance(self):
        controller = self.build(
            observation=observation_demand(3),
            config=self.headroom_config(max_instances=3, allowance="0.1000"),
        )
        result = controller.plan()
        self.assertEqual(result["launch_count"], 0)
        self.assertEqual(result["budget"]["remaining_after"], "0.100000")
        self.assertEqual(
            result["budget"]["remaining_after"], result["budget"]["remaining"]
        )

    def test_a_one_worker_plan_subtracts_one_reservation(self):
        controller = self.build(
            observation=observation_demand(1),
            config=self.headroom_config(max_instances=3, allowance="10.00"),
        )
        result = controller.plan()
        self.assertEqual(result["launch_count"], 1)
        expected = format_money(
            controller.config.budget.allowance - controller.cost.per_launch_micros()
        )
        self.assertEqual(result["budget"]["remaining_after"], expected)
        self.assertEqual(result["budget"]["remaining_after"], "9.460000")

    def test_a_multi_worker_plan_subtracts_the_whole_batch(self):
        controller = self.build(
            observation=observation_demand(3),
            config=self.headroom_config(max_instances=3, allowance="10.00"),
        )
        result = controller.plan()
        self.assertEqual(result["launch_count"], 3)
        expected = format_money(
            controller.config.budget.allowance - 3 * controller.cost.per_launch_micros()
        )
        self.assertEqual(result["budget"]["remaining_after"], expected)
        self.assertEqual(result["budget"]["remaining_after"], "8.380000")

    def test_a_budget_capped_plan_subtracts_only_the_admitted_batch(self):
        controller = self.build(
            observation=observation_demand(3),
            config=self.headroom_config(max_instances=3, allowance="1.30"),
        )
        result = controller.plan()
        self.assertEqual(result["launch_count"], 2)
        self.assertIn("budget_capped_batch", result["notes"])
        expected = format_money(
            controller.config.budget.allowance - 2 * controller.cost.per_launch_micros()
        )
        self.assertEqual(result["budget"]["remaining_after"], expected)
        self.assertEqual(result["budget"]["remaining_after"], "0.220000")

    def test_admission_still_launches_only_the_planned_batch(self):
        config = self.headroom_config(max_instances=4, allowance="1.30")
        controller = self.build(observation=observation_demand(6), config=config)
        planned = controller.plan()
        self.assertEqual(planned["launch_count"], 2)
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(result["launch_count"], planned["launch_count"])
        self.assertEqual(len(result["launches"]), planned["launch_count"])
        self.assertLessEqual(self.totals(controller)["committed"], config.budget.allowance)


class CostTrackingTests(ControllerCase):
    def test_launch_records_the_quoted_price(self):
        controller = self.build(observation=observation_demand())
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        operation = self.reopened().operation(result["operation"])
        self.assertEqual(operation.price_micros, 20_000)

    def test_termination_records_the_launch_time_and_settles_the_cost(self):
        operation_id = self.seed(state="running", operation_id="live", reservation=540_000)
        launched_at = self.clock.now - 600
        controller = self.build(observation=observation_empty())
        self.aws.instances_result = [
            replace(
                instance(instance_id="i-seed", operation=operation_id, state="terminated"),
                launch_time=launched_at,
            )
        ]
        controller.apply()
        operation = self.reopened().operation(operation_id)
        self.assertEqual(operation.state, "terminal")
        self.assertEqual(operation.launch_time, launched_at)
        # 600 seconds at the configured cap; the seed row carries no accepted price.
        self.assertEqual(operation.settled_micros, 6_667)

    def test_an_unobserved_instance_settles_a_full_lifetime(self):
        operation_id = self.seed(state="running", operation_id="live", reservation=540_000)
        self.clock.advance(INSTANCE_RETENTION_SECONDS + 1)
        controller = self.build(observation=observation_empty())
        self.aws.instances_result = []
        controller.apply()
        operation = self.reopened().operation(operation_id)
        self.assertEqual(operation.state, "terminal")
        self.assertEqual(operation.settled_micros, 40_000)

    def test_an_uncertain_launch_observed_terminated_settles_its_cost(self):
        controller = self.build(observation=observation_demand())
        self.aws.run_error = ProviderRefusal("AWS_UNCERTAIN", "ReadTimeout", uncertain=True)
        first = controller.apply()
        self.assertEqual(first["decision"], "uncertain")
        operation_id = first["operation"]
        launched_at = self.clock.now - 600
        self.aws.run_error = None
        self.aws.instances_result = [
            replace(
                instance(instance_id="i-adopted", operation=operation_id, state="terminated"),
                launch_time=launched_at,
            )
        ]
        controller.apply()
        operation = self.reopened().operation(operation_id)
        self.assertEqual(operation.state, "terminal")
        # The identity learned at termination is part of the settled operation,
        # so the accepted launch is not recorded as a free one.
        self.assertEqual(operation.instance_id, "i-adopted")
        self.assertEqual(operation.launch_time, launched_at)
        # 600 seconds at the accepted 0.02 price; the reservation recorded the
        # price with the intent, so the settlement uses it.
        self.assertEqual(operation.settled_micros, 3_334)
        controller.apply()
        self.assertEqual(self.reopened().operation(operation_id).settled_micros, 3_334)

    def test_age_out_settlement_stays_inside_the_commitment(self):
        path = write_config(
            self.root,
            config={
                "budget": {"allowance": "0.3003"},
                "aws": {"max_spot_price": "0.2000"},
                "controller": {"max_instances": 2},
            },
        )
        path.write_text(
            path.read_text().replace(
                'non_compute_allowance = "0.50"', 'non_compute_allowance = "0.000001"'
            )
        )
        config = load(path)
        ledger = Ledger(config.state.database, clock=self.clock).connect()
        with ledger.transaction():
            ledger.new_operation(
                operation_id="a",
                client_token="ci-burst-a",
                request={"seed": True},
                request_sha256="0" * 64,
                expires_at=self.clock.now + 3600,
                reservation_micros=200_001,
                window_start=current_window(self.clock.now, config.budget.window_seconds),
                region=config.aws.region,
                account="111122223333",
                price_micros=100_000,
                admitted_lifetime_seconds=3600,
            )
        ledger.set_instance("a", "i-a")
        ledger.set_launch_time("a", self.clock.now)
        ledger.set_state("a", "running", instance_id="i-a")
        ledger.close()
        self.clock.advance(3600)
        controller = self.build(
            observation=observation_demand(2),
            aws=FakeAws(spot_quote=quote(price_micros=200_000, clock=self.clock)),
            config=config,
        )
        self.aws.instances_result = []
        first = controller.apply()
        self.assertEqual(first["decision"], "launched")
        # A's expired lifetime has not been reconciled, so its commitment is its
        # accrued cost and one full-lifetime worker is affordable.
        self.assertEqual(first["launch_count"], 1)
        second = first["launches"][0]["operation"]
        self.clock.advance(INSTANCE_RETENTION_SECONDS + 1)
        controller.apply()
        ledger = self.reopened()
        self.assertEqual(ledger.operation("a").settled_micros, 100_000)
        self.assertEqual(ledger.operation(second).settled_micros, 200_000)
        window = current_window(self.clock.now, config.budget.window_seconds)
        totals = ledger.window_totals(window, controller.cost, self.clock.now)
        self.assertEqual(totals["spend"], 300_000)
        self.assertLessEqual(totals["spend"], config.budget.allowance)

    def test_a_lowered_ceiling_keeps_the_commitment_above_settlement(self):
        path = write_config(
            self.root,
            config={
                "budget": {"allowance": "0.2500"},
                "aws": {"max_spot_price": "0.2000"},
                "controller": {"max_instances": 2},
            },
        )
        path.write_text(
            path.read_text().replace(
                'non_compute_allowance = "0.50"', 'non_compute_allowance = "0.000001"'
            )
        )
        config = load(path)
        # The worker was created and launched ten minutes ago with its full
        # lifetime, which is past the claim grace: it covers no waiting job, so
        # this test stays about the commitment, not about coverage.
        launched = self.clock.now - self.PAST_THE_GRACE
        ledger = Ledger(config.state.database, clock=lambda: launched).connect()
        with ledger.transaction():
            ledger.new_operation(
                operation_id="a",
                client_token="ci-burst-a",
                request={"seed": True},
                request_sha256="0" * 64,
                expires_at=launched + 3600,
                reservation_micros=200_001,
                window_start=current_window(self.clock.now, config.budget.window_seconds),
                region=config.aws.region,
                account="111122223333",
                price_micros=200_000,
                admitted_lifetime_seconds=3600,
            )
        ledger.set_instance("a", "i-a")
        ledger.set_launch_time("a", launched)
        ledger.set_state("a", "running", instance_id="i-a")
        ledger.close()
        controller = self.build(observation=observation_demand(2), config=config)
        self.aws.instances_result = []
        self.assertEqual(controller.apply()["launch_count"], 0)
        lowered_path = write_config(
            self.root,
            config={
                "budget": {"allowance": "0.2500"},
                "aws": {"max_spot_price": "0.1000"},
                "controller": {"max_instances": 2},
            },
        )
        lowered_path.write_text(
            lowered_path.read_text().replace(
                'non_compute_allowance = "0.50"', 'non_compute_allowance = "0.000001"'
            )
        )
        controller = self.build(observation=observation_demand(2), config=load(lowered_path))
        self.aws.instances_result = []
        # The accepted price floors the remaining commitment, so lowering the
        # ceiling cannot make a second worker look affordable.
        lowered = controller.apply()
        self.assertEqual(lowered["launch_count"], 0)
        self.clock.advance(INSTANCE_RETENTION_SECONDS + 1)
        controller.apply()
        ledger = self.reopened()
        self.assertEqual(ledger.operation("a").settled_micros, 200_000)
        window = current_window(self.clock.now, controller.config.budget.window_seconds)
        totals = ledger.window_totals(window, controller.cost, self.clock.now)
        self.assertEqual(totals["spend"], 200_000)
        self.assertLessEqual(totals["spend"], controller.config.budget.allowance)

    def test_a_lowered_lifetime_does_not_shrink_a_live_worker(self):
        path = write_config(
            self.root,
            config={
                "budget": {"allowance": "0.2030"},
                "aws": {"max_spot_price": "0.2000"},
                "controller": {"max_instances": 2},
            },
        )
        path.write_text(
            path.read_text().replace(
                'non_compute_allowance = "0.50"', 'non_compute_allowance = "0.000001"'
            )
        )
        config = load(path)
        controller = self.build(
            observation=observation_demand(1),
            aws=FakeAws(spot_quote=quote(price_micros=200_000, clock=self.clock)),
            config=config,
        )
        self.aws.instances_result = []
        first = controller.apply()
        self.assertEqual(first["decision"], "launched")
        worker = first["launches"][0]
        self.clock.advance(600)
        lowered_path = write_config(
            self.root,
            config={
                "budget": {"allowance": "0.2030"},
                "aws": {"max_spot_price": "0.2000", "max_lifetime_seconds": 60},
                "controller": {"max_instances": 2},
            },
        )
        lowered_path.write_text(
            lowered_path.read_text().replace(
                'non_compute_allowance = "0.50"', 'non_compute_allowance = "0.000001"'
            )
        )
        lowered = self.build(
            observation=observation_demand(2),
            aws=FakeAws(spot_quote=quote(price_micros=200_000, clock=self.clock)),
            config=load(lowered_path),
        )
        self.aws.instances_result = []
        # The admitted worker keeps its own 3_600-second expiry window, so the
        # lowered configuration cannot release its remaining commitment. Apply
        # refuses a lifetime other than 3600, so the lowered file is read by
        # plan, which prices the same ledger.
        planned = lowered.plan()
        self.assertEqual(planned["launch_count"], 0)
        self.assertEqual(planned["budget"]["committed"], "0.200002")
        # The worker's cost is its own elapsed 600 seconds, settled by the
        # configuration that admitted it.
        controller = self.build(
            observation=observation_demand(2),
            aws=FakeAws(spot_quote=quote(price_micros=200_000, clock=self.clock)),
            config=config,
        )
        self.aws.instances_result = [
            replace(
                instance(instance_id=worker["instance_id"], operation=worker["operation"], state="terminated"),
                launch_time=self.clock.now - 600,
            )
        ]
        controller.apply()
        self.assertEqual(self.reopened().operation(worker["operation"]).settled_micros, 33_334)

    def test_a_failed_migration_releases_the_writer_lock(self):
        schema = """
            CREATE TABLE operations (
                id TEXT PRIMARY KEY,
                client_token TEXT NOT NULL UNIQUE,
                state TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                reservation_micros INTEGER NOT NULL,
                reservation_window REAL NOT NULL,
                region TEXT NOT NULL,
                account TEXT NOT NULL,
                request_json TEXT NOT NULL,
                request_sha256 TEXT NOT NULL,
                instance_id TEXT,
                detail TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX operations_state ON operations (state);
            PRAGMA user_version = 1;
        """
        for name, effect in (
            ("copy", OSError("denied")),
            ("size", lambda source, target: Path(target).write_bytes(b"")),
        ):
            with self.subTest(name):
                path = self.config.state.database
                path.parent.mkdir(parents=True, exist_ok=True)
                for suffix in ("", ".lock"):
                    try:
                        Path(str(path) + suffix).unlink()
                    except FileNotFoundError:
                        pass
                connection = sqlite3.connect(path)
                connection.executescript(schema)
                connection.close()
                controller = self.build(observation=observation_demand())
                with mock.patch("ci_burst.ledger.shutil.copy2", side_effect=effect):
                    with self.assertRaises(StateRefusal):
                        controller.apply()
                # The failed writable connect must release the writer lock that
                # the controller took before it, or a retry cannot start.
                fresh = Ledger(path, clock=self.clock)
                fresh.acquire_writer()
                fresh.release_writer()
                fresh.close()
                connection = sqlite3.connect(path)
                self.addCleanup(connection.close)
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)

    def test_settlement_is_written_once(self):
        operation_id = self.seed(state="running", operation_id="live", reservation=540_000)
        launched_at = self.clock.now - 600
        controller = self.build(observation=observation_empty())
        self.aws.instances_result = [
            replace(
                instance(instance_id="i-seed", operation=operation_id, state="terminated"),
                launch_time=launched_at,
            )
        ]
        controller.apply()
        first = self.reopened().operation(operation_id).settled_micros
        controller.apply()
        self.assertEqual(self.reopened().operation(operation_id).settled_micros, first)

    def test_the_billing_minimum_is_committed_once_for_a_two_worker_batch(self):
        config = load(
            write_config(
                self.root,
                config={
                    "controller": {"max_instances": 2},
                    "aws": {"max_spot_price": "0.060000"},
                    "budget": {"allowance": "0.120002", "non_compute_allowance": "0.000001"},
                },
            )
        )
        controller = self.build(
            observation=observation_demand(2),
            aws=FakeAws(spot_quote=quote(price_micros=60_000, clock=self.clock)),
            config=config,
        )
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(result["launch_count"], 2)
        self.assertEqual(controller.cost.per_launch_micros(), 60_001)
        totals = self.totals(controller)
        # Each worker's one billed minute is part of its 3600 seconds, not added
        # to them: it commits its full lifetime plus its buffer, once.
        self.assertEqual(totals["spend"], 2_000)
        self.assertEqual(totals["committed"], 120_002)

    def test_a_later_worker_in_a_batch_gets_no_inferred_floor(self):
        # One admission gives the batch a shared expiry, but each operation is
        # timestamped when it is created, so the second worker's recorded
        # lifetime is two seconds shorter. Treating that ordinary latency as a
        # backfilled basis pinned its commitment at the reservation until
        # settlement, above accrued + remaining + buffer.
        controller = self.build(
            observation=observation_demand(2),
            aws=FakeAws(spot_quote=quote(price_micros=20_000, clock=self.clock)),
            config=load(write_config(self.root, config={"controller": {"max_instances": 2}})),
        )
        controller.aws.on_run = lambda request: self.clock.advance(2)
        result = controller.apply()
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(result["launch_count"], 2)
        ledger = self.reopened()
        first, later = (ledger.operation(item["operation"]) for item in result["launches"])
        self.assertEqual(later.created_at - first.created_at, 2)
        self.assertEqual(later.expires_at, first.expires_at)
        model = controller.cost
        accrued = model.accrued_micros(later, self.clock.now)
        remaining = model.remaining_micros(later, self.clock.now)
        self.assertEqual(accrued, 334)
        self.assertEqual(remaining, 39_312)
        self.assertEqual(model.reservation_floor_micros(later), 0)
        # Exactly accrued + remaining + buffer, below the 0.540000 reservation.
        self.assertEqual(model.committed_micros(later, self.clock.now), 539_646)
        self.assertEqual(model.committed_micros(later, self.clock.now), accrued + remaining + 500_000)
        self.assertLess(model.committed_micros(later, self.clock.now), later.reservation_micros)
        # It settles at its accepted price, below the reservation, with no floor.
        self.clock.advance(600)
        controller.aws.on_run = None
        controller.aws.instances_result = [
            replace(
                instance(instance_id=later.instance_id, operation=later.id, state="terminated"),
                launch_time=later.created_at,
            )
        ]
        controller.apply()
        settled = self.reopened().operation(later.id).settled_micros
        # 602 seconds at the accepted 0.020000, below the 0.040000 ceiling.
        self.assertEqual(settled, 3_345)
        self.assertLess(settled, later.reservation_micros)

    def test_a_raised_ceiling_does_not_release_a_backfilled_commitment(self):
        # A version-2 file is upgraded by the first writable run, which marks the
        # non-terminal row as backfilled. Raising max_spot_price afterwards must
        # not switch that row's reservation floor off and release allowance.
        now = self.clock.now
        path = self.config.state.database
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path)
        connection.executescript(_V2_SCHEMA)
        connection.execute(
            "INSERT INTO operations (id, client_token, state, created_at, updated_at, expires_at,"
            " reservation_micros, reservation_window, region, account, request_json, request_sha256,"
            " instance_id, detail, price_micros, launch_time)"
            " VALUES (?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)",
            (
                "live",
                "ci-burst-live",
                now - 600,
                now - 600,
                now + 3000,
                590_000,
                current_window(now, 86_400),
                "eu-central-1",
                "111122223333",
                json.dumps(
                    {"InstanceMarketOptions": {"SpotOptions": {"MaxPrice": "0.040000"}}}
                ),
                "0" * 64,
                "i-live",
                20_000,
                now - 600,
            ),
        )
        connection.commit()
        connection.close()
        live = instance(instance_id="i-live", operation="live", expires_at=now + 3000)

        def config_with(*, max_spot_price):
            # Drop the optional buffer row: the backfill then records zero, which
            # keeps the reproducer's arithmetic exact.
            rendered = write_config(
                self.root,
                config={
                    "controller": {"max_instances": 2},
                    "aws": {"max_spot_price": max_spot_price},
                    "budget": {"allowance": "1.10"},
                },
            )
            rendered.write_text(
                "\n".join(
                    line
                    for line in rendered.read_text().splitlines()
                    if "non_compute_allowance" not in line
                )
            )
            return load(rendered)

        migrating = self.build(
            observation=observation_empty(),
            config=config_with(max_spot_price="0.0400"),
        )
        migrating.aws.instances_result = [live]
        self.assertEqual(migrating.apply()["decision"], "wait")
        # 0.011668 accrued plus the 0.578332 unaccrued part of the reservation.
        self.assertEqual(
            self.reopened().window_totals(current_window(now, 86_400), migrating.cost, now)["committed"],
            590_000,
        )
        raised = self.build(
            observation=observation_demand(1),
            config=config_with(max_spot_price="0.5900"),
            aws=FakeAws(spot_quote=quote(price_micros=20_000, clock=self.clock)),
        )
        raised.aws.instances_result = [live]
        result = raised.apply()
        # 0.590000 stays committed; the released 0.495001 would have afforded a
        # 0.590000 launch out of the 1.100000 allowance, which 0.510000 cannot.
        self.assertEqual(result["budget"]["committed"], "0.590000")
        self.assertEqual(result["decision"], "refused")
        self.assertIn("budget_allowance_exhausted", result["reasons"])

    def test_a_row_without_an_accepted_price_settles_at_its_frozen_max_price(self):
        # A row from before the accepted price was recorded has only the price frozen
        # in its request, whatever number of digits spells it. A lowered configured
        # maximum must not settle the row lower and free allowance for a launch.
        for name, seen in (("observed terminated", True), ("aged out unobserved", False)):
            with self.subTest(name):
                self.config = load(
                    write_config(
                        self.root,
                        config={
                            "aws": {"max_spot_price": "0.010000"},
                            "budget": {"allowance": "0.040000", "non_compute_allowance": "0.000001"},
                            "state": {"database": "seen.sqlite3" if seen else "unseen.sqlite3"},
                        },
                    )
                )
                operation_id = self.seed(
                    request={"InstanceMarketOptions": {"SpotOptions": {"MaxPrice": "0.04"}}},
                    reservation=40_001,
                    age=3600,
                )
                self.assertFalse(self.reopened().operation(operation_id).price_micros)
                controller = self.build(
                    observation=observation_demand(1),
                    aws=FakeAws(spot_quote=quote(price_micros=10_000, clock=self.clock)),
                )
                if seen:
                    self.aws.instances_result = [
                        replace(
                            instance(instance_id="i-seed", operation=operation_id, state="terminated"),
                            launch_time=self.clock.now - 3600,
                        )
                    ]
                result = controller.apply()
                settled = self.reopened().operation(operation_id)
                self.assertEqual(settled.state, "terminal")
                # One hour at 0.040000, with no incidental rate.
                self.assertEqual(settled.settled_micros, 40_000)
                self.assertEqual(result["decision"], "refused")
                self.assertEqual(result["reasons"], ["budget_allowance_exhausted"])
                self.assertEqual([call for call in self.aws.calls if call[0] == "run_spot"], [])

    def test_a_live_row_nested_past_the_json_limit_stops_the_apply(self):
        # The row has no accepted price, so only its request could price it.
        operation_id = self.seed(age=600)
        nested = "[" * 100_000 + "]" * 100_000
        connection = sqlite3.connect(self.config.state.database)
        self.addCleanup(connection.close)
        connection.execute("UPDATE operations SET request_json = ? WHERE id = ?", (nested, operation_id))
        connection.commit()
        for state in ("running", "terminated"):
            with self.subTest(state):
                controller = self.build(
                    observation=observation_demand(1),
                    config=load(write_config(self.root, config={"controller": {"max_instances": 2}})),
                )
                self.aws.instances_result = [
                    replace(
                        instance(instance_id="i-seed", operation=operation_id, state=state),
                        launch_time=self.clock.now - 600,
                    )
                ]
                with self.assertRaises(RecursionError):
                    controller.apply()
                self.assertIn(("owned_instances", "test-deployment"), self.aws.calls)
                self.assertEqual([call for call in self.aws.calls if call[0] == "run_spot"], [])
                row = self.reopened().operation(operation_id)
                self.assertEqual(row.state, "running")
                self.assertIsNone(row.settled_micros)
                # Pricing stops as well, so no other bound can stand in for the frozen price.
                for price in (controller.cost.price_ceiling_micros, controller.cost.settlement_price_micros):
                    with self.assertRaises(RecursionError):
                        price(row)

    def test_a_lowered_configuration_does_not_reprice_an_admitted_operation(self):
        config = load(
            write_config(
                self.root,
                config={
                    "controller": {"max_instances": 2},
                    "aws": {"max_spot_price": "0.0400", "max_lifetime_seconds": 3600},
                    "budget": {"incidental_per_hour": "0.05", "non_compute_allowance": "0.5"},
                },
            )
        )
        controller = self.build(observation=observation_demand(1), config=config)
        first = controller.apply()
        self.assertEqual(first["decision"], "launched")
        operation_id = first["operation"]
        self.assertEqual(first["budget"]["per_launch_reservation"], "0.590000")
        self.clock.advance(600)
        lowered_path = write_config(
            self.root,
            config={
                "controller": {"max_instances": 2},
                "aws": {"max_spot_price": "0.0100", "max_lifetime_seconds": 3600},
                "budget": {"allowance": "10.00"},
            },
        )
        # Dropping the optional rows is the configuration edit under test.
        lowered_path.write_text(
            "\n".join(
                line
                for line in lowered_path.read_text().splitlines()
                if "non_compute_allowance" not in line and "incidental_per_hour" not in line
            )
        )
        lowered = load(lowered_path)
        changed = self.build(
            config=lowered,
            observation=observation_demand(1),
            aws=FakeAws(spot_quote=quote(price_micros=10_000, clock=self.clock)),
        )
        status = changed.status()
        # The admitted basis, not the lowered configuration, prices the outstanding
        # operation: accrued 0.011668 and committed 0.586669 before and after.
        self.assertEqual(status["budget"]["spend"], "0.011668")
        self.assertEqual(status["budget"]["committed"], "0.586669")
        admitted = self.reopened().operation(operation_id)
        self.assertEqual(admitted.reservation_micros, 590_000)
        self.assertEqual(
            json.loads(admitted.request_json)["InstanceMarketOptions"]["SpotOptions"]["MaxPrice"],
            "0.040000",
        )
        # The new settings apply to the next admission only.
        second = changed.apply()
        self.assertEqual(second["decision"], "launched")
        self.assertEqual(second["budget"]["per_launch_reservation"], "0.010000")
        fresh = self.reopened().operation(second["operation"])
        self.assertEqual(fresh.reservation_micros, 10_000)
        self.assertEqual(fresh.admitted_incidental_per_hour_micros, 0)
        self.assertEqual(fresh.admitted_buffer_micros, 0)
        self.assertEqual(
            json.loads(fresh.request_json)["InstanceMarketOptions"]["SpotOptions"]["MaxPrice"],
            "0.010000",
        )


class ReapTests(ControllerCase):
    def test_reap_plans_only_expired_owned_instances(self):
        controller = self.build()
        self.aws.instances_result = [
            instance(instance_id="i-expired", operation="a", expires_at=self.clock.now - 5),
            instance(instance_id="i-live", operation="b", expires_at=self.clock.now + 500),
            instance(instance_id="i-gone", operation="c", state="terminated", expires_at=self.clock.now - 5),
        ]
        result = controller.reap()
        self.assertEqual(result["decision"], "planned")
        self.assertEqual([item["instance_id"] for item in result["expired"]], ["i-expired"])
        self.assertEqual(self.aws.mutations(), [])
        self.assertEqual(self.observer.calls, 0)

    def test_reap_reports_a_denied_termination_without_claiming_success(self):
        # The documented failure shape: the ids are filled before the provider
        # call, so a denial keeps them and leaves refused_resources empty. Only
        # the decision and the top-level refusal distinguish success.
        controller = self.build()
        self.aws.instances_result = [
            instance(instance_id="i-expired", operation="a", expires_at=self.clock.now - 5)
        ]
        self.aws.terminate_error = ProviderRefusal("AWS_REFUSED", "UnauthorizedOperation")
        result = controller.reap(apply=True)
        self.assertEqual(result["decision"], "cleanup_failed")
        self.assertEqual(result["termination_requested"], ["i-expired"])
        self.assertEqual(result["refused_resources"], [])
        self.assertEqual(result["refusal"]["reason"], "AWS_REFUSED")
        self.assertNotIn("confirmation", result)
        self.assertEqual(result["cleanup"]["requested"], 1)
        self.assertEqual(result["cleanup"]["denied"], 1)
        self.assertEqual(result["cleanup"]["unresolved"], 1)
        self.assertEqual(result["cleanup"]["terminated"], 0)

    def test_reap_apply_requests_termination_and_does_not_claim_confirmation(self):
        controller = self.build()
        self.aws.instances_result = [instance(instance_id="i-expired", operation="a", expires_at=self.clock.now - 5)]
        result = controller.reap(apply=True)
        self.assertEqual(result["decision"], "termination_requested")
        self.assertEqual(self.aws.terminated, ["i-expired"])
        self.assertIn("not confirmed removal", result["confirmation"])

    def test_reap_refuses_an_instance_without_an_operation_identity(self):
        controller = self.build()
        self.aws.instances_result = [
            instance(instance_id="i-pending", operation="pending", expires_at=self.clock.now - 5)
        ]
        result = controller.reap()
        self.assertEqual(result["refused_resources"][0]["reason"], "OPERATION_TAG_INVALID")
        self.assertEqual(result["expired"], [])

    def test_reap_refuses_malformed_expiry(self):
        controller = self.build()
        self.aws.instances_result = [instance(instance_id="i-bad", operation="a")]
        result = controller.reap()
        self.assertEqual(result["refused_resources"][0]["reason"], "EXPIRY_TAG_INVALID")
        self.assertEqual(result["expired"], [])

    def test_reap_does_not_need_forgejo_or_the_ledger(self):
        controller = self.build()
        controller.observer = FakeObserver(error=ProviderRefusal("FORGEJO_UNAVAILABLE"))
        self.aws.instances_result = []
        result = controller.reap()
        self.assertEqual(result["decision"], "planned")
        self.assertFalse(self.config.state.database.exists())

    def test_reap_never_launches(self):
        controller = self.build()
        self.aws.instances_result = [instance(instance_id="i-expired", operation="a", expires_at=self.clock.now - 5)]
        controller.reap(apply=True)
        self.assertEqual([call[0] for call in self.aws.mutations()], ["terminate"])

    def test_reap_apply_reports_an_all_refused_inventory_as_degraded(self):
        controller = self.build()
        self.aws.instances_result = [instance(instance_id="i-bad-expiry", operation="a")]
        result = controller.reap(apply=True)
        self.assertEqual(result["decision"], "cleanup_degraded")
        self.assertEqual(result["termination_requested"], [])
        self.assertEqual(self.aws.mutations(), [])
        self.assertNotIn("confirmation", result)
        self.assertEqual(
            {
                key: result["cleanup"][key]
                for key in ("inventory_verified", "observed", "expired", "requested", "refused", "denied", "unresolved")
            },
            {
                "inventory_verified": True,
                "observed": 1,
                "expired": 0,
                "requested": 0,
                "refused": 1,
                "denied": 0,
                "unresolved": 1,
            },
        )

    def test_reap_apply_mixed_inventory_keeps_both_outcomes(self):
        controller = self.build()
        self.aws.instances_result = [
            instance(instance_id="i-expired", operation="a", expires_at=self.clock.now - 5),
            instance(instance_id="i-bad-expiry", operation="b"),
        ]
        result = controller.reap(apply=True)
        self.assertEqual(result["decision"], "cleanup_degraded")
        self.assertEqual(self.aws.terminated, ["i-expired"])
        self.assertEqual(result["termination_requested"], ["i-expired"])
        self.assertEqual([item["instance_id"] for item in result["expired"]], ["i-expired"])
        self.assertEqual([item["instance_id"] for item in result["refused_resources"]], ["i-bad-expiry"])
        self.assertEqual(result["cleanup"]["requested"], 1)
        self.assertEqual(result["cleanup"]["refused"], 1)
        self.assertIn("not confirmed removal", result["confirmation"])

    def test_reap_apply_with_a_verified_empty_inventory_succeeds(self):
        controller = self.build()
        self.aws.instances_result = []
        result = controller.reap(apply=True)
        self.assertEqual(result["decision"], "termination_requested")
        self.assertEqual(result["termination_requested"], [])
        self.assertNotIn("confirmation", result)
        self.assertTrue(result["cleanup"]["inventory_verified"])
        self.assertEqual(result["cleanup"]["observed"], 0)
        self.assertEqual(result["cleanup"]["unresolved"], 0)
        self.assertEqual(result["cleanup"]["attempted_at"], self.clock.now)
        self.assertEqual(result["cleanup"]["completed_at"], self.clock.now)
        self.assertEqual(self.aws.mutations(), [])

    def test_reap_apply_never_terminates_malformed_ownership_or_expiry(self):
        controller = self.build()
        self.aws.instances_result = [
            instance(instance_id="i-pending", operation="pending", expires_at=self.clock.now - 5),
            instance(instance_id="i-bad-expiry", operation="a", **{"ci-burst:expires-at": "not-a-number"}),
        ]
        result = controller.reap(apply=True)
        self.assertEqual(result["decision"], "cleanup_degraded")
        self.assertEqual(result["termination_requested"], [])
        self.assertEqual(self.aws.mutations(), [])
        self.assertEqual(result["cleanup"]["requested"], 0)
        self.assertEqual(result["cleanup"]["refused"], 2)
        self.assertEqual(
            [item["reason"] for item in result["refused_resources"]],
            ["OPERATION_TAG_INVALID", "EXPIRY_TAG_INVALID"],
        )

    def test_reap_delayed_readback_never_claims_confirmed_removal(self):
        controller = self.build()
        self.aws.instances_result = [
            instance(instance_id="i-expired", operation="a", expires_at=self.clock.now - 5)
        ]
        requested = controller.reap(apply=True)
        self.assertEqual(requested["decision"], "termination_requested")
        self.assertEqual(requested["cleanup"]["requested"], 1)
        self.assertEqual(requested["cleanup"]["terminating"], 0)
        self.assertEqual(requested["cleanup"]["terminated"], 0)
        self.assertEqual(requested["cleanup"]["unresolved"], 1)

        self.aws.instances_result = [
            instance(
                instance_id="i-expired", operation="a", state="shutting-down", expires_at=self.clock.now - 5
            )
        ]
        stopping = controller.reap(apply=True)
        self.assertEqual(stopping["cleanup"]["requested"], 0)
        self.assertEqual(stopping["cleanup"]["skipped"], 1)
        self.assertEqual(stopping["cleanup"]["terminating"], 1)
        self.assertEqual(stopping["cleanup"]["terminated"], 0)
        self.assertEqual(stopping["cleanup"]["unresolved"], 1)

        self.aws.instances_result = [
            instance(instance_id="i-expired", operation="a", state="terminated", expires_at=self.clock.now - 5)
        ]
        terminated = controller.reap(apply=True)
        self.assertEqual(terminated["decision"], "termination_requested")
        self.assertEqual(terminated["cleanup"]["skipped"], 1)
        self.assertEqual(terminated["cleanup"]["terminating"], 0)
        self.assertEqual(terminated["cleanup"]["terminated"], 1)
        self.assertEqual(terminated["cleanup"]["unresolved"], 0)


class StatusTests(ControllerCase):
    def test_status_reports_cloud_unavailable_not_clean(self):
        controller = self.build()
        self.aws.error = ProviderRefusal("AWS_REFUSED", "AccessDenied")
        result = controller.status()
        self.assertEqual(result["decision"], "reported")
        self.assertFalse(result["cloud"]["available"])
        self.assertEqual(result["cloud"]["refusal"]["reason"], "AWS_REFUSED")

    def test_status_separates_instance_state_from_runner_readiness(self):
        controller = self.build()
        self.aws.instances_result = [instance(operation="op")]
        result = controller.status()
        self.assertTrue(result["cloud"]["available"])
        self.assertFalse(result["runner_readiness"]["known"])

    def test_status_reports_discrepancies(self):
        controller = self.build()
        self.aws.instances_result = [instance(operation="unrecorded")]
        result = controller.status()
        self.assertEqual(result["slot"]["discrepancies"][0]["operation"], "unrecorded")


class RedactionTests(ControllerCase):
    def test_reported_plan_contains_no_token_value(self):
        controller = self.build(observation=observation_demand())
        controller.observer = FakeObserver(observation=observation_demand())
        import os

        os.environ["CI_BURST_TEST_TOKEN"] = "synthetic-secret-value"
        self.addCleanup(os.environ.pop, "CI_BURST_TEST_TOKEN", None)
        result = controller.plan()
        self.assertNotIn("synthetic-secret-value", json.dumps(result))


CLEANUP_ENV = "CI_BURST_TEST_CLEANUP_TOKEN"
CLEANUP_SECRET = "sentinel-cleanup-secret"
NAME = "burst-ip-10-0-0-1"
OTHER = "burst-ip-10-0-0-2"


class WriteTransport:
    """The transport of the real registration client: it answers a GET from its rows and records every request."""

    def __init__(self, rows=(), delete_error=None):
        self.rows = {item.id: item for item in rows}
        self.delete_error = delete_error
        self.requests = []

    def get(self, url, headers, deadline=None):
        self.requests.append(("GET", url, dict(headers)))
        item = self.rows.get(int(url.rsplit("/", 1)[1]))
        if item is None:
            raise ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 404")
        body = {"id": item.id, "name": item.name, "status": item.status, "labels": ["cloud-ci"], "ephemeral": item.ephemeral}
        return json.dumps(body).encode()

    def delete(self, url, headers, deadline=None):
        self.requests.append(("DELETE", url, dict(headers)))
        if self.delete_error is not None:
            raise self.delete_error


class RegistrationCleanupTests(ControllerCase):
    """The cleanup deletes the registration of a worker that the ledger knows has ended, and nothing else.

    Every pass here enables the cleanup unless it says otherwise. A worker is seeded as ended with ``ended`` and
    as running with ``live``; the registration list and the write client answer from the same synthetic rows.
    """

    def cleanup_config(self, cleanup=None, **sections):
        table = {"token_env": CLEANUP_ENV, **(cleanup or {})}
        return load(write_config(self.root, config={"registration_cleanup": table, **sections}))

    def build(
        self, *, registrations=None, runners=None, observation=None, aws=None, config=None, ledger=None, observer=None
    ):
        self.config = config or self.cleanup_config()
        self.aws = aws or FakeAws(spot_quote=quote(clock=self.clock))
        self.observer = observer or FakeObserver(observation or observation_empty(), runners=runners)
        self.ledger = ledger or Ledger(self.config.state.database, clock=self.clock)
        return Controller(
            self.config,
            observer=self.observer,
            aws=self.aws,
            ledger=self.ledger,
            registrations=registrations,
            clock=self.clock,
        )

    def ended(self, name, operation_id, *, detail=INSTANCE_TERMINATED, request=None):
        """Seed a worker whose operation is terminal, with ``name`` recorded from the provider read."""
        self.seed(
            state="terminal",
            operation_id=operation_id,
            instance_id="i-" + operation_id,
            reservation=0,
            request=request,
            age=self.PAST_THE_GRACE,
        )
        ledger = self.reopened()
        ledger.set_state(operation_id, "terminal", detail=detail)
        if name is not None:
            ledger.set_runner_name(operation_id, name)
        return operation_id

    def live(self, operation_id, label=None, state="running"):
        """Seed a running worker and return the provider's listing of its instance."""
        self.seed(
            state="running",
            operation_id=operation_id,
            instance_id="i-" + operation_id,
            age=self.PAST_THE_GRACE,
        )
        return instance(
            instance_id="i-" + operation_id,
            operation=operation_id,
            state=state,
            private_dns_name=private_dns(label) if label else None,
        )

    def listing(self, *instances):
        return FakeAws(spot_quote=quote(clock=self.clock), instances=instances)

    def pass_over(self, *rows, client=None, **options):
        """Apply once over a registration list of ``rows``; ``client`` re-reads the same rows unless given."""
        self.client = client if client is not None else FakeRegistrations(*rows)
        controller = self.build(registrations=self.client, runners=runners_listing(*rows), **options)
        return controller.apply()

    def report(self, deleted=0, skipped=0, failed=0, reasons=None, cap=20, **extra):
        return {
            "enabled": True,
            "cap": cap,
            "deleted": deleted,
            "skipped": skipped,
            "failed": failed,
            "reasons": reasons or {},
            **extra,
        }

    def assertNoRequest(self):
        self.assertEqual((self.client.reads, self.client.deletes), ([], []))

    def decision_without_cleanup(self):
        """The decision of the same pass when the cleanup finds no registration to judge."""
        return self.pass_over()["decision"]

    def real_client(self, transport, environ=None):
        return ForgejoRegistrations(
            self.config.forgejo.base_url,
            self.config.forgejo.repository,
            CLEANUP_ENV,
            transport=transport,
            environ={CLEANUP_ENV: CLEANUP_SECRET} if environ is None else environ,
        )

    # -- opt-in -------------------------------------------------------------
    def test_without_the_cleanup_table_no_client_is_built_and_no_request_is_made(self):
        self.ended(NAME, "op-a")
        with mock.patch("ci_burst.controller.ForgejoRegistrations") as built:
            controller = self.build(
                runners=runners_listing(registration(7, NAME)), config=load(write_config(self.root))
            )
            result = controller.apply()
        self.assertNotIn("registration_cleanup", result)
        built.assert_not_called()
        # The snapshot read is the only Forgejo read, as before.
        self.assertEqual(self.observer.runner_calls, 1)

    def test_the_cleanup_adds_its_report_and_changes_nothing_else(self):
        outcomes = []
        for directory, config in (("off", None), ("on", {"registration_cleanup": {"token_env": CLEANUP_ENV}})):
            root = self.root / directory
            root.mkdir()
            self.config = load(write_config(root, config=config))
            self.ended(NAME, "op-a")
            self.ended(OTHER, "op-b")
            rows = (registration(7, NAME), registration(8, OTHER, status="active"))
            client = FakeRegistrations(*rows)
            result = self.build(registrations=client, runners=runners_listing(*rows), config=self.config).apply()
            connection = sqlite3.connect(self.config.state.database)
            self.addCleanup(connection.close)
            outcomes.append((result, client, list(connection.iterdump())))
        (off, off_client, off_ledger), (on, on_client, on_ledger) = outcomes
        self.assertNotIn("registration_cleanup", off)
        self.assertEqual((off_client.reads, off_client.deletes), ([], []))
        # The registration that the list shows connected is skipped from the list, with no request.
        self.assertEqual(
            on.pop("registration_cleanup"), self.report(deleted=1, skipped=1, reasons={"not_offline": 1})
        )
        self.assertEqual((on_client.reads, on_client.deletes), ([7], [7]))
        # No other part of the result moves, and the ledger gets no count, row or table.
        self.assertEqual(on, off)
        self.assertEqual(on_ledger, off_ledger)

    # -- an exact match is re-read and deleted -----------------------------
    def test_an_ended_workers_registration_is_re_read_and_deleted_by_identifier(self):
        self.ended(NAME, "op-a")
        result = self.pass_over(registration(7, NAME))
        self.assertEqual(result["registration_cleanup"], self.report(deleted=1))
        self.assertEqual((self.client.reads, self.client.deletes), ([7], [7]))
        self.assertEqual(self.client.rows, {})

    def test_the_snapshot_counts_do_not_subtract_a_deleted_registration(self):
        self.ended(NAME, "op-a")
        result = self.pass_over(registration(7, NAME), registration(8, OTHER, status="active"))
        self.assertEqual(result["registration_cleanup"]["deleted"], 1)
        fleet = result["fleet"]
        self.assertEqual((fleet["active_registrations"], fleet["offline_registrations"]), (1, 1))
        stored = self.reopened().latest_fleet_observation()
        self.assertEqual((stored["active_registrations"], stored["offline_registrations"]), (1, 1))

    def test_the_report_comes_with_a_launch_and_without_one(self):
        self.ended(NAME, "op-a")
        without = self.pass_over(registration(7, NAME))
        self.assertNotEqual(without["decision"], "launched")
        self.assertEqual(without["registration_cleanup"], self.report(deleted=1))
        launched = self.pass_over(registration(8, OTHER), observation=observation_demand())
        self.assertEqual(launched["decision"], "launched")
        self.assertEqual(launched["registration_cleanup"], self.report(after_launch=True))

    def test_a_pass_that_launched_sends_no_cleanup_request(self):
        # A worker launched in this pass is in no inventory the step holds; it could register under an ended
        # worker's reused name before the list is read. The next pass judges it.
        self.ended(NAME, "op-a")
        result = self.pass_over(registration(7, NAME), observation=observation_demand())
        self.assertEqual(result["decision"], "launched")
        self.assertEqual(result["registration_cleanup"], self.report(after_launch=True))
        self.assertNoRequest()

    def test_a_failed_launch_keeps_its_decision_and_skips_the_cleanup(self):
        # A pass of several launches can fail after an earlier one was accepted, so it skips the step too.
        self.ended(NAME, "op-a")
        aws = self.listing()
        aws.run_error = ProviderRefusal("AWS_REFUSED", "InsufficientInstanceCapacity")
        result = self.pass_over(registration(7, NAME), aws=aws, observation=observation_demand())
        self.assertEqual(result["decision"], "launch_failed")
        self.assertEqual(result["registration_cleanup"], self.report(after_launch=True))
        self.assertNoRequest()

    # -- what is never matched ---------------------------------------------
    def test_a_registration_that_no_recorded_name_matches_is_left_whatever_its_age(self):
        self.ended(NAME, "op-a")
        result = self.pass_over(registration(5, "burst-ip-10-9-9-9"), registration(6, "someone-elses-runner"))
        self.assertEqual(result["registration_cleanup"], self.report())
        self.assertNoRequest()

    def test_a_worker_that_predates_recorded_names_leaves_its_registration(self):
        self.ended(None, "op-old")
        result = self.pass_over(registration(5, NAME))
        self.assertEqual(result["registration_cleanup"], self.report())
        self.assertNoRequest()

    def test_a_persistent_runner_with_a_recorded_name_is_skipped_and_never_deleted(self):
        self.ended(NAME, "op-a")
        result = self.pass_over(registration(7, NAME, ephemeral=False))
        self.assertEqual(result["registration_cleanup"], self.report(skipped=1, reasons={"not_ephemeral": 1}))
        self.assertNoRequest()

    def test_a_name_that_only_shares_a_prefix_is_left(self):
        self.ended(NAME, "op-a")
        rows = (registration(5, NAME + "0"), registration(6, NAME[:-1]), registration(7, "burst-"))
        result = self.pass_over(*rows)
        self.assertEqual(result["registration_cleanup"], self.report())
        self.assertNoRequest()

    def test_a_live_instance_with_the_same_derived_name_keeps_the_registration(self):
        self.ended(NAME, "op-old")
        aws = self.listing(self.live("op-live", "ip-10-0-0-1"))
        result = self.pass_over(registration(7, NAME), aws=aws)
        self.assertEqual(result["registration_cleanup"], self.report(skipped=1, reasons={"name_in_use": 1}))
        self.assertNoRequest()
        # The live worker's own name was read in this pass, from the provider.
        self.assertEqual(self.reopened().operation("op-live").runner_name, NAME)

    def test_a_worker_on_its_way_out_still_keeps_the_name_in_use(self):
        self.ended(NAME, "op-old")
        aws = self.listing(self.live("op-live", "ip-10-0-0-1", state="shutting-down"))
        result = self.pass_over(registration(7, NAME), aws=aws)
        self.assertEqual(result["registration_cleanup"], self.report(skipped=1, reasons={"name_in_use": 1}))
        self.assertNoRequest()

    def test_two_registrations_with_one_name_are_both_left(self):
        self.ended(NAME, "op-a")
        result = self.pass_over(registration(3, NAME), registration(4, NAME))
        self.assertEqual(result["registration_cleanup"], self.report(skipped=2, reasons={"ambiguous_name": 2}))
        self.assertNoRequest()

    def test_a_name_that_two_ended_workers_recorded_is_still_deleted(self):
        # A private address that EC2 hands out again gives two workers one name. Both ended, so the offline
        # registration is an ended worker's either way, and a reused address must not strand it.
        self.ended(NAME, "op-a")
        self.ended(NAME, "op-b")
        result = self.pass_over(registration(7, NAME))
        self.assertEqual(result["registration_cleanup"], self.report(deleted=1))
        self.assertEqual((self.client.reads, self.client.deletes), ([7], [7]))

    def test_a_worker_whose_instance_is_still_running_is_not_a_match(self):
        aws = self.listing(self.live("op-live", "ip-10-0-0-1"))
        result = self.pass_over(registration(7, NAME), aws=aws)
        self.assertEqual(result["registration_cleanup"], self.report())
        self.assertNoRequest()

    def test_a_worker_that_aged_out_of_the_listing_is_not_ended(self):
        # The provider stopped listing the instance. That ends the operation, but no provider read said
        # "terminated", so the name is not known to be free.
        self.live("op-gone", "ip-10-0-0-1")
        self.reopened().set_runner_name("op-gone", NAME)
        self.clock.advance(INSTANCE_RETENTION_SECONDS + 1)
        result = self.pass_over(registration(7, NAME))
        operation = self.reopened().operation("op-gone")
        self.assertEqual((operation.state, operation.detail), ("terminal", "instance_not_retained"))
        self.assertEqual(result["registration_cleanup"], self.report())
        self.assertNoRequest()

    def test_workers_of_another_deployment_region_or_account_are_not_matched(self):
        foreign = {
            "TagSpecifications": [
                {
                    "ResourceType": "instance",
                    "Tags": [
                        {"Key": MANAGED_TAG, "Value": "true"},
                        {"Key": DEPLOYMENT_TAG, "Value": "other-deployment"},
                        {"Key": OPERATION_TAG, "Value": "op-d"},
                    ],
                }
            ]
        }
        self.ended("burst-ip-10-0-2-1", "op-d", request=foreign)
        self.ended("burst-ip-10-0-2-2", "op-r")
        self.ended("burst-ip-10-0-2-3", "op-c")
        self.ended(NAME, "op-a")
        connection = sqlite3.connect(self.config.state.database)
        self.addCleanup(connection.close)
        connection.execute("UPDATE operations SET region = 'us-east-1' WHERE id = 'op-r'")
        connection.execute("UPDATE operations SET account = '444455556666' WHERE id = 'op-c'")
        connection.commit()
        rows = (
            registration(1, "burst-ip-10-0-2-1"),
            registration(2, "burst-ip-10-0-2-2"),
            registration(3, "burst-ip-10-0-2-3"),
            registration(4, NAME),
        )
        result = self.pass_over(*rows)
        # The worker of this deployment is cleaned up; the three of other scopes are not even judged.
        self.assertEqual(result["registration_cleanup"], self.report(deleted=1))
        self.assertEqual((self.client.reads, self.client.deletes), ([4], [4]))

    # -- the re-read ----------------------------------------------------------
    def test_a_404_on_the_re_read_counts_as_already_removed_without_a_delete(self):
        self.ended(NAME, "op-a")
        client = FakeRegistrations()
        result = self.pass_over(registration(7, NAME), client=client)
        self.assertEqual(result["registration_cleanup"], self.report(deleted=1))
        self.assertEqual((client.reads, client.deletes), ([7], []))

    def test_a_404_on_the_delete_counts_as_already_removed(self):
        self.ended(NAME, "op-a")
        row = registration(7, NAME)
        transport = WriteTransport(
            [row], delete_error=ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 404")
        )
        result = self.pass_over(row, client=self.real_client(transport))
        self.assertEqual(result["registration_cleanup"], self.report(deleted=1))
        self.assertEqual([request[0] for request in transport.requests], ["GET", "DELETE"])

    def test_a_registration_that_the_list_shows_connected_is_skipped_without_a_re_read(self):
        self.ended(NAME, "op-a")
        for status in ("active", "idle"):
            with self.subTest(status=status):
                result = self.pass_over(registration(7, NAME, status=status))
                self.assertEqual(result["registration_cleanup"], self.report(skipped=1, reasons={"not_offline": 1}))
                self.assertNoRequest()

    def test_a_registration_that_reconnected_is_skipped_as_not_offline(self):
        self.ended(NAME, "op-a")
        for status in ("active", "idle"):
            with self.subTest(status=status):
                client = FakeRegistrations(registration(7, NAME, status=status))
                result = self.pass_over(registration(7, NAME), client=client)
                self.assertEqual(result["registration_cleanup"], self.report(skipped=1, reasons={"not_offline": 1}))
                self.assertEqual((client.reads, client.deletes), ([7], []))

    def test_a_registration_that_changed_is_skipped_as_changed(self):
        self.ended(NAME, "op-a")
        changed = {
            "another name": registration(7, OTHER),
            "another identifier": registration(8, NAME),
            "a persistent runner": registration(7, NAME, ephemeral=False),
        }
        for label, current in changed.items():
            with self.subTest(label):
                client = FakeRegistrations()
                client.rows[7] = current
                result = self.pass_over(registration(7, NAME), client=client)
                self.assertEqual(result["registration_cleanup"], self.report(skipped=1, reasons={"changed": 1}))
                self.assertEqual((client.reads, client.deletes), ([7], []))

    def test_a_re_read_that_cannot_be_parsed_is_skipped(self):
        self.ended(NAME, "op-a")
        for reason in ("FORGEJO_RUNNERS_INVALID_JSON", "FORGEJO_RUNNERS_UNEXPECTED_SHAPE", "FORGEJO_RUNNERS_UNKNOWN_STATUS"):
            with self.subTest(reason):
                client = FakeRegistrations(registration(7, NAME))
                client.read_errors[7] = ObservationRefusal(reason, "runner 7")
                result = self.pass_over(registration(7, NAME), client=client)
                self.assertEqual(result["registration_cleanup"], self.report(skipped=1, reasons={"unparseable": 1}))
                self.assertEqual((client.reads, client.deletes), ([7], []))

    # -- the cap ----------------------------------------------------------------
    def test_the_default_cap_is_twenty_and_the_rest_wait_for_a_later_pass(self):
        rows = []
        for index in range(25):
            name = f"burst-ip-10-0-1-{index}"
            self.ended(name, f"op-{index:02d}")
            rows.append(registration(100 + index, name))
        result = self.pass_over(*reversed(rows))
        self.assertEqual(
            result["registration_cleanup"], self.report(deleted=20, skipped=5, reasons={"cap_reached": 5})
        )
        self.assertEqual(self.client.deletes, [100 + index for index in range(20)])
        self.assertEqual(sorted(self.client.rows), [120, 121, 122, 123, 124])

    def test_a_configured_cap_takes_the_lowest_identifiers_first(self):
        rows = []
        for index, identifier in enumerate((9, 3, 7, 5)):
            name = f"burst-ip-10-0-1-{index}"
            self.ended(name, f"op-{index}")
            rows.append(registration(identifier, name))
        config = self.cleanup_config({"cap": 2})
        result = self.pass_over(*rows, config=config)
        self.assertEqual(
            result["registration_cleanup"], self.report(deleted=2, skipped=2, reasons={"cap_reached": 2}, cap=2)
        )
        self.assertEqual((self.client.reads, self.client.deletes), ([3, 5], [3, 5]))

    def test_the_re_reads_do_not_count_as_snapshot_reads(self):
        rows = []
        for index in range(3):
            name = f"burst-ip-10-0-1-{index}"
            self.ended(name, f"op-{index}")
            rows.append(registration(10 + index, name))
        self.pass_over(*rows)
        self.assertEqual(self.client.reads, [10, 11, 12])
        self.assertEqual(self.observer.runner_calls, 1)

    # -- failures never reach the pass ---------------------------------------
    def test_a_5xx_on_the_delete_is_counted_failed_and_leaves_the_pass_unchanged(self):
        self.ended(NAME, "op-a")
        client = FakeRegistrations(registration(7, NAME))
        client.delete_errors[7] = ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 503")
        result = self.pass_over(registration(7, NAME), client=client)
        self.assertEqual(result["registration_cleanup"], self.report(failed=1, reasons={"http_503": 1}))
        # One try, and the pass decided as it would with the cleanup off: no launch, no other mutation.
        self.assertEqual(client.deletes, [7])
        self.assertEqual(result["decision"], self.decision_without_cleanup())
        self.assertEqual(self.aws.mutations(), [])

    def test_every_refused_status_of_the_delete_is_a_failure_with_its_own_reason(self):
        self.ended(NAME, "op-a")
        for status in (400, 401, 403, 500):
            with self.subTest(status=status):
                client = FakeRegistrations(registration(7, NAME))
                client.delete_errors[7] = ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", f"HTTP {status}")
                result = self.pass_over(registration(7, NAME), client=client)
                self.assertEqual(
                    result["registration_cleanup"], self.report(failed=1, reasons={f"http_{status}": 1})
                )
                self.assertEqual(client.deletes, [7])

    def test_a_failed_delete_is_not_retried_and_the_next_registration_is_tried(self):
        self.ended(NAME, "op-a")
        self.ended(OTHER, "op-b")
        client = FakeRegistrations(registration(7, NAME), registration(8, OTHER))
        client.delete_errors[7] = ObservationRefusal("FORGEJO_UNEXPECTED_STATUS", "HTTP 502")
        result = self.pass_over(registration(7, NAME), registration(8, OTHER), client=client)
        self.assertEqual(
            result["registration_cleanup"], self.report(deleted=1, failed=1, reasons={"http_502": 1})
        )
        self.assertEqual(client.deletes, [7, 8])

    def test_a_transport_error_is_a_failure_that_names_the_stable_reason_only(self):
        self.ended(NAME, "op-a")
        client = FakeRegistrations(registration(7, NAME))
        client.read_errors[7] = ObservationRefusal("FORGEJO_UNREACHABLE", "connection to a private host failed")
        result = self.pass_over(registration(7, NAME), client=client)
        self.assertEqual(result["registration_cleanup"], self.report(failed=1, reasons={"forgejo_unreachable": 1}))
        self.assertNotIn("private host", json.dumps(result))
        self.assertEqual(client.deletes, [])

    def test_an_exception_in_the_step_is_counted_and_never_reaches_the_pass(self):
        self.ended(NAME, "op-a")
        client = FakeRegistrations(registration(7, NAME))

        def explode(runner_id):
            raise RuntimeError("detail of the defect")

        client.on_read = explode
        result = self.pass_over(registration(7, NAME), client=client)
        self.assertEqual(
            result["registration_cleanup"],
            self.report(failed=1, reasons={"step_error": 1}, error="RuntimeError"),
        )
        self.assertNotIn("detail of the defect", json.dumps(result))
        self.assertEqual(result["decision"], self.decision_without_cleanup())

    def test_a_missing_cleanup_token_skips_every_registration_and_sends_nothing(self):
        self.ended(NAME, "op-a")
        self.ended(OTHER, "op-b")
        rows = (registration(7, NAME), registration(8, OTHER))
        transport = WriteTransport(rows)
        result = self.pass_over(*rows, client=self.real_client(transport, environ={}))
        self.assertEqual(result["registration_cleanup"], self.report(skipped=2, reasons={"token_missing": 2}))
        self.assertEqual(transport.requests, [])
        self.assertEqual(result["decision"], self.decision_without_cleanup())
        # The variable's name may be reported by the refusal; the result keeps the reason only.
        self.assertNotIn(CLEANUP_ENV, json.dumps(result))

    def test_a_malformed_cleanup_token_skips_the_registration_and_sends_nothing(self):
        self.ended(NAME, "op-a")
        transport = WriteTransport([registration(7, NAME)])
        client = self.real_client(transport, environ={CLEANUP_ENV: "a token\nwith a line break"})
        result = self.pass_over(registration(7, NAME), client=client)
        self.assertEqual(result["registration_cleanup"], self.report(skipped=1, reasons={"token_invalid": 1}))
        self.assertEqual(transport.requests, [])
        self.assertNotIn("line break", json.dumps(result))

    def test_the_real_client_sends_the_cleanup_token_alone_to_one_address(self):
        self.ended(NAME, "op-a")
        row = registration(7, NAME)
        transport = WriteTransport([row])
        environ = {CLEANUP_ENV: CLEANUP_SECRET, "CI_BURST_TEST_TOKEN": "queue-token-sentinel"}
        result = self.pass_over(row, client=self.real_client(transport, environ))
        address = "https://forgejo.example/api/v1/repos/owner/repo/actions/runners/7"
        self.assertEqual([(method, url) for method, url, _ in transport.requests], [("GET", address), ("DELETE", address)])
        for _, _, headers in transport.requests:
            self.assertEqual(headers["Authorization"], "token " + CLEANUP_SECRET)
        self.assertEqual(result["registration_cleanup"], self.report(deleted=1))
        # The result carries counts and reasons: no token, no registration name, no address.
        text = json.dumps(result)
        for secret in (CLEANUP_SECRET, "queue-token-sentinel", NAME, address):
            self.assertNotIn(secret, text)

    def test_the_write_client_is_built_from_the_variable_name_and_only_when_a_candidate_needs_it(self):
        row = registration(7, NAME)
        with mock.patch("ci_burst.controller.ForgejoRegistrations") as built:
            built.return_value = FakeRegistrations(row)
            # No ended worker: nothing to re-read, so no client.
            self.build(runners=runners_listing(row)).apply()
            built.assert_not_called()
            self.ended(NAME, "op-a")
            self.build(runners=runners_listing(row)).apply()
        built.assert_called_once_with(
            self.config.forgejo.base_url,
            self.config.forgejo.repository,
            CLEANUP_ENV,
            timeout_seconds=self.config.forgejo.timeout_seconds,
            max_response_bytes=self.config.forgejo.max_response_bytes,
        )
        self.assertEqual(built.return_value.deletes, [7])

    # -- the pass budget -------------------------------------------------------
    def test_a_budget_below_the_forgejo_timeout_defers_the_step_without_a_request(self):
        self.ended(NAME, "op-a")
        config = self.cleanup_config(controller={"pass_deadline_seconds": 30}, forgejo={"timeout_seconds": 60})
        result = self.pass_over(registration(7, NAME), config=config)
        self.assertEqual(result["registration_cleanup"], self.report(deferred=True))
        self.assertEqual(self.observer.runner_calls, 0)
        self.assertNoRequest()

    def test_a_slow_snapshot_leaves_no_budget_for_the_step(self):
        self.ended(NAME, "op-a")
        config = self.cleanup_config(controller={"pass_deadline_seconds": 30})
        observer = FakeObserver(observation_empty(), runners=runners_listing(registration(7, NAME)))
        read = observer.runners

        def slow():
            self.clock.advance(25)
            return read()

        observer.runners = slow
        client = FakeRegistrations(registration(7, NAME))
        result = self.build(registrations=client, observer=observer, config=config).apply()
        self.assertTrue(result["fleet"]["available"])
        self.assertEqual(result["registration_cleanup"], self.report(deferred=True))
        self.assertEqual((client.reads, client.deletes), ([], []))

    def test_the_budget_is_asked_again_before_each_request(self):
        self.ended(NAME, "op-a")
        self.ended(OTHER, "op-b")
        rows = (registration(7, NAME), registration(8, OTHER))
        client = FakeRegistrations(*rows)
        client.on_read = lambda runner_id: self.clock.advance(25)
        config = self.cleanup_config(controller={"pass_deadline_seconds": 30})
        result = self.pass_over(*rows, client=client, config=config)
        # The first re-read left too little time for its delete, and the second registration is not tried.
        self.assertEqual(
            result["registration_cleanup"], self.report(skipped=2, reasons={"deferred": 2}, deferred=True)
        )
        self.assertEqual((client.reads, client.deletes), ([7], []))

    # -- a pass that does not reach the snapshot ----------------------------------
    def test_a_refused_pass_runs_no_cleanup(self):
        self.ended(NAME, "op-a")
        row = registration(7, NAME)
        refusal = ObservationRefusal("FORGEJO_UNREACHABLE", "read failed")
        cases = {
            "the queue read is refused": {"observer": FakeObserver(error=refusal, runners=runners_listing(row))},
            "an owned instance has no record": {"aws": self.listing(instance(operation="unrecorded"))},
        }
        for label, options in cases.items():
            with self.subTest(label):
                client = FakeRegistrations(row)
                result = self.build(registrations=client, runners=runners_listing(row), **options).apply()
                self.assertEqual(result["decision"], "refused")
                self.assertNotIn("registration_cleanup", result)
                self.assertEqual((client.reads, client.deletes), ([], []))

    def test_a_refused_admission_decision_still_runs_the_cleanup(self):
        # The snapshot follows every decision that launches nothing, a refused admission included, and the step
        # follows the snapshot: the cleanup does not depend on admission, and the decision stays the refusal.
        config = self.cleanup_config(budget={"allowance": "0.50"}, controller={"max_instances": 4})
        self.ended(NAME, "op-a")
        self.seed(
            state="running",
            operation_id="live",
            instance_id="i-live",
            reservation=540_000,
            age=self.PAST_THE_GRACE,
        )
        aws = self.listing(instance(instance_id="i-live", operation="live", private_dns_name=private_dns("ip-10-0-0-9")))
        result = self.pass_over(registration(7, NAME), observation=observation_demand(), aws=aws, config=config)
        self.assertEqual(result["decision"], "refused")
        self.assertIn("budget_allowance_exhausted", result["reasons"])
        self.assertEqual(result["registration_cleanup"], self.report(deleted=1))
        self.assertEqual(self.client.deletes, [7])

    def test_a_refused_registration_list_leaves_no_candidate(self):
        self.ended(NAME, "op-a")
        client = FakeRegistrations(registration(7, NAME))
        refusal = ObservationRefusal("FORGEJO_RUNNERS_UNKNOWN_STATUS", "runner 0 status is not recognized")
        observer = FakeObserver(observation_empty(), runners_error=refusal)
        result = self.build(registrations=client, observer=observer).apply()
        self.assertFalse(result["fleet"]["available"])
        self.assertEqual(result["registration_cleanup"], self.report())
        self.assertEqual((client.reads, client.deletes), ([], []))

    # -- plan ------------------------------------------------------------------
    def test_plan_reports_the_candidates_and_never_builds_the_write_client(self):
        self.ended(NAME, "op-a")
        self.ended(OTHER, "op-b")
        rows = (
            registration(9, NAME),
            registration(3, OTHER, ephemeral=False),
            registration(5, "burst-ip-10-9-9-9"),
        )
        with mock.patch("ci_burst.controller.ForgejoRegistrations") as built:
            controller = self.build(runners=runners_listing(*rows), observation=observation_demand())
            result = controller.plan()
        built.assert_not_called()
        self.assertEqual(result["decision"], "would_launch")
        self.assertEqual(
            result["registration_cleanup"],
            {"enabled": True, "cap": 20, "candidates": [9], "skipped": 1, "reasons": {"not_ephemeral": 1}},
        )
        # One read of the list, with the queue's own client; no re-read, no delete, no ledger write.
        self.assertEqual(self.observer.runner_calls, 1)
        self.assertEqual(self.aws.mutations(), [])
        operations = self.reopened().operations()
        self.assertEqual(sorted(operation.id for operation in operations), ["op-a", "op-b"])

    def test_plan_with_an_injected_client_sends_it_nothing(self):
        self.ended(NAME, "op-a")
        row = registration(7, NAME)
        client = FakeRegistrations(row)
        result = self.build(registrations=client, runners=runners_listing(row)).plan()
        self.assertEqual(result["registration_cleanup"]["candidates"], [7])
        self.assertEqual((client.reads, client.deletes), ([], []))

    def test_plan_with_the_cleanup_off_reads_no_registration_list(self):
        self.ended(NAME, "op-a")
        config = load(write_config(self.root))
        controller = self.build(runners=runners_listing(registration(7, NAME)), config=config)
        result = controller.plan()
        self.assertNotIn("registration_cleanup", result)
        self.assertEqual(self.observer.runner_calls, 0)

    def test_plan_keeps_its_decision_when_the_list_read_is_refused(self):
        refusal = ObservationRefusal("FORGEJO_UNREACHABLE", "slow")
        observer = FakeObserver(observation_demand(), runners_error=refusal)
        result = self.build(observer=observer).plan()
        self.assertEqual(result["decision"], "would_launch")
        self.assertEqual(
            result["registration_cleanup"],
            {"enabled": True, "cap": 20, "refusal": {"reason": "FORGEJO_UNREACHABLE", "detail": "slow"}},
        )

    # -- the name is recorded from the provider read ----------------------------
    def test_the_first_listing_with_a_private_dns_name_records_the_runner_name(self):
        aws = self.listing(self.live("op-live", "ip-10-0-0-1"))
        self.pass_over(aws=aws)
        self.assertEqual(self.reopened().operation("op-live").runner_name, NAME)

    def test_a_resource_name_instance_records_its_identifier_as_the_name(self):
        label = "i-0123456789abcdef0"
        aws = self.listing(self.live("op-live", label))
        self.pass_over(aws=aws)
        self.assertEqual(self.reopened().operation("op-live").runner_name, "burst-" + label)

    def test_a_recorded_name_is_not_overwritten_by_a_later_listing(self):
        listed = self.live("op-live", "ip-10-0-0-1")
        aws = self.listing(listed)
        self.pass_over(aws=aws)
        aws.instances_result = [replace(listed, private_dns_name=private_dns("ip-10-0-0-2"))]
        self.pass_over(aws=aws)
        self.assertEqual(self.reopened().operation("op-live").runner_name, NAME)

    def test_a_name_that_was_unusable_at_first_is_recorded_when_a_later_listing_has_one(self):
        listed = self.live("op-live", None)
        aws = self.listing(listed)
        self.pass_over(aws=aws)
        self.assertIsNone(self.reopened().operation("op-live").runner_name)
        aws.instances_result = [replace(listed, private_dns_name=private_dns("ip-10-0-0-1"))]
        self.pass_over(aws=aws)
        self.assertEqual(self.reopened().operation("op-live").runner_name, NAME)

    def test_an_instance_without_a_usable_name_records_none_and_is_never_a_match(self):
        unusable = {
            "an absent name": None,
            "an empty name": "",
            "no ip label": private_dns("localhost"),
            "three octets": private_dns("ip-10-0-0"),
            "an uppercase label": private_dns("IP-10-0-0-1"),
            "a trailing label": private_dns("ip-10-0-0-1-extra"),
        }
        for label, value in unusable.items():
            with self.subTest(label):
                operation_id = "op-" + label.replace(" ", "-")
                listed = self.live(operation_id, None)
                aws = self.listing(replace(listed, private_dns_name=value))
                self.pass_over(registration(7, NAME), aws=aws)
                self.assertIsNone(self.reopened().operation(operation_id).runner_name)
                # The instance ends; with no name recorded it matches nothing, whatever the list holds.
                aws.instances_result = [replace(listed, state="terminated", private_dns_name=value)]
                result = self.pass_over(registration(7, NAME), aws=aws)
                self.assertEqual(result["registration_cleanup"], self.report())
                self.assertNoRequest()

    def test_a_live_worker_without_a_usable_name_blocks_the_deletion_of_an_ended_name(self):
        self.ended(NAME, "op-ended")
        pending = self.live("op-pending", None, state="pending")
        result = self.pass_over(registration(7, NAME), aws=self.listing(pending))
        self.assertEqual(
            result["registration_cleanup"], self.report(skipped=1, reasons={"identity_unknown": 1})
        )
        self.assertNoRequest()

    def test_every_request_of_the_cleanup_carries_the_pass_deadline(self):
        self.ended(NAME, "op-ended")
        self.pass_over(registration(7, NAME), aws=self.listing())
        self.assertEqual((self.client.reads, self.client.deletes), ([7], [7]))
        self.assertEqual(len(self.client.deadlines), 2)
        self.assertEqual(len(set(self.client.deadlines)), 1)
        self.assertIsNotNone(self.client.deadlines[0])

    def test_a_console_hostname_is_never_recorded_and_never_matches(self):
        listed = self.live("op-live", None)
        aws = self.listing(listed)
        aws.consoles["i-op-live"] = "ci-burst: register name burst-ip-10-9-9-9\nhostname ip-10-9-9-9\n"
        row = registration(7, "burst-ip-10-9-9-9")
        self.pass_over(row, aws=aws)
        aws.instances_result = [replace(listed, state="terminated")]
        result = self.pass_over(row, aws=aws)
        operation = self.reopened().operation("op-live")
        self.assertEqual((operation.state, operation.detail), ("terminal", INSTANCE_TERMINATED))
        self.assertIsNone(operation.runner_name)
        self.assertEqual(result["registration_cleanup"], self.report())
        self.assertNoRequest()
        self.assertEqual([call for call in aws.calls if call[0] == "console_output"], [])

    def test_the_registration_list_never_supplies_a_name(self):
        listed = self.live("op-live", None)
        aws = self.listing(listed)
        self.pass_over(registration(7, NAME), aws=aws)
        self.assertIsNone(self.reopened().operation("op-live").runner_name)

    def test_the_name_is_recorded_even_when_the_pass_stops_before_the_decision(self):
        aws = self.listing(self.live("op-live", "ip-10-0-0-1"))
        observer = FakeObserver(error=ObservationRefusal("FORGEJO_UNREACHABLE", "read failed"))
        result = self.build(aws=aws, observer=observer).apply()
        self.assertEqual(result["decision"], "refused")
        self.assertEqual(self.reopened().operation("op-live").runner_name, NAME)

    def test_an_instance_first_listed_as_terminated_records_its_name_and_ends(self):
        self.seed(state="uncertain", operation_id="op-lost", instance_id=None, age=self.PAST_THE_GRACE)
        gone = instance(
            instance_id="i-op-lost",
            operation="op-lost",
            state="terminated",
            private_dns_name=private_dns("ip-10-0-0-1"),
        )
        result = self.pass_over(registration(7, NAME), aws=self.listing(gone))
        operation = self.reopened().operation("op-lost")
        self.assertEqual((operation.state, operation.detail), ("terminal", INSTANCE_TERMINATED))
        self.assertEqual(operation.runner_name, NAME)
        self.assertEqual(result["registration_cleanup"], self.report(deleted=1))

    # -- one worker, from its launch to its cleanup -----------------------------
    def test_a_worker_that_ends_without_a_job_is_cleaned_up_once_the_provider_reports_it_terminated(self):
        listed = self.live("op-live", "ip-10-0-0-1")
        aws = self.listing(listed)
        row = registration(7, NAME)
        # The worker runs and has registered, but has not connected: it looks like a leftover and is not one.
        first = self.pass_over(row, aws=aws)
        self.assertEqual(first["registration_cleanup"], self.report())
        self.assertNoRequest()
        self.assertEqual(self.reopened().operation("op-live").runner_name, NAME)
        # The provider reports the instance terminated; the registration is still offline.
        self.clock.advance(60)
        aws.instances_result = [replace(listed, state="terminated")]
        second = self.pass_over(row, aws=aws)
        self.assertEqual(second["registration_cleanup"], self.report(deleted=1))
        self.assertEqual((self.client.reads, self.client.deletes), ([7], [7]))
        operation = self.reopened().operation("op-live")
        self.assertEqual((operation.state, operation.detail), ("terminal", INSTANCE_TERMINATED))
        # The registration is gone, so the next pass has nothing to do.
        self.clock.advance(60)
        third = self.pass_over(aws=aws)
        self.assertEqual(third["registration_cleanup"], self.report())
        self.assertNoRequest()


if __name__ == "__main__":
    unittest.main()
