import json
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from ci_burst.aws import (
    CONNECT_TIMEOUT_SECONDS,
    READ_TIMEOUT_SECONDS,
    Aws,
    _definite_launch_error,
    _instances,
    _spot_quote,
    is_capacity_failure,
)
from ci_burst.config import load
from ci_burst.credit import CreditSpecification, burstable
from ci_burst.errors import DeadlineRefusal, ProviderRefusal

from support import Clock, write_config


def history(price, timestamp, zone="eu-central-1a", instance_type="t4g.small", product="Linux/UNIX"):
    return {
        "InstanceType": instance_type,
        "AvailabilityZone": zone,
        "ProductDescription": product,
        "SpotPrice": price,
        "Timestamp": timestamp,
    }


OBSERVED_AT = 1_800_000_000.0


def sdk_client_error(code):
    """A botocore-shaped ``ClientError`` and the module ``_translate`` probes.

    The suite runs without the SDK installed, so supplying the synthetic
    ``botocore.exceptions`` module is what makes the classification branch under
    test reachable at all.
    """

    class ClientError(Exception):
        response = {"Error": {"Code": code}}

    exceptions = types.ModuleType("botocore.exceptions")
    exceptions.ClientError = ClientError
    exceptions.BotoCoreError = type("BotoCoreError", (Exception,), {})
    botocore_module = types.ModuleType("botocore")
    botocore_module.exceptions = exceptions
    return ClientError, {"botocore": botocore_module, "botocore.exceptions": exceptions}


class SpotQuoteTests(unittest.TestCase):
    def test_newest_datetime_quote_is_selected(self):
        now = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)
        entries = [
            history("0.030000", now - timedelta(minutes=5)),
            history("0.020000", now),
        ]
        quote = _spot_quote(entries, "t4g.small", "eu-central-1a", OBSERVED_AT)
        self.assertEqual(quote.price_micros, 20_000)
        self.assertEqual(quote.timestamp, now.timestamp())
        self.assertEqual(quote.availability_zone, "eu-central-1a")
        # The provider timestamp is the price-change time; the observation is
        # what a freshness bound uses.
        self.assertEqual(quote.observed_at, OBSERVED_AT)
        self.assertNotEqual(quote.timestamp, quote.observed_at)

    def test_quote_outside_the_requested_scope_is_not_used(self):
        now = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)
        self.assertIsNone(_spot_quote([history("0.020000", now, zone="us-east-1a")], "t4g.small", "eu-central-1a", OBSERVED_AT))
        self.assertIsNone(_spot_quote([history("0.020000", now, instance_type="m5.large")], "t4g.small", "eu-central-1a", OBSERVED_AT))
        self.assertIsNone(_spot_quote([history("0.020000", now, product="Windows")], "t4g.small", "eu-central-1a", OBSERVED_AT))

    def test_missing_timestamp_or_price_is_refused(self):
        now = datetime(2026, 11, 9, tzinfo=timezone.utc)
        self.assertIsNone(_spot_quote([history(None, now)], "t4g.small", "eu-central-1a", OBSERVED_AT))
        self.assertIsNone(
            _spot_quote(
                [
                    {
                        "SpotPrice": "0.02",
                        "AvailabilityZone": "eu-central-1a",
                        "InstanceType": "t4g.small",
                        "ProductDescription": "Linux/UNIX",
                    }
                ],
                "t4g.small",
                "eu-central-1a",
                OBSERVED_AT,
            )
        )

    def test_incomplete_response_metadata_is_not_accepted_as_scope(self):
        now = datetime(2026, 11, 9, tzinfo=timezone.utc)
        self.assertIsNone(_spot_quote([{"SpotPrice": "0.02", "Timestamp": now}], "t4g.small", "eu-central-1a", OBSERVED_AT))
        self.assertIsNone(
            _spot_quote(
                [
                    {
                        "SpotPrice": "0.02",
                        "Timestamp": now,
                        "AvailabilityZone": "eu-central-1a",
                        "InstanceType": "t4g.small",
                    }
                ],
                "t4g.small",
                "eu-central-1a",
                OBSERVED_AT,
            )
        )


class ErrorClassificationTests(unittest.TestCase):
    def test_only_known_rejections_are_definite(self):
        for code in ("InvalidParameterValue", "UnauthorizedOperation", "InvalidAMIID.NotFound"):
            self.assertTrue(_definite_launch_error(code), code)
        for code in ("InternalError", "Throttling", "RequestLimitExceeded", "ServiceUnavailable", "Unknown"):
            self.assertFalse(_definite_launch_error(code), code)

    def test_an_account_spot_limit_is_definite_but_not_placement_capacity(self):
        # An exhausted account-wide Spot limit is a pre-flight refusal: nothing
        # was created, so the admission may decide again on the next run. It is
        # not proof that this candidate's zone had no capacity, so it must not
        # advance to another candidate.
        code = "MaxSpotInstanceCountExceeded"
        self.assertTrue(_definite_launch_error(code))
        self.assertFalse(is_capacity_failure(ProviderRefusal("AWS_REFUSED", code)))
        self.assertTrue(is_capacity_failure(ProviderRefusal("AWS_REFUSED", "InsufficientInstanceCapacity")))


