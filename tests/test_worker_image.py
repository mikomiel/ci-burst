"""Contract tests for ``deploy/runner/image/worker_image.py``.

The EC2 boundary is a fake that keeps instances and images in memory. When the
SDK is installed, every call is also checked against the SDK's own request model.
"""

import contextlib
import fcntl
import gzip
import importlib.util
import io
import json
import random
import shlex
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from support import write_config

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "runner" / "image" / "worker_image.py"
spec = importlib.util.spec_from_file_location("worker_image", SCRIPT)
worker_image = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker_image)

HAS_SDK = importlib.util.find_spec("boto3") is not None
DIGEST = "ab" * 32
OWNER = {"Key": "ci-burst:image-deployment", "Value": "test-deployment"}
WARM_ENV = {
    "WARM_SRC_URL": "https://source.invalid/a.tar.gz?token=synthetic",
    "WARM_SRC_SHA256": DIGEST,
    "WARM_COMMANDS": "first 'quoted'\nsecond",
    "WARM_GATE_COMMAND": "gate",
    "UNRELATED": "not-for-the-builder",
}
WARM_READY = ["WARM ok gate secs=22", f"WARM_SOURCE_SHA256 {DIGEST}", "IMAGE_READY"]


class FakeEc2:
    def __init__(self):
        self.calls = []
        self.versions = {3: "ami-pinned", 4: "ami-next"}
        self.template_data = {}
        self.images = [{"ImageId": "ami-pinned", "RootDeviceName": "/dev/xvda", "Tags": []}]
        self.builders = {}
        self.launched_at = {}
        self.consoles = [WARM_READY]
        self.fail = {}
        self.snapshot_result = "success"

    def __getattr__(self, name):
        if not hasattr(FakeEc2, f"on_{name}"):
            raise AttributeError(name)

        def call(**kwargs):
            self.calls.append((name, kwargs))
            if name in self.fail:
                raise self.fail[name]
            return getattr(self, f"on_{name}")(**kwargs)

        return call

    def names(self):
        return [name for name, _ in self.calls]

    def arguments(self, wanted):
        return next(kwargs for name, kwargs in self.calls if name == wanted)

    def start(self, name, state="running", age=0):
        self.builders[name] = state
        self.launched_at[name] = datetime.now(UTC) - timedelta(seconds=age)

    def instance(self, name):
        # A builder that a test only names is one from long ago.
        launched = self.launched_at.get(name, datetime(2026, 1, 1, tzinfo=UTC))
        return {"InstanceId": name, "State": {"Name": self.builders[name]}, "LaunchTime": launched}

    def get_waiter(self, name):
        waiter = mock.Mock()
        if name in self.fail:
            waiter.wait.side_effect = self.fail[name]
        return waiter

    def on_describe_launch_template_versions(self, LaunchTemplateName, Versions):
        return {
            "LaunchTemplateVersions": [
                {"VersionNumber": number, "LaunchTemplateData": {"ImageId": image, **self.template_data.get(number, {})}}
                for number, image in self.versions.items()
                if str(number) in Versions
            ]
        }

    def on_describe_images(self, ImageIds=None, Owners=None, Filters=None):
        if ImageIds:
            return {"Images": [image for image in self.images if image["ImageId"] in ImageIds]}
        assert Filters == [{"Name": f"tag:{OWNER['Key']}", "Values": [OWNER["Value"]]}]
        return {"Images": [image for image in self.images if OWNER in image["Tags"]]}

    def on_describe_instances(self, Filters=None, InstanceIds=None):
        found = [
            self.instance(name)
            for name, state in self.builders.items()
            if (name in InstanceIds if InstanceIds else state in Filters[1]["Values"])
        ]
        return {"Reservations": [{"Instances": found}]}

    def on_run_instances(self, **kwargs):
        self.start("i-new")
        return {"Instances": [self.instance("i-new")]}

    def on_get_console_output(self, InstanceId, Latest):
        lines = self.consoles.pop(0) if len(self.consoles) > 1 else self.consoles[0]
        return {"Output": "\r\n".join(lines)} if lines else {}

    def on_terminate_instances(self, InstanceIds):
        self.builders.update(dict.fromkeys(InstanceIds, "terminated"))

    def on_create_image(self, Name, TagSpecifications, **kwargs):
        image = {"ImageId": "ami-new", "RootDeviceName": "/dev/xvda", "State": "available"}
        self.images.append({**image, "Name": Name, "CreationDate": "2027", "Tags": TagSpecifications[0]["Tags"]})
        return {"ImageId": "ami-new"}

    def on_create_launch_template_version(self, LaunchTemplateData, **kwargs):
        self.versions[5] = LaunchTemplateData["ImageId"]
        return {"LaunchTemplateVersion": {"VersionNumber": 5}}

    def on_deregister_image(self, ImageId, DeleteAssociatedSnapshots):
        self.images = [image for image in self.images if image["ImageId"] != ImageId]
        return {"DeleteSnapshotResults": [{"SnapshotId": "snap-1", "ReturnCode": self.snapshot_result}]}


