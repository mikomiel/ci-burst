"""Contract tests for ``deploy/runner/copy_parameter.py`` with in-memory SSM and IAM."""

import contextlib
import importlib.util
import io
import json
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "runner" / "copy_parameter.py"
spec = importlib.util.spec_from_file_location("copy_parameter", SCRIPT)
copy_parameter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(copy_parameter)

NAME = "/ci-burst/runner/registration-token"
VALUE = "synthetic-value"
POLICY = "arn:aws:iam::123456789012:policy/forgejo-runner-read-token"
OLD, NEW = (f"arn:aws:ssm:{region}:123456789012:parameter{NAME}" for region in ("eu-central-1", "eu-north-1"))


class ProviderError(Exception):
    def __init__(self):
        super().__init__(f"Value '{VALUE}' at 'value' failed to satisfy constraint")
        self.operation_name = "PutParameter"
        self.response = {"Error": {"Code": "ValidationException"}}


class FakeSsm:
    def __init__(self, value=None, key="alias/aws/ssm", kind="SecureString"):
        self.value, self.key, self.kind, self.fail = value, key, kind, None

    def get_paginator(self, name):
        assert name == "describe_parameters"
        found = [] if self.value is None else [{"Type": self.kind, "KeyId": self.key}]
        # SSM can answer with an empty page before the page that holds the match.
        return types.SimpleNamespace(paginate=lambda **_: [{"Parameters": []}, {"Parameters": found}])

    def get_parameter(self, Name, WithDecryption):
        assert WithDecryption and Name == NAME and self.value is not None
        return {"Parameter": {"Value": self.value}}

    def put_parameter(self, Name, Value, Type, Overwrite):
        assert (Name, Type, Overwrite) == (NAME, "SecureString", False)
        if self.fail:
            raise self.fail
        self.value = Value


class FakeIam:
    def __init__(self, resource=OLD, versions=1):
        statement = {"Sid": "ReadOneRegistrationToken", "Effect": "Allow", "Action": "ssm:GetParameter", "Resource": resource}
        self.documents = [{"Version": "2012-10-17", "Statement": [statement]}] * versions
        self.fail = None

    @property
    def resource(self):
        return self.documents[-1]["Statement"][0]["Resource"]

    def get_policy(self, PolicyArn):
        return {"Policy": {"DefaultVersionId": f"v{len(self.documents)}"}}

    def get_policy_version(self, PolicyArn, VersionId):
        return {"PolicyVersion": {"Document": self.documents[int(VersionId[1:]) - 1]}}

    def list_policy_versions(self, PolicyArn):
        return {"Versions": self.documents}

    def create_policy_version(self, PolicyArn, PolicyDocument, SetAsDefault):
        assert SetAsDefault
        if self.fail:
            raise self.fail
        self.documents = [*self.documents, json.loads(PolicyDocument)]
        return {"PolicyVersion": {"VersionId": f"v{len(self.documents)}"}}


class CopyParameterTests(unittest.TestCase):
    def setUp(self):
        self.source, self.target, self.iam = FakeSsm(VALUE), FakeSsm(), FakeIam()

    def run_script(self, *options):
        sts = types.SimpleNamespace(get_caller_identity=lambda: {"Arn": "arn:aws:iam::123456789012:user/admin"})
        clients = {
            ("sts", None): sts,
            ("iam", None): self.iam,
            ("ssm", "eu-central-1"): self.source,
            ("ssm", "eu-north-1"): self.target,
        }
        session = types.SimpleNamespace(client=lambda service, region_name=None: clients[service, region_name])
        errors = types.SimpleNamespace(BotoCoreError=ConnectionError, ClientError=ProviderError)
        modules = {
            "boto3": types.SimpleNamespace(Session=lambda profile_name: session),
            "botocore": types.SimpleNamespace(exceptions=errors),
            "botocore.exceptions": errors,
        }
        arguments = ["--from-region", "eu-central-1", "--to-region", "eu-north-1", "--name", NAME, "--policy-arn", POLICY]
        output = io.StringIO()
        with mock.patch.dict(sys.modules, modules), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = copy_parameter.main([*arguments, *options])
        self.assertNotIn(VALUE, output.getvalue())
        return code, output.getvalue()

    def assert_unchanged(self, target=None, versions=1):
        self.assertEqual((self.target.value, len(self.iam.documents)), (target, versions))

    def test_without_apply_it_reports_both_changes_and_makes_none(self):
        code, output = self.run_script()
        self.assertEqual((code, output.count("would ")), (0, 2))
        self.assert_unchanged()

    def test_apply_copies_the_value_and_keeps_the_source_permission(self):
        code, output = self.run_script("--apply")
        self.assertEqual((code, self.target.value, self.source.value), (0, VALUE, VALUE))
        self.assertEqual(self.iam.resource, [OLD, NEW])
        self.assertIn(f"set-default-policy-version --policy-arn {POLICY} --version-id v1", output)

    def test_a_second_run_changes_nothing(self):
        self.run_script("--apply")
        code, output = self.run_script("--apply")
        self.assertEqual((code, output.count("already")), (0, 2))
        self.assert_unchanged(VALUE, versions=2)

    def test_a_run_after_a_failed_policy_change_completes_it(self):
        self.iam.fail = ProviderError()
        self.assertEqual(self.run_script("--apply")[0], 1)
        self.assert_unchanged(VALUE)
        self.iam.fail = None
        self.assertEqual(self.run_script("--apply")[0], 0)
        self.assertEqual(self.iam.resource, [OLD, NEW])

    def test_a_provider_error_is_named_without_its_message(self):
        self.target.fail = ProviderError()
        code, output = self.run_script("--apply")
        self.assertEqual((code, output), (1, "AWS refused PutParameter: ValidationException\n"))
        self.assert_unchanged()

    def test_refusals_come_before_the_first_change(self):
        cases = {
            "another value in the target": {"target": FakeSsm("other")},
            "no source parameter": {"source": FakeSsm()},
            "a customer-managed key": {"source": FakeSsm(VALUE, key="alias/own")},
            "the same value under another key in the target": {"target": FakeSsm(VALUE, key="alias/own")},
            "the same value in clear text in the target": {"target": FakeSsm(VALUE, kind="String")},
            "a policy that does not name the source": {"iam": FakeIam("*")},
            "no free policy version": {"iam": FakeIam(versions=5)},
        }
        for name, parts in cases.items():
            with self.subTest(name):
                self.setUp()
                vars(self).update(parts)
                target, versions = self.target.value, len(self.iam.documents)
                code, output = self.run_script("--apply")
                self.assertEqual(code, 1)
                self.assertTrue(output.startswith("refused: "), output)
                self.assert_unchanged(target, versions)


if __name__ == "__main__":
    unittest.main()
