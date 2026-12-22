"""Contract tests for the shipped IAM policies and the controller's IAM boundary.

The policies are configuration, so these tests read the committed JSON and the
package source. They need no credential and no network. The properties they
guard are the ones a later edit could silently remove:

* no shipped policy grants ``iam:*`` or any IAM action except one
  ``iam:PassRole`` statement for one role, conditioned on
  ``iam:PassedToService = ec2.amazonaws.com``, and none changes or deletes a
  launch template version;
* the scaling policy grants the EC2 calls that the controller makes, and no other;
* the controller package never constructs an IAM client.

Each checker also runs against a synthetic bad policy, so a green result means
the check can fail.
"""

import ast
import copy
import json
import re
import unittest
from pathlib import Path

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
    def test_it_grants_exactly_the_ec2_calls_of_the_controller(self):
        source = (PACKAGE / "aws.py").read_text(encoding="utf-8")
        methods = set(re.findall(r'(?:"|client\.)((?:describe|get|run|terminate)_[a-z_]+)["(]', source))
        calls = {"ec2:" + method.title().replace("_", "") for method in methods}
        self.assertIn("ec2:RunInstances", calls)
        granted = {action for s in statements(load(POLICY_DIR / "scaling-policy.json")) for action in actions(s)}
        # A launch also creates tags and passes the worker role; neither is a call of its own.
        self.assertEqual(granted, calls | {"ec2:CreateTags", "iam:PassRole"})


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