@unittest.skipUnless(HAS_SDK, "boto3 is not installed")
class ScriptCase(unittest.TestCase):
    config = None

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = write_config(directory.name, config=self.config)
        self.ec2 = FakeEc2()
        for target in ("time.sleep", "signal.signal"):
            patcher = mock.patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_script(self, *argv, environ=WARM_ENV, errors=None):
        self.out = io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(errors or self.out):
            code = worker_image.main(["--config", str(self.path), *argv], ec2=self.ec2, environ=environ)
        self.assert_calls_fit_the_sdk()
        return code

    def assert_calls_fit_the_sdk(self):
        import boto3
        from botocore.validate import validate_parameters

        client = boto3.client(
            "ec2", region_name="eu-central-1", aws_access_key_id="x", aws_secret_access_key="x"
        )
        for name, kwargs in self.ec2.calls:
            if name == "run_instances":
                kwargs = {**kwargs, "UserData": ""}  # the SDK encodes the bytes before it validates
            model = client.meta.service_model.operation_model(client.meta.method_to_api_mapping[name])
            validate_parameters(kwargs, model.input_shape)


class BuildTests(ScriptCase):
    NETWORK = ("--instance-type", "m9g.xlarge", "--subnet-id", "subnet-1", "--security-group-id", "sg-1")

    def build(self, recipe="warm", *extra, environ=WARM_ENV):
        return self.run_script("build", recipe, *self.NETWORK, *extra, environ=environ)

    def assertFailedClean(self, code):
        self.assertEqual(code, 1, self.out.getvalue())
        self.assertNotIn("create_launch_template_version", self.ec2.names())
        self.assertNotIn("running", self.ec2.builders.values())

    def test_a_ready_builder_becomes_an_unused_version_and_is_terminated(self):
        self.assertEqual(self.build(), 0, self.out.getvalue())
        launch = self.ec2.arguments("run_instances")
        self.assertEqual(launch["ImageId"], "ami-pinned")
        self.assertEqual(launch["InstanceInitiatedShutdownBehavior"], "terminate")
        self.assertTrue(launch["BlockDeviceMappings"][0]["Ebs"]["DeleteOnTermination"])
        self.assertNotIn("IamInstanceProfile", launch)
        for kwargs in (launch, self.ec2.arguments("create_image")):
            for tagged in kwargs["TagSpecifications"]:
                self.assertIn(OWNER, tagged["Tags"])
                self.assertIn({"Key": "warm-source-sha256", "Value": DIGEST}, tagged["Tags"])
                # The controller would count and reap an instance with its own tags.
                self.assertFalse([t for t in tagged["Tags"] if t["Key"] in ("ci-burst:managed", "ci-burst:deployment")])
        version = self.ec2.arguments("create_launch_template_version")
        self.assertEqual((version["SourceVersion"], version["LaunchTemplateData"]), ("3", {"ImageId": "ami-new"}))
        self.assertEqual(self.ec2.builders, {"i-new": "terminated"})
        self.assertIn("workers still use version 3", self.out.getvalue())

    def test_the_user_data_is_the_recipe_with_its_quoted_inputs(self):
        self.build()
        text = gzip.decompress(self.ec2.arguments("run_instances")["UserData"]).decode()
        self.assertTrue(text.startswith("#!/bin/bash\nexport WARM_SRC_URL="))
        self.assertIn("export WARM_COMMANDS='first '\"'\"'quoted'\"'\"'\nsecond'\n", text)
        self.assertNotIn("UNRELATED", text)
        shipped = (SCRIPT.parent / "warm-cache.sh").read_text(encoding="utf-8")
        self.assertTrue(text.endswith(shipped.split("\n", 1)[1]))
        self.assertNotIn("token=synthetic", self.out.getvalue())

    def test_a_marker_with_the_kernel_and_cloud_init_prefix_is_accepted(self):
        self.ec2.consoles = [None, [f"[  279.87] cloud-init[671]: {line}" for line in WARM_READY]]
        self.assertEqual(self.build(), 0, self.out.getvalue())

    def test_a_marker_after_the_login_prompt_or_a_terminal_query_is_accepted(self):
        gate, source, ready = (f"[   46.011205] cloud-init[639]: {line}" for line in WARM_READY)
        self.ec2.consoles = [[f"ip-10-0-0-1 login: {gate}", f"\x1b[6n\x1b[32766;32766H{source}", ready]]
        self.assertEqual(self.build(), 0, self.out.getvalue())

    def test_a_console_without_every_proof_makes_no_image(self):
        framed = [f"  | {line}" for line in WARM_READY]
        cases = {
            "no gate": WARM_READY[1:],
            "another source": [WARM_READY[0], f"WARM_SOURCE_SHA256 {'cd' * 32}", "IMAGE_READY"],
            "framed consumer output": framed,
            "prefixed consumer output": [f"cloud-init[1]: {line}" for line in framed],
            "consumer output with a prefix of its own": [f"  | [ 1.0] cloud-init[1]: {line}" for line in WARM_READY],
            "a failure after the marker": [*WARM_READY, "warm exiting rc=1; no image"],
        }
        for label, console in cases.items():
            with self.subTest(label), mock.patch("time.monotonic", side_effect=[0, *[1e9] * 9]):
                self.ec2 = FakeEc2()
                self.ec2.consoles = [console]
                self.assertFailedClean(self.build())
                self.assertNotIn("create_image", self.ec2.names())

    def test_a_builder_that_ends_early_fails_the_build(self):
        self.ec2.consoles = [["STEP inputs ok"]]
        self.ec2.on_run_instances = lambda **_: self.ec2.builders.update({"i-new": "terminated"}) or {
            "Instances": [{"InstanceId": "i-new"}]
        }
        self.assertFailedClean(self.build())
        self.assertIn("builder is terminated", self.out.getvalue())

    def test_any_failure_leaves_no_builder_and_no_image(self):
        from botocore.exceptions import ClientError

        error = ClientError({"Error": {"Code": "Synthetic", "Message": "refused"}}, "Synthetic")
        for step in ("instance_running", "get_console_output", "create_image", "image_available"):
            with self.subTest(step):
                self.ec2 = FakeEc2()
                self.ec2.fail = {step: error}
                self.assertFailedClean(self.build())
                self.assertEqual("deregister_image" in self.ec2.names(), step == "image_available")
        with self.subTest("an interrupt"):
            self.ec2 = FakeEc2()
            self.ec2.fail = {"image_available": KeyboardInterrupt()}
            with self.assertRaises(KeyboardInterrupt):
                self.build()
            self.assertEqual(self.ec2.builders, {"i-new": "terminated"})
            self.assertIn("deregister_image", self.ec2.names())

    def test_a_builder_that_a_killed_run_left_is_terminated_before_the_launch(self):
        self.ec2.builders = {"i-old": "running"}
        self.assertEqual(self.build(), 0, self.out.getvalue())
        self.assertLess(self.ec2.names().index("terminate_instances"), self.ec2.names().index("run_instances"))
        self.assertEqual(self.ec2.builders["i-old"], "terminated")

    def test_a_builder_at_work_refuses_a_second_build(self):
        short = {**WARM_ENV, "WARM_LIFETIME_SECONDS": "600"}
        # The other run can have the longest lifetime, whatever the run that looks has.
        for state, age, environ in (("pending", 0, WARM_ENV), ("running", 7200, short), ("running", 14300, WARM_ENV)):
            with self.subTest(state=state, age=age):
                self.ec2 = FakeEc2()
                self.ec2.start("i-other", state, age=age)
                self.assertEqual(self.build(environ=environ), 1, self.out.getvalue())
                self.assertIn("builder i-other", self.out.getvalue())
                self.assertIn("wait for that build", self.out.getvalue())
                self.assertEqual(self.ec2.builders, {"i-other": state})
                self.assertFalse({"run_instances", "terminate_instances"} & set(self.ec2.names()))

    def test_a_builder_that_is_stopped_or_past_its_lifetime_is_terminated(self):
        for state, age in (("stopped", 0), ("stopping", 0), ("running", 14401), ("pending", 14401)):
            with self.subTest(state=state, age=age):
                self.ec2 = FakeEc2()
                self.ec2.start("i-old", state, age=age)
                self.assertEqual(self.build(), 0, self.out.getvalue())
                self.assertEqual(self.ec2.arguments("terminate_instances"), {"InstanceIds": ["i-old"]})
                self.assertLess(self.ec2.names().index("terminate_instances"), self.ec2.names().index("run_instances"))

    def test_the_clean_up_ends_only_the_builder_of_this_run(self):
        def console(**_):
            self.ec2.start("i-other")  # another run launched it after this one
            return {"Output": "\r\n".join(WARM_READY)}

        self.ec2.on_get_console_output = console
        self.assertEqual(self.build(), 0, self.out.getvalue())
        self.assertEqual(self.ec2.builders, {"i-new": "terminated", "i-other": "running"})

    def test_of_two_launches_at_once_the_later_one_yields(self):
        cases = {
            "the other is earlier": ("i-zzz", 1, 1),
            "the other is later": ("i-aaa", -1, 0),
            "same time, the other has the smaller id": ("i-aaa", 0, 1),
            "same time, the other has the larger id": ("i-zzz", 0, 0),
        }
        for label, (other, earlier_by, code) in cases.items():

            def run_instances(**_):
                self.ec2.start("i-new")
                self.ec2.start(other)
                self.ec2.launched_at[other] = self.ec2.launched_at["i-new"] - timedelta(seconds=earlier_by)
                return {"Instances": [self.ec2.instance("i-new")]}

            with self.subTest(label):
                self.ec2 = FakeEc2()
                self.ec2.on_run_instances = run_instances
                self.assertEqual(self.build(), code, self.out.getvalue())
                self.assertEqual(self.ec2.builders, {"i-new": "terminated", other: "running"})

    def test_a_missing_or_oversized_input_refuses_before_any_call(self):
        noise = "".join(random.Random(1).choices("abcdefghijklmnopqrstuvwxyz0123456789", k=20000))
        cases = [{**WARM_ENV, name: ""} for name in WARM_ENV if name.startswith("WARM_")]
        for environ in [*cases, {**WARM_ENV, "WARM_COMMANDS": noise}]:
            self.assertEqual(self.build(environ=environ), 1)
        self.assertEqual(self.build("base", environ={}), 1)
        self.assertEqual(self.ec2.calls, [])

    def test_the_base_recipe_needs_its_own_probe_result(self):
        environ = {"RUFF_VERSION": "0.17.4"}
        self.ec2.consoles = [["PROBE end have=33 miss=0", "IMAGE_READY"]]
        self.assertEqual(self.build("base", environ=environ), 1)
        self.assertIn("--base-image", self.out.getvalue())
        self.assertEqual(self.build("base", "--base-image", "ami-pinned", environ=environ), 0, self.out.getvalue())
        self.assertNotIn("warm-source-sha256", str(self.ec2.calls))

    def test_a_429_of_a_proxy_is_asked_for_again(self):
        from botocore.awsrequest import AWSResponse

        answers = [
            (429, b'{"error":"too_many_requests"}'),
            (200, b"<DescribeInstancesResponse><reservationSet/></DescribeInstancesResponse>"),
        ]
        credentials = {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_CONFIG_FILE": "/dev/null"}
        with mock.patch.dict("os.environ", credentials):
            ec2 = worker_image.ec2_client(None, "eu-central-1")

        def send(request, **_):
            status, body = answers.pop(0)
            response = AWSResponse(request.url, status, {}, None)
            response._content = body
            return response

        ec2.meta.events.register("before-send.ec2", send)
        self.assertEqual(ec2.describe_instances()["Reservations"], [])
        self.assertEqual(answers, [])

    def test_only_one_run_holds_the_configuration(self):
        with open(self.path, "rb") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            self.assertEqual(self.build(), 1)
            self.assertEqual(self.run_script("prune", "--apply"), 1)
            self.assertEqual(self.run_script("promote", "4"), 1)
        self.assertEqual(self.ec2.calls, [])

    def test_a_configuration_replaced_after_open_is_not_used(self):
        real_flock = fcntl.flock

        def replace_before_lock(handle, operation):
            replacement = self.path.with_suffix(".next")
            replacement.write_bytes(self.path.read_bytes())
            replacement.replace(self.path)
            real_flock(handle, operation)

        with mock.patch.object(worker_image.fcntl, "flock", replace_before_lock):
            self.assertEqual(self.run_script("prune", "--apply"), 1)
        self.assertIn("replaced while this run opened it", self.out.getvalue())
        self.assertEqual(self.ec2.calls, [])


class RefreshTests(ScriptCase):
    ENV = {**WARM_ENV, "WARM_CANARY_COMMAND": "canary"}
    NETWORK = BuildTests.NETWORK

    def setUp(self):
        super().setUp()
        self.before = self.path.read_bytes()
        image = {"RootDeviceName": "/dev/xvda", "State": "available", "Tags": [OWNER]}
        self.ec2.images = [
            {**image, "ImageId": name, "Name": name, "CreationDate": created}
            for name, created in (("ami-old", "2024"), ("ami-pinned", "2025"), ("ami-next", "2026"))
        ]

    def refresh(self, *extra, environ=ENV):
        return self.run_script("refresh", *self.NETWORK, *extra, environ=environ)

    def launches(self):
        return [kwargs for name, kwargs in self.ec2.calls if name == "run_instances"]

    def test_a_tested_image_is_pinned_and_the_images_from_before_the_build_stay(self):
        self.assertEqual(self.refresh(), 0, self.out.getvalue())
        builder, canary = self.launches()
        self.assertEqual((builder["ImageId"], canary["ImageId"]), ("ami-pinned", "ami-new"))
        script = gzip.decompress(canary["UserData"]).decode()
        self.assertIn("export WARM_COMMANDS=true\nexport WARM_GATE_COMMAND=canary\n", script)
        self.assertEqual(self.ec2.builders, {"i-new": "terminated"})
        self.assertIn(b"# worker_image.py promoted 3 to 5\nlaunch_template_version = 5", self.path.read_bytes())
        self.assertEqual({image["ImageId"] for image in self.ec2.images}, {"ami-pinned", "ami-next", "ami-new"})
        # A caller can work on a copy, so nothing may go after the build started.
        self.assertLess(self.ec2.names().index("deregister_image"), self.ec2.names().index("run_instances"))

        self.ec2.calls.clear()
        presigned_again = {**self.ENV, "WARM_SRC_URL": "https://source.invalid/a.tar.gz?token=other"}
        self.assertEqual(self.refresh(environ=presigned_again), 0, self.out.getvalue())
        self.assertIn("nothing to do", self.out.getvalue())
        self.assertEqual(self.launches(), [])
        for name in ("WARM_SRC_SHA256", "WARM_COMMANDS", "WARM_GATE_COMMAND", "WARM_SRC_STRIP_COMPONENTS"):
            changed = {**self.ENV, name: "other"}
            self.assertNotEqual(worker_image.inputs_digest(changed), worker_image.inputs_digest(self.ENV), name)
        for option in (("--base-image", "ami-next"), ("--volume-gib", "60")):
            self.ec2.calls.clear()
            self.refresh(*option)
            # ami-next is neither pinned nor the newest, and the clean-up must leave it for the build.
            self.assertEqual(self.launches()[0]["ImageId"], "ami-next" if "ami-next" in option else "ami-new")

    def test_a_builder_at_work_refuses_before_an_image_goes(self):
        self.ec2.start("i-other")
        self.assertEqual(self.refresh(), 1, self.out.getvalue())
        self.assertIn("builder i-other", self.out.getvalue())
        self.assertEqual(self.ec2.builders, {"i-other": "running"})
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertFalse({"deregister_image", "run_instances", "terminate_instances"} & set(self.ec2.names()))

    def test_the_builder_of_this_run_does_not_stop_its_canary(self):
        names = iter(["i-new", "i-canary"])

        def run_instances(**_):
            name = next(names)
            self.ec2.start(name)
            return {"Instances": [self.ec2.instance(name)]}

        self.ec2.on_run_instances = run_instances
        # EC2 can show the old state for a while after a termination.
        self.ec2.on_terminate_instances = lambda InstanceIds: None
        self.assertEqual(self.refresh(), 0, self.out.getvalue())
        ended = [kwargs["InstanceIds"] for name, kwargs in self.ec2.calls if name == "terminate_instances"]
        self.assertEqual(ended, [["i-new"], ["i-canary"]])

    def test_a_failed_canary_removes_the_image_and_keeps_the_pin(self):
        self.ec2.consoles = [WARM_READY, ["warm exiting rc=1; no image"]]
        self.assertEqual(self.refresh(), 1)
        self.assertEqual(len(self.launches()), 2)
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual({image["ImageId"] for image in self.ec2.images}, {"ami-pinned", "ami-next"})
        self.assertEqual(self.ec2.builders, {"i-new": "terminated"})

    def test_a_snapshot_that_stays_fails_the_command_and_not_the_refresh(self):
        self.ec2.snapshot_result = "client-error"
        self.assertEqual(self.refresh(), 1)
        self.assertIn(b"launch_template_version = 5", self.path.read_bytes())
        self.assertIn("ami-new", {image["ImageId"] for image in self.ec2.images})

    def test_the_network_comes_from_the_configuration_unless_it_is_named(self):
        self.ec2.template_data = {3: {"SecurityGroupIds": ["sg-template"], "InstanceType": "m7g.xlarge"}}
        self.assertEqual(self.run_script("refresh", "--subnet-id", "subnet-1", environ=self.ENV), 1)
        # The new version of the fake has no security group, so the promotion refuses it.
        self.assertIn("SecurityGroupIds", self.out.getvalue())
        launch = self.launches()[0]
        self.assertEqual((launch["InstanceType"], launch["SecurityGroupIds"]), ("m7g.xlarge", ["sg-template"]))

    def test_an_input_that_cannot_end_in_a_promotion_refuses_before_a_launch(self):
        self.assertEqual(self.refresh(environ=WARM_ENV), 1)
        self.assertIn("WARM_CANARY_COMMAND", self.out.getvalue())
        self.assertEqual(self.run_script("refresh", environ=self.ENV), 1)
        self.assertIn("use the options", self.out.getvalue())
        self.assertEqual(self.refresh("--base-image", "ami-unknown"), 1)
        self.assertIn("ami-unknown does not exist", self.out.getvalue())
        for zone_version in (3, 4):  # 3 repeats the pin, and a promotion refuses that too
            zone = {"zone": "eu-central-1a", "subnet_id": "subnet-0123456789abcdef0"}
            zones = [{**zone, "launch_template_version": zone_version}]
            self.path = write_config(self.path.parent, config={"aws": {"availability_zones": zones}})
            self.assertEqual(self.refresh(), 1)
            self.assertIn("a zone has its own", self.out.getvalue())
        self.assertEqual(self.launches(), [])
        self.assertNotIn("deregister_image", self.ec2.names())

    def test_no_prune_keeps_the_old_images(self):
        old = {"ImageId": "ami-old", "Name": "old", "CreationDate": "2026-01-01", "State": "available", "Tags": [OWNER]}
        for options, kept in (((), False), (("--no-prune",), True)):
            with self.subTest(options):
                self.setUp()
                self.ec2.images += [dict(old), {**old, "ImageId": "ami-newer", "CreationDate": "2026-02-01"}]
                self.assertEqual(self.refresh(*options), 0, self.out.getvalue())
                self.assertEqual("ami-old" in {image["ImageId"] for image in self.ec2.images}, kept)

    def inputs_file(self, content):
        path = self.path.parent / "inputs.json"
        path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
        return str(path)

    def test_the_inputs_file_replaces_the_environment(self):
        values = {
            "WARM_SRC_URL": "https://source.invalid/@scope/a.tar.gz",
            "WARM_SRC_SHA256": DIGEST,
            "WARM_COMMANDS": "from-file",
            "WARM_GATE_COMMAND": "file-gate",
            "WARM_SRC_STRIP_COMPONENTS": "1",
            "WARM_LIFETIME_SECONDS": "900",
            "WARM_CANARY_COMMAND": "file-canary",
        }
        ignored = {**self.ENV, "WARM_SNAPSHOT_SECONDS": "60"}
        self.assertEqual(self.refresh("--inputs", self.inputs_file(values), environ=ignored), 0, self.out.getvalue())
        builder, canary = (gzip.decompress(launch["UserData"]).decode() for launch in self.launches())
        for name in worker_image.RECIPES["warm"][1] + worker_image.RECIPES["warm"][2]:
            self.assertIn(f"export {name}={shlex.quote(values[name])}\n", builder)
        self.assertNotIn("export WARM_SNAPSHOT_SECONDS", builder)
        self.assertIn("export WARM_GATE_COMMAND=file-canary\n", canary)

    def test_a_refused_inputs_file_makes_no_request_and_shows_no_value(self):
        good = {name: value for name, value in self.ENV.items() if name.startswith("WARM_")}
        good["WARM_SRC_URL"] = "https://source.invalid/a.tar.gz"
        repeated = json.dumps(good)[:-1] + ', "WARM_COMMANDS": "SECRET"}'
        url = "WARM_SRC_URL must have no query string and no user information"
        cases = (
            (b"SECRET {", "not a JSON object"),
            (b"\xff", "not a JSON object"),
            ([["WARM_COMMANDS", "SECRET"]], "not a JSON object"),
            ({**good, "AWS_PROFILE": "SECRET"}, "unknown or repeated key: AWS_PROFILE"),
            (repeated.encode(), "unknown or repeated key: WARM_COMMANDS"),
            ({**good, "WARM_LIFETIME_SECONDS": 900}, "not a string: WARM_LIFETIME_SECONDS"),
            ({**good, "WARM_COMMANDS": {"SECRET": "SECRET"}}, "not a string: WARM_COMMANDS"),
            ({**good, "WARM_GATE_COMMAND": None}, "not a string: WARM_GATE_COMMAND"),
            ({**good, "WARM_SRC_URL": "https://source.invalid/a?token=SECRET"}, url),
            ({**good, "WARM_SRC_URL": "https://source.invalid/a?"}, url),
            ({**good, "WARM_SRC_URL": "https://user:SECRET@source.invalid/a"}, url),
            ({**good, "WARM_SRC_URL": "https:////SECRET@source.invalid/a"}, url),
            ({**good, "WARM_LIFETIME_SECONDS": "SECRET"}, "WARM_LIFETIME_SECONDS must be a whole number"),
            ({}, "the inputs file: WARM_CANARY_COMMAND"),
            ({"WARM_CANARY_COMMAND": "SECRET"}, "the inputs file: WARM_SRC_URL"),
        )
        for content, message in cases:
            with self.subTest(message=message, content=content):
                self.assertEqual(self.refresh("--inputs", self.inputs_file(content)), 1, self.out.getvalue())
                self.assertIn(message, self.out.getvalue())
                self.assertNotIn("SECRET", self.out.getvalue())
                self.assertNotIn("source.invalid", self.out.getvalue())
        for path in (str(self.path.parent / "absent.json"), ""):
            with self.subTest(path=path):
                self.assertEqual(self.refresh("--inputs", path), 1, self.out.getvalue())
        self.assertEqual(self.ec2.calls, [])

    def check(self, *extra, environ=ENV):
        """Run ``refresh --check``, which must change nothing; return what it printed on stdout."""
        before, files = self.path.read_bytes(), sorted(self.path.parent.iterdir())
        builders, errors = dict(self.ec2.builders), io.StringIO()
        self.ec2.calls.clear()
        code = self.run_script("refresh", "--check", *self.NETWORK, *extra, environ=environ, errors=errors)
        self.assertEqual(code, 0, errors.getvalue())
        self.assertEqual((self.path.read_bytes(), sorted(self.path.parent.iterdir())), (before, files))
        self.assertEqual(self.ec2.builders, builders)
        self.assertEqual([name for name in self.ec2.names() if not name.startswith("describe_")], [])
        self.assertEqual(self.out.getvalue().count("\n"), 1, self.out.getvalue())
        return json.loads(self.out.getvalue())

    def test_a_check_prints_the_digest_and_the_match_and_changes_nothing(self):
        digest = worker_image.inputs_digest(self.ENV)
        self.ec2.start("i-left", "stopped")  # a build would terminate it
        self.assertEqual(self.check(), {"inputs_sha256": digest, "matches": False})
        self.ec2.images[1]["Tags"] = [OWNER, {"Key": "warm-inputs-sha256", "Value": digest}]
        self.ec2.start("i-other")  # no reason to refuse when nothing is to be built
        self.assertEqual(self.check(), {"inputs_sha256": digest, "matches": True})
        del self.ec2.builders["i-other"]
        for option in (("--base-image", "ami-pinned"), ("--volume-gib", "60")):
            self.assertFalse(self.check(*option)["matches"], option)

    def test_a_check_refuses_what_a_refresh_refuses_before_its_first_change(self):
        def zone_pin():
            zone = {"zone": "eu-central-1a", "subnet_id": "subnet-0123456789abcdef0", "launch_template_version": 4}
            self.path = write_config(self.path.parent, config={"aws": {"availability_zones": [zone]}})

        def lost_previous_version():
            line = b"launch_template_version"
            record = b"# worker_image.py promoted 2 to 3\n" + line
            self.path.write_bytes(self.path.read_bytes().replace(line, record, 1))

        cases = (
            ("builder i-other", lambda: self.ec2.start("i-other"), self.NETWORK, self.ENV),
            ("WARM_CANARY_COMMAND", None, self.NETWORK, WARM_ENV),
            ("WARM_LIFETIME_SECONDS", None, self.NETWORK, {**self.ENV, "WARM_LIFETIME_SECONDS": "long"}),
            ("a zone has its own", zone_pin, self.NETWORK, self.ENV),
            ("use the options", None, (), self.ENV),
            ("ami-unknown does not exist", None, (*self.NETWORK, "--base-image", "ami-unknown"), self.ENV),
            ("version 2 is missing", lost_previous_version, self.NETWORK, self.ENV),
        )
        for message, prepare, options, environ in cases:
            for mode in (("--check",), ()):
                with self.subTest(message=message, mode=mode):
                    self.setUp()
                    if prepare:
                        prepare()
                    before = self.path.read_bytes()
                    self.assertEqual(self.run_script("refresh", *mode, *options, environ=environ), 1)
                    self.assertIn(message, self.out.getvalue())
                    self.assertNotIn("inputs_sha256", self.out.getvalue())
                    self.assertEqual(self.path.read_bytes(), before)
                    self.assertEqual([name for name in self.ec2.names() if not name.startswith("describe_")], [])


class PruneTests(ScriptCase):
    config = {
        "aws": {
            "availability_zones": [
                {"zone": "eu-central-1a", "subnet_id": "subnet-0123456789abcdef0"},
                {"zone": "eu-central-1b", "subnet_id": "subnet-0123456789abcdef1", "launch_template_version": 4},
            ]
        }
    }

    def setUp(self):
        super().setUp()
        self.ec2.versions[2] = "ami-rollback"
        order = ["ami-foreign", "ami-pinned", "ami-next", "ami-rollback", "ami-old", "ami-new1", "ami-new2", "ami-failed"]
        self.ec2.images = [
            {
                "ImageId": name,
                "Name": name,
                "CreationDate": datetime(2026, 12, day).isoformat(),
                "State": "failed" if name == "ami-failed" else "available",
                "Tags": [] if name == "ami-foreign" else [OWNER],
            }
            for day, name in enumerate(order, 1)
        ]

    def left(self):
        return {image["ImageId"] for image in self.ec2.images}

    def test_a_dry_run_lists_and_deletes_nothing(self):
        self.assertEqual(self.run_script("prune", "--keep", "2"), 0, self.out.getvalue())
        self.assertNotIn("deregister_image", self.ec2.names())
        self.assertIn("would delete ami-old", self.out.getvalue())
        self.assertIn("keep ami-next ami-next (pinned)", self.out.getvalue())

    def test_apply_keeps_every_pin_the_newest_and_images_of_others(self):
        self.assertEqual(self.run_script("prune", "--keep", "2", "--pin", "2", "--apply"), 0, self.out.getvalue())
        self.assertEqual(
            self.left(), {"ami-foreign", "ami-pinned", "ami-next", "ami-rollback", "ami-new1", "ami-new2"}
        )
        self.assertTrue(self.ec2.arguments("deregister_image")["DeleteAssociatedSnapshots"])

    def test_an_image_that_is_being_created_is_kept(self):
        next(image for image in self.ec2.images if image["ImageId"] == "ami-old")["State"] = "pending"
        self.assertEqual(self.run_script("prune", "--keep", "1", "--apply"), 0, self.out.getvalue())
        self.assertIn("keep ami-old ami-old (pending)", self.out.getvalue())
        self.assertIn("ami-old", self.left())
        self.assertNotIn("ami-new1", self.left())

    def test_an_unknown_pin_refuses_every_deletion(self):
        cases = {"missing version": {3: "ami-pinned"}, "indirect image": {3: "ami-pinned", 4: "resolve:ssm:x"}}
        for label, versions in cases.items():
            with self.subTest(label):
                self.ec2.versions = versions
                self.assertEqual(self.run_script("prune", "--apply"), 1)
                self.assertIn("version 4", self.out.getvalue())
        self.path.unlink()
        self.assertEqual(self.run_script("prune", "--apply"), 1)
        self.assertNotIn("deregister_image", self.ec2.names())

    def test_a_snapshot_that_stays_is_named_and_fails_the_command(self):
        self.ec2.snapshot_result = "client-error"
        self.assertEqual(self.run_script("prune", "--keep", "2", "--apply"), 1)
        self.assertIn("SNAPSHOTS NOT DELETED: snap-1", self.out.getvalue())

    def test_the_version_before_the_last_promotion_is_kept(self):
        text = self.path.read_text()
        self.path.write_text(text.replace("launch_template_v", "# worker_image.py promoted 2 to 3\nlaunch_template_v", 1))
        self.assertEqual(self.run_script("prune", "--keep", "2", "--apply"), 0, self.out.getvalue())
        self.assertIn("ami-rollback", self.left())


class PromoteTests(ScriptCase):
    PIN = "launch_template_version = 3"

    def setUp(self):
        super().setUp()
        text = self.path.read_text().replace(self.PIN, f"  {self.PIN}  # the worker pin")
        self.path.write_text(f"# kept\r\n{text}", newline="")
        self.path.chmod(0o640)
        self.before = self.path.read_bytes()
        self.ec2.template_data = {number: {"UserData": "c2VjcmV0", "EbsOptimized": True} for number in (3, 4)}
        self.ec2.images = [{"ImageId": "ami-next", "State": "available", "Tags": [OWNER]}]

    def pinned(self, version, previous=None):
        record = f"# worker_image.py promoted {previous} to {version}\n" if previous else ""
        return self.before.replace(f"  {self.PIN}".encode(), f"{record}  launch_template_version = {version}".encode())

    def assertRefused(self, reason, *argv):
        before = self.path.read_bytes()
        self.assertEqual(self.run_script("promote", *argv), 1, self.out.getvalue())
        self.assertIn(reason, self.out.getvalue())
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual([path.name for path in self.path.parent.iterdir()], [self.path.name])

    def test_only_the_pin_changes_and_the_printed_command_goes_back(self):
        link = self.path.with_name("link.toml")
        link.symlink_to(self.path)
        with mock.patch.object(self, "path", link):
            self.assertEqual(self.run_script("promote", "4"), 0, self.out.getvalue())
        self.assertTrue(link.is_symlink())
        self.assertEqual(self.path.read_bytes(), self.pinned(4, previous=3))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        self.assertEqual({p.name for p in self.path.parent.iterdir()}, {self.path.name, link.name})
        self.assertIn("from 3 to 4", self.out.getvalue())
        command = shlex.split(self.out.getvalue().splitlines()[-1])
        self.assertEqual(command[1:], [str(SCRIPT), "--config", str(self.path.resolve()), "promote", "3", "--rollback"])

        # The way back must not depend on AWS or on a working profile.
        self.ec2.calls.clear()
        no_sdk = {"boto3": None, "botocore.exceptions": None}
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.dict(sys.modules, no_sdk):
            self.assertEqual(worker_image.main(command[2:]), 0)
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(self.ec2.calls, [])

    def test_another_difference_is_named_without_its_value(self):
        self.ec2.template_data[4] = {"UserData": "b3RoZXI=", "IamInstanceProfile": {"Name": "other"}}
        self.assertRefused("EbsOptimized, IamInstanceProfile, UserData", "4")
        for value in ("c2VjcmV0", "b3RoZXI="):
            self.assertNotIn(value, self.out.getvalue())

    def test_a_version_without_a_new_image_is_refused(self):
        self.ec2.versions[4] = "ami-pinned"
        self.assertRefused("the same image", "4")
        self.assertRefused("the same image", "3")
        self.assertRefused("version 9 is missing", "9")

    def test_an_image_that_is_not_ready_or_not_ours_is_refused(self):
        other = {**OWNER, "Value": "another-deployment"}
        for change in ({"State": "pending"}, {"Tags": []}, {"Tags": [other]}, {"ImageId": "ami-gone"}):
            with self.subTest(change):
                self.ec2.images = [{"ImageId": "ami-next", "State": "available", "Tags": [OWNER], **change}]
                self.assertRefused("ami-next is not an available image of test-deployment", "4")

    def test_a_zone_with_its_own_pin_is_refused(self):
        for version in (3, 2):
            with self.subTest(version):
                zone = {"zone": "eu-central-1b", "subnet_id": "subnet-0123456789abcdef1"}
                write_config(
                    self.path.parent,
                    config={"aws": {"availability_zones": [{**zone, "launch_template_version": version}]}},
                )
                self.assertRefused("a zone has its own", "4")
        # A zone that already has version 4 would let the promotion pass and then block the way back.
        for version in (2, 3, 4):
            with self.subTest("an inline table", version=version):
                text = self.before.decode().replace(
                    'availability_zone = "eu-central-1a"',
                    'availability_zones = [{zone = "eu-central-1a", subnet_id = "subnet-0123456789abcdef1", '
                    f"launch_template_version = {version}}}]",
                )
                self.path.write_text(text)
                self.assertRefused("a zone has its own", "4")

    def test_a_rollback_accepts_only_what_the_last_promotion_recorded(self):
        self.assertRefused("no promotion", "3", "--rollback")
        self.assertEqual(self.run_script("promote", "4"), 0, self.out.getvalue())
        self.assertRefused("no promotion", "2", "--rollback")
        # Someone moved the pin after the promotion: going back would undo that too.
        self.path.write_bytes(self.path.read_bytes().replace(b"version = 4", b"version = 5"))
        self.assertRefused("no promotion", "3", "--rollback")

    def test_a_record_that_is_not_above_the_pin_is_no_way_back(self):
        self.path.write_bytes(b"# worker_image.py promoted 2 to 3\n" + self.before)
        self.assertRefused("no promotion", "2", "--rollback")

    def test_only_the_last_promotion_can_be_undone(self):
        self.path.write_bytes(self.pinned(3, previous=2))
        self.assertEqual(self.run_script("promote", "4"), 0, self.out.getvalue())
        self.assertEqual(self.path.read_bytes(), self.pinned(4, previous=3))
        self.assertRefused("no promotion", "2", "--rollback")
        self.assertEqual(self.run_script("promote", "3", "--rollback"), 0, self.out.getvalue())
        # prune may have deleted the image of version 2 while version 4 was pinned.
        self.assertRefused("no promotion", "2", "--rollback")

    def test_a_failed_write_keeps_the_pin_and_the_way_back(self):
        self.path.write_bytes(self.pinned(3, previous=2))
        for step in ("os.fchown", "os.replace"):
            with self.subTest(step), mock.patch(step, side_effect=PermissionError("synthetic")):
                self.assertRefused("synthetic", "4")
        self.assertEqual(self.run_script("promote", "2", "--rollback"), 0, self.out.getvalue())
        self.assertEqual(self.path.read_bytes(), self.pinned(2))


if __name__ == "__main__":
    unittest.main()