class BurstableFamilyTests(unittest.TestCase):
    def test_graviton4_families_are_classified_and_an_unlisted_family_stays_unknown(self):
        self.assertIs(burstable("c8g.xlarge"), False)
        self.assertIs(burstable("r8g.xlarge"), False)
        self.assertIs(burstable("t4g.large"), True)
        self.assertIsNone(burstable("z99.xlarge"))


class InstanceParsingTests(unittest.TestCase):
    def assert_inventory_refused(self, response):
        with self.assertRaises(ProviderRefusal) as raised:
            _instances(response)
        self.assertEqual(raised.exception.reason, "AWS_INVENTORY_INCOMPLETE")
        self.assertTrue(raised.exception.uncertain)

    def test_tags_state_and_launch_time_are_parsed(self):
        response = {
            "Reservations": [
                {
                    "Instances": [
                        {
                            "InstanceId": "i-1",
                            "State": {"Name": "running"},
                            "LaunchTime": datetime(2026, 11, 9, tzinfo=timezone.utc),
                            "Tags": [{"Key": "ci-burst:managed", "Value": "true"}],
                        }
                    ]
                }
            ]
        }
        parsed = _instances(response)
        self.assertEqual(parsed[0].instance_id, "i-1")
        self.assertEqual(parsed[0].state, "running")
        self.assertEqual(parsed[0].tags["ci-burst:managed"], "true")
        self.assertIsNotNone(parsed[0].launch_time)

    def test_instance_type_is_kept_only_when_it_is_a_non_empty_string(self):
        def parsed(**extra):
            entry = {"InstanceId": "i-1", "State": {"Name": "running"}, **extra}
            return _instances({"Reservations": [{"Instances": [entry]}]})[0]

        self.assertEqual(parsed(InstanceType="m8g.xlarge").instance_type, "m8g.xlarge")
        self.assertEqual(parsed(InstanceType="m8g.xlarge").as_dict()["instance_type"], "m8g.xlarge")
        for value in ("", None, 7, ["m8g.xlarge"]):
            with self.subTest(value=value):
                self.assertIsNone(parsed(InstanceType=value).instance_type)
        self.assertIsNone(parsed().instance_type)

    def test_a_valid_multi_reservation_response_is_parsed_unchanged(self):
        response = {
            "Reservations": [
                {"Instances": [{"InstanceId": "i-1", "State": {"Name": "running"}}]},
                {
                    "Instances": [
                        {"InstanceId": "i-2", "State": {"Name": "pending"}},
                        {"InstanceId": "i-3", "State": {"Name": "terminated"}},
                    ]
                },
            ]
        }
        parsed = _instances(response)
        self.assertEqual([item.instance_id for item in parsed], ["i-1", "i-2", "i-3"])
        self.assertEqual([item.state for item in parsed], ["running", "pending", "terminated"])

    def test_an_empty_reservations_list_is_a_complete_empty_inventory(self):
        self.assertEqual(_instances({"Reservations": []}), [])
        self.assertEqual(_instances({"Reservations": [{"Instances": []}]}), [])

    def test_absent_or_non_list_reservations_are_refused(self):
        for response in ({}, {"Reservations": None}, {"Reservations": ""}, {"Reservations": {}}, [], None):
            with self.subTest(response=response):
                self.assert_inventory_refused(response)

    def test_a_reservation_that_is_not_a_mapping_is_refused(self):
        for reservation in ("reservation", ["reservation"], 1, None):
            with self.subTest(reservation=reservation):
                self.assert_inventory_refused({"Reservations": [reservation]})

    def test_absent_or_non_list_instances_are_refused(self):
        for reservation in ({}, {"Instances": None}, {"Instances": {}}, {"Instances": ""}):
            with self.subTest(reservation=reservation):
                self.assert_inventory_refused({"Reservations": [reservation]})

    def test_an_instance_entry_that_is_not_a_mapping_is_refused(self):
        for entry in ("instance", ["instance"], 1, None):
            with self.subTest(entry=entry):
                self.assert_inventory_refused({"Reservations": [{"Instances": [entry]}]})

    def test_an_entry_without_a_usable_instance_id_is_refused(self):
        for entry in ({}, {"InstanceId": ""}, {"InstanceId": None}, {"InstanceId": 42}, {"InstanceId": ["i-1"]}):
            with self.subTest(entry=entry):
                self.assert_inventory_refused({"Reservations": [{"Instances": [entry]}]})


