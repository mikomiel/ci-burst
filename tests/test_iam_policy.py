"""Contract tests for the shipped IAM policies and the controller's IAM boundary.

The policies are configuration, so these tests read the committed JSON and the
package source. They need no credential and no network. The properties they
guard are the ones a later edit could silently remove:

* no shipped policy grants ``iam:*`` or any IAM action except one
  ``iam:PassRole`` statement for one role, conditioned on
  ``iam:PassedToService = ec2.amazonaws.com``, and none changes or deletes a
  launch template version;
* the scaling policy grants the EC2 calls that the controller makes, and no other;
* it allows the launch request that the controller sends, and each condition of
  that grant refuses a request that the controller never sends;
* the controller package never constructs an IAM client.

Each checker also runs against a synthetic bad policy, so a green result means
the check can fail.
"""

import ast
import copy
import json
import re
import tempfile
import unittest
from fnmatch import fnmatchcase
from pathlib import Path

from support import Clock, FakeAws, FakeObserver, observation_demand, quote, write_config

from ci_burst.config import load as load_config
from ci_burst.controller import Controller
from ci_burst.ledger import Ledger

ROOT = Path(__file__).resolve().parents[1]
POLICY_DIR = ROOT / "deploy" / "iam"
PACKAGE = ROOT / "ci_burst"

FORBIDDEN_EC2 = {
    "ec2:modifylaunchtemplate",
    "ec2:deletelaunchtemplateversions",
}


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def as_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def statements(policy):
    return as_list(policy["Statement"])


def actions(statement):
    return [str(action) for action in as_list(statement.get("Action"))]


def resources(statement):
    return [str(resource) for resource in as_list(statement.get("Resource"))]


def shipped_policies():
    found = sorted(POLICY_DIR.glob("*.json"))
    if not found:
        raise AssertionError("no shipped policy under deploy/iam")
    return found


def iam_authority_problems(policy):
    """Name each IAM action that is not the one allowed PassRole form."""
    problems = []
    pass_role = []
    for statement in statements(policy):
        sid = statement.get("Sid", "<no sid>")
        for action in actions(statement):
            lowered = action.lower()
            if lowered == "*" or lowered.startswith("iam:") and "*" in lowered:
                problems.append(f"{sid}: wildcard {action}")
            elif lowered.startswith("iam:") and lowered != "iam:passrole":
                problems.append(f"{sid}: IAM action {action}")
            elif lowered == "iam:passrole":
                pass_role.append(statement)
            elif lowered in FORBIDDEN_EC2:
                problems.append(f"{sid}: {action}")
    for statement in pass_role:
        sid = statement.get("Sid", "<no sid>")
        role = resources(statement)
        condition = statement.get("Condition", {})
        if statement.get("Effect") != "Allow" or actions(statement) != ["iam:PassRole"]:
            problems.append(f"{sid}: iam:PassRole shares or denies a statement")
        if len(role) != 1 or "*" in role[0] or ":role/" not in role[0]:
            problems.append(f"{sid}: iam:PassRole must name one role ARN")
        if condition != {"StringEquals": {"iam:PassedToService": "ec2.amazonaws.com"}}:
            problems.append(f"{sid}: iam:PassRole needs the ec2.amazonaws.com condition")
    if len(pass_role) > 1:
        problems.append("more than one iam:PassRole statement")
    return problems


