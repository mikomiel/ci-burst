#!/usr/bin/env python3
"""Copy one SSM SecureString to another Region and let the same policy read both copies.

    uv run python deploy/runner/copy_parameter.py --from-region eu-central-1 \\
      --to-region eu-north-1 --name /ci-burst/runner/registration-token \\
      --policy-arn arn:aws:iam::123456789012:policy/forgejo-runner-read-token

Without ``--apply`` it only says what it would do. It never prints the value, never
replaces another value in the target Region and removes nothing in the source Region.
A second run changes nothing. docs/region-move.md is the runbook. Run it with your own
administrator identity: the controller and the worker never run this script.
"""

import argparse
import copy
import json
import sys

DEFAULT_KEY = "alias/aws/ssm"
#: IAM keeps at most this many versions of a managed policy.
POLICY_VERSIONS = 5


class CopyError(Exception):
    """A refusal, in words for the operator."""


def read(ssm, region, name):
    """The value of the parameter, or None when the Region has no such parameter."""
    pages = ssm.get_paginator("describe_parameters").paginate(
        ParameterFilters=[{"Key": "Name", "Option": "Equals", "Values": [name]}]
    )
    details = next((parameter for page in pages for parameter in page["Parameters"]), None)
    if details is None:
        return None
    if details["Type"] != "SecureString" or details.get("KeyId") != DEFAULT_KEY:
        raise CopyError(f"{name} in {region} is not a SecureString under {DEFAULT_KEY}: handle it by hand")
    return ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]


def with_target(document, source_arn, target_arn):
    """The policy with the target next to the source, in each statement that allows the source."""
    document = copy.deepcopy(document)
    statements = document["Statement"]
    found = False
    for statement in statements if isinstance(statements, list) else [statements]:
        resources = statement.get("Resource", [])
        resources = resources if isinstance(resources, list) else [resources]
        if statement["Effect"] == "Allow" and source_arn in resources:
            found = True
            if target_arn not in resources:
                statement["Resource"] = [*resources, target_arn]
    if not found:
        raise CopyError(f"no Allow statement of the policy names {source_arn}: edit the policy by hand")
    return document


def run(sts, iam, source, target, args):
    _, partition, _, _, account, _ = sts.get_caller_identity()["Arn"].split(":", 5)
    source_arn, target_arn = (
        f"arn:{partition}:ssm:{region}:{account}:parameter/{args.name.lstrip('/')}"
        for region in (args.from_region, args.to_region)
    )

    # Every check comes before the first change.
    value, present = (read(ssm, region, args.name) for ssm, region in ((source, args.from_region), (target, args.to_region)))
    if value is None:
        raise CopyError(f"{args.from_region} has no parameter {args.name}")
    if present not in (None, value):
        raise CopyError(f"{args.to_region} has another value for {args.name}: decide which one is right")
    policy = iam.get_policy(PolicyArn=args.policy_arn)["Policy"]
    before = policy["DefaultVersionId"]
    document = iam.get_policy_version(PolicyArn=args.policy_arn, VersionId=before)["PolicyVersion"]["Document"]
    wanted = with_target(document, source_arn, target_arn)
    if wanted != document and len(iam.list_policy_versions(PolicyArn=args.policy_arn)["Versions"]) >= POLICY_VERSIONS:
        raise CopyError(f"the policy has {POLICY_VERSIONS} versions already: delete an old one first")

    if present is not None:
        print(f"{args.to_region} has the same value already")
    elif args.apply:
        target.put_parameter(Name=args.name, Value=value, Type="SecureString", Overwrite=False)
        if target.get_parameter(Name=args.name, WithDecryption=True)["Parameter"]["Value"] != value:
            raise CopyError(f"{args.to_region} returned another value after the copy")
        print(f"copied {args.name} to {args.to_region}")
    else:
        print(f"would copy {args.name} to {args.to_region}")

    if wanted == document:
        print(f"policy version {before} allows both copies already")
    elif args.apply:
        after = iam.create_policy_version(
            PolicyArn=args.policy_arn, PolicyDocument=json.dumps(wanted), SetAsDefault=True
        )["PolicyVersion"]["VersionId"]
        print(f"policy version {before} -> {after}. To go back:")
        print(f"aws iam set-default-policy-version --policy-arn {args.policy_arn} --version-id {before}")
    else:
        print(f"would add {target_arn} to the policy")
    return 0


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--from-region", required=True)
    parser.add_argument("--to-region", required=True)
    parser.add_argument("--name", required=True, help="the parameter; it gets the same name in the target Region")
    parser.add_argument("--policy-arn", required=True, help="the managed policy that lets the worker role read it")
    parser.add_argument("--profile", help="your AWS profile")
    parser.add_argument("--apply", action="store_true", help="make the changes; without it the command only reports")
    args = parser.parse_args(argv)
    if args.from_region == args.to_region:
        parser.error("the two Regions are the same")
    return args


def main(argv=None):
    args = parse(argv)
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    session = boto3.Session(profile_name=args.profile)
    regional = [session.client("ssm", region_name=region) for region in (args.from_region, args.to_region)]
    try:
        return run(session.client("sts"), session.client("iam"), *regional, args)
    except CopyError as error:
        print(f"refused: {error}", file=sys.stderr)
    except ClientError as error:
        # Name and code only: a validation message can repeat the value.
        print(f"AWS refused {error.operation_name}: {error.response['Error']['Code']}", file=sys.stderr)
    except BotoCoreError as error:
        print(f"no answer from AWS: {type(error).__name__}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