class FakeClient:
    def __init__(self, on_call=None):
        self.calls = []
        self.responses = []
        self.on_call = on_call

    def _respond(self, name, kwargs):
        self.calls.append((name, kwargs))
        if self.on_call is not None:
            self.on_call(name, kwargs)
        return self.responses.pop(0)

    def describe_instances(self, **kwargs):
        return self._respond("describe_instances", kwargs)

    def describe_spot_price_history(self, **kwargs):
        return self._respond("describe_spot_price_history", kwargs)

    def describe_launch_template_versions(self, **kwargs):
        return self._respond("describe_launch_template_versions", kwargs)

    def run_instances(self, **kwargs):
        return self._respond("run_instances", kwargs)

    def get_console_output(self, **kwargs):
        return self._respond("get_console_output", kwargs)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.config = load(write_config(self.root))
        self.client = FakeClient()

    def aws(self, clock=None):
        return Aws(self.config, client=self.client, clock=clock or (lambda: 1_800_000_000.0))

    def test_every_inventory_page_is_consumed(self):
        self.client.responses = [
            {"Reservations": [{"Instances": [{"InstanceId": "i-1", "State": {"Name": "running"}}]}], "NextToken": "page-2"},
            {"Reservations": [{"Instances": [{"InstanceId": "i-2", "State": {"Name": "pending"}}]}]},
        ]
        instances = self.aws().owned_instances("test-deployment")
        self.assertEqual([item.instance_id for item in instances], ["i-1", "i-2"])
        self.assertEqual(self.client.calls[1][1]["NextToken"], "page-2")

    def test_pagination_limit_blocks_the_inventory(self):
        self.client.responses = [
            {"Reservations": [], "NextToken": f"page-{index}"} for index in range(20)
        ]
        with self.assertRaises(ProviderRefusal) as raised:
            self.aws().owned_instances("test-deployment")
        self.assertEqual(raised.exception.reason, "AWS_INVENTORY_INCOMPLETE")

    def test_inventory_stops_before_the_next_page_at_the_deadline(self):
        clock = Clock()
        client = FakeClient(on_call=lambda name, kwargs: clock.advance(10))
        client.responses = [
            {"Reservations": [], "NextToken": "page-2"},
            {"Reservations": []},
        ]
        aws = Aws(self.config, client=client, clock=clock)
        with self.assertRaises(DeadlineRefusal) as raised:
            aws.owned_instances("test-deployment", deadline=clock.now + 5)
        self.assertEqual(raised.exception.reason, "pass_deadline_exceeded")
        self.assertEqual(len(client.calls), 1)

    def test_a_read_without_a_deadline_still_consumes_every_page(self):
        self.client.responses = [
            {"Reservations": [{"Instances": [{"InstanceId": "i-1"}]}], "NextToken": "page-2"},
            {"Reservations": [{"Instances": [{"InstanceId": "i-2"}]}]},
        ]
        instances = self.aws().owned_instances("test-deployment", deadline=None)
        self.assertEqual([item.instance_id for item in instances], ["i-1", "i-2"])
        self.assertEqual(len(self.client.calls), 2)

    def test_console_reads_stop_before_the_next_identifier_at_the_deadline(self):
        clock = Clock()
        client = FakeClient(on_call=lambda name, kwargs: clock.advance(10))
        client.responses = [{"Output": "first"}]
        aws = Aws(self.config, client=client, clock=clock)
        with self.assertRaises(DeadlineRefusal) as raised:
            aws.console_output(["i-1", "i-2"], deadline=clock.now + 5)
        self.assertEqual(raised.exception.reason, "pass_deadline_exceeded")
        self.assertEqual([call[1]["InstanceId"] for call in client.calls], ["i-1"])

    def test_owned_inventory_refuses_a_response_without_reservations(self):
        self.client.responses = [{}]
        with self.assertRaises(ProviderRefusal) as raised:
            self.aws().owned_instances("test-deployment")
        self.assertEqual(raised.exception.reason, "AWS_INVENTORY_INCOMPLETE")
        self.assertTrue(raised.exception.uncertain)
        self.assertEqual([name for name, _ in self.client.calls], ["describe_instances"])

    def test_by_id_inventory_refuses_a_response_without_reservations(self):
        self.client.responses = [{}]
        with self.assertRaises(ProviderRefusal) as raised:
            self.aws().instances(["i-1"])
        self.assertEqual(raised.exception.reason, "AWS_INVENTORY_INCOMPLETE")
        self.assertTrue(raised.exception.uncertain)

    def test_an_empty_reservations_list_is_a_complete_empty_inventory(self):
        self.client.responses = [{"Reservations": []}, {"Reservations": []}]
        self.assertEqual(self.aws().owned_instances("test-deployment"), [])
        self.assertEqual(self.aws().instances(["i-1"]), [])

    def test_template_carries_placement_and_rejects_an_indirect_image(self):
        self.client.responses = [
            {
                "LaunchTemplateVersions": [
                    {
                        "LaunchTemplateId": "lt-1",
                        "VersionNumber": 3,
                        "LaunchTemplateData": {
                            "ImageId": "resolve:ssm:/ci/burst/image",
                            "InstanceType": "t4g.small",
                            "InstanceInitiatedShutdownBehavior": "terminate",
                            "UserData": "AAAA",
                        },
                    }
                ]
            }
        ]
        with self.assertRaises(ProviderRefusal) as raised:
            self.aws().template("runner", 3)
        self.assertEqual(raised.exception.reason, "TEMPLATE_IMAGE_NOT_LITERAL")

        self.client.responses = [
            {
                "LaunchTemplateVersions": [
                    {
                        "LaunchTemplateId": "lt-1",
                        "VersionNumber": 3,
                        "LaunchTemplateData": {
                            "ImageId": "ami-1",
                            "InstanceType": "t4g.small",
                            "InstanceInitiatedShutdownBehavior": "terminate",
                            "UserData": "AAAA",
                            "Placement": {"AvailabilityZone": "eu-central-1a"},
                        },
                    }
                ]
            }
        ]
        template = self.aws().template("runner", 3)
        self.assertEqual(template.placement_zone, "eu-central-1a")
        self.assertTrue(template.has_user_data)

    def test_template_credit_specification_keeps_presence_and_bounded_value(self):
        def response(credit):
            data = {
                "ImageId": "ami-1",
                "InstanceType": "t4g.small",
                "InstanceInitiatedShutdownBehavior": "terminate",
                "UserData": "AAAA",
            }
            if credit is not None:
                data["CreditSpecification"] = credit
            return {
                "LaunchTemplateVersions": [
                    {
                        "LaunchTemplateId": "lt-1",
                        "VersionNumber": 3,
                        "LaunchTemplateData": data,
                    }
                ]
            }

        self.client.responses = [response({"CpuCredits": "standard"})]
        self.assertEqual(
            self.aws().template("runner", 3).credit_specification,
            CreditSpecification(present=True, value="standard"),
        )
        # An unrecognized value is still the template's value. Dropping it here
        # would report the family default as if the template had chosen it.
        self.client.responses = [response({"CpuCredits": "burst"})]
        self.assertEqual(
            self.aws().template("runner", 3).credit_specification,
            CreditSpecification(present=True, value="burst"),
        )
        # Absence is the only state that carries neither presence nor a value.
        self.client.responses = [response(None)]
        self.assertEqual(self.aws().template("runner", 3).credit_specification, CreditSpecification())
        # A present value the adapter cannot represent keeps its presence: it is
        # unknown evidence, never absence and never the family default.
        for invalid in (
            {"CpuCredits": "x" * 40},  # over the display bound
            {"CpuCredits": ""},  # empty
            {"CpuCredits": "\u00e9"},  # non-ASCII
            {"CpuCredits": "stan\ndard"},  # non-printable
            {"CpuCredits": 7},  # not a token
            {},  # a specification with no value at all
        ):
            self.client.responses = [response(invalid)]
            self.assertEqual(
                self.aws().template("runner", 3).credit_specification,
                CreditSpecification(present=True, value=None),
            )

    def test_a_request_never_names_more_identifiers_than_the_provider_accepts(self):
        requests = []

        class Client:
            def describe_instances(self, InstanceIds):
                requests.append(len(InstanceIds))
                return {"Reservations": []}

            def terminate_instances(self, InstanceIds):
                requests.append(len(InstanceIds))
                return {}

        aws = Aws(self.config, client=Client())
        for call in (aws.instances, aws.terminate):
            with self.subTest(call=call.__name__):
                requests.clear()
                call([f"i-{index}" for index in range(1001)])
                self.assertEqual(requests, [1000, 1])

    def test_template_must_terminate_on_shutdown(self):
        self.client.responses = [
            {
                "LaunchTemplateVersions": [
                    {
                        "LaunchTemplateId": "lt-1",
                        "VersionNumber": 3,
                        "LaunchTemplateData": {
                            "ImageId": "ami-1",
                            "InstanceType": "t4g.small",
                            "InstanceInitiatedShutdownBehavior": "stop",
                            "UserData": "AAAA",
                        },
                    }
                ]
            }
        ]
        with self.assertRaises(ProviderRefusal) as raised:
            self.aws().template("runner", 3)
        self.assertEqual(raised.exception.reason, "TEMPLATE_SHUTDOWN_NOT_TERMINATE")

    def test_launch_must_identify_exactly_one_instance(self):
        self.client.responses = [{"Instances": [{"InstanceId": "i-1"}, {"InstanceId": "i-2"}]}]
        with self.assertRaises(ProviderRefusal) as raised:
            self.aws().run_spot({"MinCount": 1, "MaxCount": 1})
        self.assertTrue(raised.exception.uncertain)

    def test_client_is_built_without_sdk_internal_retries(self):
        import sys
        import types
        from unittest import mock

        recorded = {}

        boto3_module = types.ModuleType("boto3")

        class Session:
            def __init__(self, profile_name=None):
                recorded["profile"] = profile_name

            def client(self, service, region_name=None, config=None):
                recorded.update(service=service, region=region_name, config=config)
                return object()

        boto3_module.Session = Session
        config_module = types.ModuleType("botocore.config")

        class Config:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        config_module.Config = Config
        botocore_module = types.ModuleType("botocore")
        botocore_module.config = config_module
        with mock.patch.dict(
            sys.modules, {"boto3": boto3_module, "botocore": botocore_module, "botocore.config": config_module}
        ):
            Aws(self.config)._client()
        self.assertEqual(recorded["config"].kwargs["retries"]["total_max_attempts"], 1)
        self.assertEqual(recorded["config"].kwargs["connect_timeout"], CONNECT_TIMEOUT_SECONDS)
        self.assertEqual(recorded["config"].kwargs["read_timeout"], READ_TIMEOUT_SECONDS)
        self.assertEqual(recorded["service"], "ec2")
        self.assertEqual(recorded["region"], "eu-central-1")

    def test_a_rejected_launch_is_definite_only_for_a_code_that_proves_no_instance(self):
        # SpotMaxPriceTooLow is not definite: AWS documents that the Spot request stays open.
        cases = {
            "InsufficientFreeAddressesInSubnet": False,
            "InstanceLimitExceeded": False,
            "InvalidAMIID.Unavailable": False,
            "InvalidGroup.NotFound": False,
            "InvalidLaunchTemplateId.Malformed": False,
            "InvalidLaunchTemplateId.VersionNotFound": False,
            "InvalidSecurityGroupID.NotFound": False,
            "InvalidSubnetID.Malformed": False,
            "InvalidSubnetID.NotFound": False,
            "InvalidSubnetId.NotFound": False,
            "OptInRequired": False,
            "PendingVerification": False,
            "Unsupported": False,
            "UnsupportedOperation": False,
            "VcpuLimitExceeded": False,
            "SpotMaxPriceTooLow": True,
            "IdempotentParameterMismatch": True,
            "RequestLimitExceeded": True,
            "InternalError": True,
        }
        for code, uncertain in cases.items():
            ClientError, modules = sdk_client_error(code)
            client = mock.Mock()
            client.run_instances.side_effect = ClientError()
            with self.subTest(code=code), mock.patch.dict(sys.modules, modules):
                with self.assertRaises(ProviderRefusal) as raised:
                    Aws(self.config, client=client).run_spot({})
                self.assertEqual(raised.exception.uncertain, uncertain)
                self.assertFalse(is_capacity_failure(raised.exception))

    def test_the_client_token_read_covers_every_page(self):
        def page(instance_id, **more):
            return {"Reservations": [{"Instances": [{"InstanceId": instance_id}]}], **more}

        client = mock.Mock()
        client.describe_instances.side_effect = [page("i-1", NextToken="next"), page("i-2")]
        found = Aws(self.config, client=client).instances_by_token("ci-burst-op")
        self.assertEqual([item.instance_id for item in found], ["i-1", "i-2"])
        filters = [{"Name": "client-token", "Values": ["ci-burst-op"]}]
        self.assertEqual(
            [call.kwargs for call in client.describe_instances.call_args_list],
            [{"Filters": filters}, {"Filters": filters, "NextToken": "next"}],
        )

    def test_open_spot_requests_keeps_what_this_launch_could_have_left(self):
        def moment(value):
            return datetime.fromtimestamp(value, timezone.utc)

        client = mock.Mock()
        client.describe_spot_instance_requests.side_effect = [
            {
                "SpotInstanceRequests": [
                    {"SpotInstanceRequestId": "sir-older", "CreateTime": moment(OBSERVED_AT - 1)},
                    {"SpotInstanceRequestId": "sir-same", "CreateTime": moment(OBSERVED_AT)},
                ],
                "NextToken": "next",
            },
            {"SpotInstanceRequests": [{"SpotInstanceRequestId": "sir-undated"}]},
        ]
        found = Aws(self.config, client=client).open_spot_requests(OBSERVED_AT)
        self.assertEqual(found, ["sir-same", "sir-undated"])
        self.assertEqual(
            client.describe_spot_instance_requests.call_args_list[0].kwargs["Filters"],
            [{"Name": "state", "Values": ["open"]}, {"Name": "type", "Values": ["one-time"]}],
        )

    def test_an_unreadable_spot_request_response_is_not_an_empty_one(self):
        for response in ({}, None, {"SpotInstanceRequests": [None]}, {"SpotInstanceRequests": [{}]}):
            client = mock.Mock()
            client.describe_spot_instance_requests.return_value = response
            with self.subTest(response=response), self.assertRaises(ProviderRefusal) as raised:
                Aws(self.config, client=client).open_spot_requests(0)
            self.assertEqual(raised.exception.reason, "AWS_INVENTORY_INCOMPLETE")

    def test_unclassified_client_exception_is_uncertain(self):
        class RaisingClient:
            def describe_instances(self, **kwargs):
                raise RuntimeError("ResponseParserError")

            def run_instances(self, **kwargs):
                raise RuntimeError("ResponseParserError")

        aws = Aws(self.config, client=RaisingClient())
        for call in (lambda: aws.instances(["i-1"]), lambda: aws.run_spot({"MinCount": 1, "MaxCount": 1})):
            with self.assertRaises(ProviderRefusal) as raised:
                call()
            self.assertTrue(raised.exception.uncertain)
            self.assertEqual(raised.exception.reason, "AWS_UNCERTAIN")

    def test_aged_out_instance_record_is_an_empty_result(self):
        class NotFound(Exception):
            response = {"Error": {"Code": "InvalidInstanceID.NotFound"}}

        class MissingClient:
            def describe_instances(self, **kwargs):
                raise NotFound()

        self.assertEqual(Aws(self.config, client=MissingClient()).instances(["i-old"]), [])

    def test_a_mixed_not_found_batch_is_resolved_per_identifier(self):
        class NotFound(Exception):
            response = {"Error": {"Code": "InvalidInstanceID.NotFound"}}

        class MixedClient:
            """Real EC2 rejects the whole by-ID call when one id is unknown."""

            def __init__(self):
                self.calls = []

            def describe_instances(self, **kwargs):
                identifiers = kwargs.get("InstanceIds") or []
                self.calls.append(list(identifiers))
                if len(identifiers) > 1:
                    raise NotFound()
                if identifiers == ["i-old"]:
                    raise NotFound()
                return {
                    "Reservations": [
                        {"Instances": [{"InstanceId": "i-live", "State": {"Name": "running"}}]}
                    ]
                }

        client = MixedClient()
        instances = Aws(self.config, client=client).instances(["i-old", "i-live"])
        # The live identifier survives beside the aged-out one, and absence was
        # never inferred from the rejected batch.
        self.assertEqual([item.instance_id for item in instances], ["i-live"])
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(client.calls[0], ["i-old", "i-live"])
        self.assertEqual(client.calls[1:], [["i-old"], ["i-live"]])

    def test_a_per_identifier_read_failure_is_uncertain_not_absence(self):
        class NotFound(Exception):
            response = {"Error": {"Code": "InvalidInstanceID.NotFound"}}

        class FailingMemberClient:
            def describe_instances(self, **kwargs):
                identifiers = kwargs.get("InstanceIds") or []
                if len(identifiers) > 1:
                    raise NotFound()
                if identifiers == ["i-old"]:
                    raise NotFound()
                raise RuntimeError("ResponseParserError")

        with self.assertRaises(ProviderRefusal) as raised:
            Aws(self.config, client=FailingMemberClient()).instances(["i-old", "i-live"])
        # A real failure must never be swallowed into an empty list.
        self.assertEqual(raised.exception.reason, "AWS_UNCERTAIN")
        self.assertTrue(raised.exception.uncertain)

    def test_a_definite_launch_rejection_on_a_per_identifier_read_is_uncertain(self):
        class NotFound(Exception):
            response = {"Error": {"Code": "InvalidInstanceID.NotFound"}}

        ClientError, modules = sdk_client_error("UnauthorizedOperation")

        class FailingMemberClient:
            def describe_instances(self, **kwargs):
                identifiers = kwargs.get("InstanceIds") or []
                if len(identifiers) > 1:
                    raise NotFound()
                if identifiers == ["i-old"]:
                    raise NotFound()
                raise ClientError()

        with mock.patch.dict(sys.modules, modules):
            with self.assertRaises(ProviderRefusal) as raised:
                Aws(self.config, client=FailingMemberClient()).instances(["i-old", "i-live"])
        # The code is definite for a launch, but a read failure does not
        # establish that the instance is absent.
        self.assertEqual(raised.exception.reason, "AWS_REFUSED")
        self.assertEqual(raised.exception.detail, "UnauthorizedOperation")
        self.assertTrue(raised.exception.uncertain)

    def test_a_definite_launch_rejection_on_the_batch_read_is_uncertain(self):
        ClientError, modules = sdk_client_error("UnauthorizedOperation")

        class FailingBatchClient:
            def __init__(self):
                self.calls = []

            def describe_instances(self, **kwargs):
                self.calls.append(list(kwargs.get("InstanceIds") or []))
                raise ClientError()

        client = FailingBatchClient()
        with mock.patch.dict(sys.modules, modules):
            with self.assertRaises(ProviderRefusal) as raised:
                Aws(self.config, client=client).instances(["i-1"])
        self.assertEqual(client.calls, [["i-1"]])
        self.assertEqual(raised.exception.reason, "AWS_REFUSED")
        self.assertEqual(raised.exception.detail, "UnauthorizedOperation")
        self.assertTrue(raised.exception.uncertain)

    def test_identity_and_ec2_share_one_session(self):
        import sys
        import types
        from unittest import mock

        sessions = []
        configs = []

        boto3_module = types.ModuleType("boto3")

        class Session:
            def __init__(self, profile_name=None):
                sessions.append(profile_name)

            def client(self, service, region_name=None, config=None):
                configs.append(config)
                if service == "sts":
                    class STS:
                        def get_caller_identity(self):
                            return {"Account": "111122223333"}

                    return STS()
                return object()

        boto3_module.Session = Session
        config_module = types.ModuleType("botocore.config")

        class Config:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        config_module.Config = Config
        botocore_module = types.ModuleType("botocore")
        botocore_module.config = config_module
        with mock.patch.dict(
            sys.modules, {"boto3": boto3_module, "botocore": botocore_module, "botocore.config": config_module}
        ):
            aws = Aws(self.config)
            self.assertEqual(aws.account_id(), "111122223333")
            aws._client()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(len(configs), 2)
        for config in configs:
            self.assertEqual(config.kwargs["connect_timeout"], CONNECT_TIMEOUT_SECONDS)
            self.assertEqual(config.kwargs["read_timeout"], READ_TIMEOUT_SECONDS)

    def test_no_read_is_made_for_an_empty_instance_list(self):
        self.assertEqual(self.aws().instances([]), [])
        self.assertEqual(self.client.calls, [])