def iam_client_calls(source):
    """Line numbers where source builds an IAM client or resource."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        if name not in {"client", "resource", "create_client"}:
            continue
        values = list(node.args[:1]) + [
            keyword.value for keyword in node.keywords if keyword.arg == "service_name"
        ]
        for value in values:
            if isinstance(value, ast.Constant) and str(value.value).lower() == "iam":
                found.append(node.lineno)
    return found


def controller_request():
    """The RunInstances request of one real apply pass under the example names."""
    with tempfile.TemporaryDirectory() as root:
        zones = [{"zone": "eu-central-1a", "subnet_id": "subnet-0123456789abcdef0", "launch_template_version": 3}]
        config = load_config(
            write_config(root, config={"deployment": "example-ci-burst", "aws": {"availability_zones": zones}})
        )
        clock = Clock()
        aws = FakeAws(spot_quote=quote(clock=clock))
        observer = FakeObserver(observation_demand())
        ledger = Ledger(config.state.database, clock=clock)
        Controller(config, observer=observer, aws=aws, ledger=ledger, clock=clock).apply()
        return next(call[1] for call in aws.calls if call[0] == "run_spot")


def authorizations(request):
    """Each (action, resource, context) that EC2 evaluates for one launch.

    A context holds only keys that the Service Authorization Reference lists for
    that action on that resource type, so a condition on another key never matches.
    """
    account = "arn:aws:ec2:eu-central-1:123456789012:"
    template = {"ec2:LaunchTemplate": f"{account}launch-template/{request['LaunchTemplate']['LaunchTemplateId']}"}
    tags = {
        item["ResourceType"]: {f"aws:RequestTag/{tag['Key']}": tag["Value"] for tag in item["Tags"]}
        for item in request.get("TagSpecifications", [])
    }
    market = request.get("InstanceMarketOptions", {}).get("MarketType", "on-demand")
    from_template = "false" if "ImageId" in request else "true"
    image = request.get("ImageId", "ami-0123456789abcdef0")
    return [
        ("ec2:RunInstances", template["ec2:LaunchTemplate"], template),
        ("ec2:RunInstances", f"arn:aws:ec2:eu-central-1::image/{image}",
         template | {"ec2:IsLaunchTemplateResource": from_template}),
        ("ec2:RunInstances", f"{account}subnet/{request['SubnetId']}", template),
        ("ec2:RunInstances", f"{account}security-group/sg-0123456789abcdef0", template),
        ("ec2:RunInstances", f"{account}volume/new", template),
        ("ec2:RunInstances", f"{account}network-interface/new", template),
        ("ec2:RunInstances", f"{account}instance/new",
         template | {"ec2:InstanceMarketType": market} | tags.get("instance", {})),
    ] + [
        ("ec2:CreateTags", f"{account}{kind}/new", {"ec2:CreateAction": "RunInstances"} | values)
        for kind, values in tags.items()
    ]


def refused(policy, evaluated):
    """Name the action and resource type of each evaluation that no statement allows."""
    operators = {"StringEquals": str.__eq__, "ArnEquals": str.__eq__, "Bool": str.__eq__, "StringLike": fnmatchcase}

    def allows(statement, action, resource, context):
        return (
            action in actions(statement)
            and any(fnmatchcase(resource, pattern) for pattern in resources(statement))
            and all(
                key in context and operators[operator](context[key], expected)
                for operator, keys in statement.get("Condition", {}).items()
                for key, expected in keys.items()
            )
        )

    return [
        f"{action} {resource.split(':')[-1].split('/')[0]}"
        for action, resource, context in evaluated
        if not any(allows(statement, action, resource, context) for statement in statements(policy))
    ]


class SharedPolicyTests(unittest.TestCase):
    def test_no_shipped_policy_has_iam_authority_beyond_one_scoped_pass_role(self):
        for path in shipped_policies():
            with self.subTest(policy=path.name):
                self.assertEqual(iam_authority_problems(load(path)), [])

    def test_checker_rejects_iam_authority(self):
        base = {"Statement": []}
        bad_actions = ["iam:*", "iam:CreateRole", "iam:Pass*", "*", "ec2:ModifyLaunchTemplate",
                       "ec2:DeleteLaunchTemplateVersions"]
        for action in bad_actions:
            with self.subTest(action=action):
                policy = copy.deepcopy(base)
                policy["Statement"].append({"Effect": "Allow", "Action": action, "Resource": "*"})
                self.assertTrue(iam_authority_problems(policy))

    def test_pass_role_is_accepted_only_in_its_one_scoped_form(self):
        role = "arn:aws:iam::<account-id>:role/<worker-role>"
        good = {
            "Sid": "PassOnlyTheWorkerRole",
            "Effect": "Allow",
            "Action": "iam:PassRole",
            "Resource": role,
            "Condition": {"StringEquals": {"iam:PassedToService": "ec2.amazonaws.com"}},
        }
        self.assertEqual(iam_authority_problems({"Statement": [good]}), [])
        variants = {
            "no condition": {k: v for k, v in good.items() if k != "Condition"},
            "wrong service": {**good, "Condition": {"StringEquals": {"iam:PassedToService": "ecs.amazonaws.com"}}},
            "wildcard role": {**good, "Resource": "arn:aws:iam::<account-id>:role/*"},
            "star resource": {**good, "Resource": "*"},
            "two roles": {**good, "Resource": [role, role + "-b"]},
            "shared statement": {**good, "Action": ["iam:PassRole", "ec2:DescribeInstances"]},
        }
        for label, statement in variants.items():
            with self.subTest(variant=label):
                self.assertTrue(iam_authority_problems({"Statement": [statement]}))
        with self.subTest(variant="two statements"):
            self.assertTrue(iam_authority_problems({"Statement": [good, copy.deepcopy(good)]}))


class ScalingPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policy = load(POLICY_DIR / "scaling-policy.json")
        cls.request = controller_request()

    def test_it_grants_exactly_the_ec2_calls_of_the_controller(self):
        source = (PACKAGE / "aws.py").read_text(encoding="utf-8")
        methods = set(re.findall(r'(?:"|client\.)((?:describe|get|run|terminate)_[a-z_]+)["(]', source))
        calls = {"ec2:" + method.title().replace("_", "") for method in methods}
        self.assertIn("ec2:RunInstances", calls)
        granted = {action for s in statements(load(POLICY_DIR / "scaling-policy.json")) for action in actions(s)}
        # A launch also creates tags and passes the worker role; neither is a call of its own.
        self.assertEqual(granted, calls | {"ec2:CreateTags", "iam:PassRole"})

    def test_it_reads_console_output_only_of_owned_instances(self):
        statement = next(s for s in statements(self.policy) if "ec2:GetConsoleOutput" in actions(s))
        self.assertEqual(statement.get("Condition"), {"StringEquals": {
            "ec2:ResourceTag/ci-burst:managed": "true",
            "ec2:ResourceTag/ci-burst:deployment": "example-ci-burst",
        }})

    def unsent(self):
        """Evaluations the controller never causes, with the exact refusals each must meet."""
        launched, tagged = "ec2:RunInstances instance", "ec2:CreateTags instance"

        def changed(change):
            request = copy.deepcopy(self.request)
            change(request)
            return authorizations(request)

        def tag(key, value=None):
            def change(request):
                tags = request["TagSpecifications"][0]["Tags"]
                tags[:] = [item for item in tags if item["Key"] != key]
                if value is not None:
                    tags.append({"Key": key, "Value": value})
            return changed(change)

        *_, (action, resource, context) = authorizations(self.request)
        existing = {key: value for key, value in context.items() if key != "ec2:CreateAction"}
        other_template = {"LaunchTemplateId": "lt-0fedcba9876543210", "Version": "1"}
        return {
            "on-demand": (changed(lambda r: r.pop("InstanceMarketOptions")), [launched]),
            "untagged": (changed(lambda r: r.pop("TagSpecifications")), [launched]),
            "not managed": (tag("ci-burst:managed", "false"), [launched, tagged]),
            "another deployment": (tag("ci-burst:deployment", "other"), [launched, tagged]),
            "no operation": (tag("ci-burst:operation"), [launched, tagged]),
            "empty expiry": (tag("ci-burst:expires-at", ""), [launched, tagged]),
            "another image": (
                changed(lambda r: r.update(ImageId="ami-0fedcba9876543210")), ["ec2:RunInstances image"]
            ),
            "another template": (
                changed(lambda r: r.update(LaunchTemplate=other_template)),
                ["ec2:RunInstances " + kind for kind in (
                    "launch-template", "image", "subnet", "security-group", "volume", "network-interface", "instance"
                )],
            ),
            "tags on an existing instance": ([(action, resource, existing)], [tagged]),
        }

    def test_it_allows_the_launch_request_of_the_controller(self):
        self.assertEqual(refused(self.policy, authorizations(self.request)), [])

    def test_it_refuses_each_launch_that_the_controller_never_sends(self):
        for label, (evaluated, refusals) in self.unsent().items():
            with self.subTest(label):
                self.assertEqual(refused(self.policy, evaluated), refusals)

    def test_each_launch_condition_is_needed_for_a_refusal(self):
        cases = self.unsent().values()
        for index, statement in enumerate(statements(self.policy)):
            if actions(statement)[0] not in {"ec2:RunInstances", "ec2:CreateTags"}:
                continue
            for operator, keys in statement["Condition"].items():
                for key in keys:
                    with self.subTest(sid=statement["Sid"], key=key):
                        weaker = copy.deepcopy(self.policy)
                        del weaker["Statement"][index]["Condition"][operator][key]
                        self.assertTrue(any(refused(weaker, evaluated) != refusals for evaluated, refusals in cases))


class ImageBuildPolicyTests(unittest.TestCase):
    READS = {"ec2:DescribeInstances", "ec2:DescribeImages", "ec2:DescribeLaunchTemplateVersions"}

    def test_every_write_is_scoped_to_the_ownership_tag_or_a_named_resource(self):
        for statement in statements(load(POLICY_DIR / "image-build-policy.json")):
            with self.subTest(sid=statement["Sid"]):
                if set(actions(statement)) <= self.READS or statement["Effect"] == "Deny":
                    continue
                keys = {key for test in statement.get("Condition", {}).values() for key in test}
                tagged = any(key.endswith("Tag/ci-burst:image-deployment") for key in keys)
                named = not any(resource == "*" or resource.endswith("/*") for resource in resources(statement))
                self.assertTrue(tagged or named or statement["Sid"] == "UseTheBuilderNetwork")

    def test_new_resources_get_only_the_tag_keys_of_the_script(self):
        # Without this limit a builder could carry the ownership tags of the controller.
        script = (ROOT / "deploy/runner/image/worker_image.py").read_text(encoding="utf-8")
        used = re.findall(r'^(?:OWNER|SOURCE|INPUTS)_TAG = "([^"]+)"', script, re.MULTILINE)
        self.assertEqual(len(used), 3)
        policy = {s["Sid"]: s["Condition"] for s in statements(load(POLICY_DIR / "image-build-policy.json")) if "Condition" in s}
        for sid in ("LaunchOnlyTaggedBuilders", "TagOnlyOnCreation"):
            with self.subTest(sid=sid):
                self.assertCountEqual(policy[sid].get("ForAllValues:StringEquals", {}).get("aws:TagKeys", []), used)

    def test_a_builder_cannot_get_an_instance_profile(self):
        policy = load(POLICY_DIR / "image-build-policy.json")
        deny = next(s for s in statements(policy) if s["Effect"] == "Deny")
        self.assertEqual(deny["Action"], "ec2:RunInstances")
        self.assertEqual(deny["Condition"], {"Null": {"ec2:InstanceProfile": "false"}})
        self.assertNotIn("iam:PassRole", [action for s in statements(policy) for action in actions(s)])


class ControllerHasNoIamClientTests(unittest.TestCase):
    def test_package_constructs_no_iam_client(self):
        sources = sorted(PACKAGE.rglob("*.py"))
        self.assertTrue(sources, "the ci_burst package has no source to scan")
        for path in sources:
            with self.subTest(file=str(path.relative_to(ROOT))):
                self.assertEqual(iam_client_calls(path.read_text(encoding="utf-8")), [])

    def test_the_scan_finds_each_construction_form(self):
        forms = (
            'session.client("iam")',
            "session.client('iam', region_name=r)",
            'session.client(service_name="iam")',
            'boto3.client("IAM")',
            'boto3.resource("iam")',
            'client("iam")',
        )
        for form in forms:
            with self.subTest(form=form):
                self.assertTrue(iam_client_calls(f"x = {form}\n"))
        for fine in ('session.client("ec2")', 'session.client("sts")', '# session.client("iam")'):
            with self.subTest(fine=fine):
                self.assertEqual(iam_client_calls(f"x = 1\n{fine}\n"), [])


if __name__ == "__main__":
    unittest.main()