class MissingSdkTests(unittest.TestCase):
    """A checkout without the runtime SDK must refuse, not raise an import error."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.config = load(write_config(self.root, config={"aws": {"profile": "ci-burst-check"}}))
        self.missing = {"boto3": None, "botocore": None, "botocore.config": None}

    def config_only_missing(self):
        """The SDK package imports, but its ``config`` module does not."""
        return {"botocore": types.ModuleType("botocore"), "botocore.config": None}

    def test_each_live_entry_path_returns_the_documented_refusal(self):
        for call in (Aws(self.config)._client, Aws(self.config).account_id):
            with self.subTest(entry=call.__name__):
                with mock.patch.dict(sys.modules, self.missing):
                    with self.assertRaises(ProviderRefusal) as raised:
                        call()
                self.assertEqual(raised.exception.reason, "AWS_SDK_UNAVAILABLE")
                self.assertFalse(raised.exception.uncertain)
                self.assertIn("boto3", raised.exception.detail)
                # The diagnostic names the installation requirement only.
                self.assertNotIn("ci-burst-check", raised.exception.detail)

    def test_client_resolves_the_sdk_config_before_the_session(self):
        sessions = []

        class Session:
            def client(self, service, region_name=None, config=None):
                return object()

        def session(aws):
            sessions.append(aws)
            return Session()

        with mock.patch.object(Aws, "_session", session):
            with mock.patch.dict(sys.modules, self.config_only_missing()):
                with self.assertRaises(ProviderRefusal) as raised:
                    Aws(self.config)._client()
        self.assertEqual(raised.exception.reason, "AWS_SDK_UNAVAILABLE")
        self.assertFalse(raised.exception.uncertain)
        # The SDK config is resolved first, so the session guard cannot mask
        # the config guard.
        self.assertEqual(sessions, [])

    def test_account_identity_refuses_when_only_the_sdk_config_is_missing(self):
        class Session:
            def client(self, service, region_name=None, config=None):
                return object()

        with mock.patch.object(Aws, "_session", lambda self: Session()):
            with mock.patch.dict(sys.modules, self.config_only_missing()):
                with self.assertRaises(ProviderRefusal) as raised:
                    Aws(self.config).account_id()
        self.assertEqual(raised.exception.reason, "AWS_SDK_UNAVAILABLE")
        self.assertFalse(raised.exception.uncertain)


SDK_SENTINEL = "sentinel-sdk-message-marker arn:aws:iam::111122223333:role/secret-name"


class SdkFailureTests(unittest.TestCase):
    """Building the session, a client or credentials lets only a refusal leave the adapter (#180)."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.config = load(write_config(self.root, config={"aws": {"profile": "ci-burst-check"}}))

    def sdk(self, *, session_error=None, client_error=None):
        """A fake SDK whose session or client constructor raises; ``botocore.exceptions`` is absent."""
        boto3_module = types.ModuleType("boto3")

        class Session:
            def __init__(self, profile_name=None):
                if session_error is not None:
                    raise session_error

            def client(self, service, region_name=None, config=None):
                if client_error is not None:
                    raise client_error
                raise AssertionError("no client may be built in this test")

        boto3_module.Session = Session
        config_module = types.ModuleType("botocore.config")

        class Config:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        config_module.Config = Config
        botocore_module = types.ModuleType("botocore")
        botocore_module.config = config_module
        return {"boto3": boto3_module, "botocore": botocore_module, "botocore.config": config_module}

    def entries(self, aws):
        return {
            "client": aws._client,
            "account_id": aws.account_id,
            "template": lambda: aws.template("runner", 3),
            "spot_quote": lambda: aws.spot_quote("m7g.xlarge", "eu-central-1a"),
            "owned_instances": lambda: aws.owned_instances("test-deployment"),
            "instances": lambda: aws.instances(["i-1"]),
            "console_output": lambda: aws.console_output(["i-1"]),
            "run_spot": lambda: aws.run_spot({"MinCount": 1, "MaxCount": 1}),
            "terminate": lambda: aws.terminate(["i-1"]),
        }

    def test_an_sdk_error_while_building_the_session_or_a_client_becomes_a_definite_sanitized_refusal(self):
        class ProfileNotFound(Exception):
            pass

        class NoCredentialsError(Exception):
            pass

        class UnknownServiceError(Exception):
            pass

        cases = {
            "session": ({"session_error": ProfileNotFound(SDK_SENTINEL)}, "AWS_CREDENTIALS_UNAVAILABLE"),
            "client": ({"client_error": NoCredentialsError(SDK_SENTINEL)}, "AWS_CREDENTIALS_UNAVAILABLE"),
            "other": ({"client_error": UnknownServiceError(SDK_SENTINEL)}, "AWS_SETUP_FAILED"),
        }
        for where, (failure, reason) in cases.items():
            expected = type(next(iter(failure.values()))).__name__
            for name, call in self.entries(Aws(self.config)).items():
                with self.subTest(where=where, entry=name):
                    with mock.patch.dict(sys.modules, self.sdk(**failure)):
                        with self.assertRaises(ProviderRefusal) as raised:
                            call()
                    refusal = raised.exception
                    self.assertEqual((refusal.reason, refusal.detail), (reason, expected))
                    # No request was sent, so a launch that fails here is definite and releases its slot.
                    self.assertFalse(refusal.uncertain)
                    self.assertIsNone(refusal.__cause__)
                    for text in (str(refusal), repr(refusal), json.dumps(refusal.as_dict())):
                        self.assertNotIn("sentinel-sdk-message-marker", text)
                        self.assertNotIn("111122223333", text)

    def test_a_failure_while_the_sdk_config_or_the_sdk_import_is_built_becomes_a_definite_refusal(self):
        class BrokenConfig(Exception):
            pass

        modules = self.sdk()

        def config(**kwargs):
            raise BrokenConfig(SDK_SENTINEL)

        modules["botocore.config"].Config = config
        for name, call in self.entries(Aws(self.config)).items():
            with self.subTest(source="config", entry=name):
                with mock.patch.dict(sys.modules, modules):
                    with self.assertRaises(ProviderRefusal) as raised:
                        call()
                self.assertEqual((raised.exception.reason, raised.exception.detail), ("AWS_SETUP_FAILED", "BrokenConfig"))
                self.assertFalse(raised.exception.uncertain)
                self.assertNotIn("sentinel-sdk-message-marker", str(raised.exception))
        real_import = __import__

        def broken_import(name, *arguments, **keywords):
            if name == "boto3":
                raise AttributeError(SDK_SENTINEL)
            return real_import(name, *arguments, **keywords)

        with mock.patch.dict(sys.modules, self.sdk()), mock.patch("builtins.__import__", broken_import):
            with self.assertRaises(ProviderRefusal) as raised:
                Aws(self.config)._session()
        self.assertEqual((raised.exception.reason, raised.exception.detail), ("AWS_SETUP_FAILED", "AttributeError"))
        self.assertNotIn("sentinel-sdk-message-marker", str(raised.exception))

    def test_a_setup_failure_that_carries_a_response_reports_only_its_class(self):
        class ClientError(Exception):
            def __init__(self, response):
                super().__init__(SDK_SENTINEL)
                self.response = response

        responses = (
            {"Error": {"Code": SDK_SENTINEL, "Message": SDK_SENTINEL}},
            {"Error": None},
            {"Error": "not a mapping"},
        )
        for response in responses:
            for name, call in self.entries(Aws(self.config)).items():
                with self.subTest(response=response, entry=name):
                    with mock.patch.dict(sys.modules, self.sdk(client_error=ClientError(response))):
                        with self.assertRaises(ProviderRefusal) as raised:
                            call()
                    refusal = raised.exception
                    self.assertEqual((refusal.reason, refusal.detail), ("AWS_SETUP_FAILED", "ClientError"))
                    self.assertNotIn("sentinel-sdk-message-marker", json.dumps(refusal.as_dict()))

    def test_a_refusal_raised_while_building_the_session_passes_unchanged(self):
        original = ProviderRefusal("IMAGE_PROFILE_INVALID", "a synthetic refusal")
        for name, call in self.entries(Aws(self.config)).items():
            with self.subTest(entry=name):
                with mock.patch.dict(sys.modules, self.sdk(session_error=original)):
                    with self.assertRaises(ProviderRefusal) as raised:
                        call()
                self.assertIs(raised.exception, original)

    def test_a_console_read_without_the_sdk_refuses_as_unavailable(self):
        missing = {"boto3": None, "botocore": None, "botocore.config": None}
        with mock.patch.dict(sys.modules, missing):
            with self.assertRaises(ProviderRefusal) as raised:
                Aws(self.config).console_output(["i-1"])
        self.assertEqual(raised.exception.reason, "AWS_SDK_UNAVAILABLE")


class SpotQuotesTests(unittest.TestCase):
    def test_one_paged_request_gives_the_newest_price_of_each_type_and_zone(self):
        now = datetime.fromtimestamp(OBSERVED_AT, timezone.utc)
        client = mock.Mock()
        client.describe_spot_price_history.side_effect = [
            {"SpotPriceHistory": [history("0.030000", now - timedelta(minutes=5))], "NextToken": "more"},
            # The provider also returns the last change before StartTime.
            {"SpotPriceHistory": [
                history("0.020000", now - timedelta(minutes=1)),
                history("0.010000", now - timedelta(hours=8), zone="eu-central-1b", instance_type="m6g.large"),
            ]},
        ]
        with tempfile.TemporaryDirectory() as directory:
            config = load(write_config(directory))
        quotes = Aws(config, client=client, clock=lambda: OBSERVED_AT).spot_quotes(
            ("t4g.small", "m6g.large"), ["eu-central-1a", "eu-central-1b"]
        )
        self.assertEqual(
            [(quote.instance_type, quote.availability_zone, quote.price_micros) for quote in quotes],
            [("t4g.small", "eu-central-1a", 20_000), ("m6g.large", "eu-central-1b", 10_000)],
        )
        first, second = (call.kwargs for call in client.describe_spot_price_history.call_args_list)
        self.assertEqual(first["InstanceTypes"], ["t4g.small", "m6g.large"])
        self.assertEqual(
            first["Filters"], [{"Name": "availability-zone", "Values": ["eu-central-1a", "eu-central-1b"]}]
        )
        self.assertEqual(first["StartTime"], now - timedelta(seconds=config.aws.price_max_age_seconds))
        self.assertEqual(second, first | {"NextToken": "more"})


if __name__ == "__main__":
    unittest.main()
