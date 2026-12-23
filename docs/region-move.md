# Move the workers to another Region

Spot prices differ between Regions, so a move can pay for itself. Build the new
Region beside the old one, switch with one configuration change, and keep the old
Region until nothing reads from it. The controller works in one Region at a time.

In the commands, `eu-central-1` is the old Region and `eu-north-1` the new one.

## What belongs to one Region

| Item | In the new Region |
| --- | --- |
| Registration token and other SSM parameters | [copy the token](#2-copy-the-token); make a new router configuration, because two routers must not share one tunnel key |
| Worker image | copy it with `aws ec2 copy-image --copy-image-tags`, or build it there. If you use [the image script](warm-image.md), put the tag `ci-burst:image-deployment` on the new snapshots too |
| Launch template | create it; the image, security group and subnet ids are new |
| VPC, subnets, router, security groups | create them ([The optional router](router.md)) |
| IAM roles, users and policies | they are global, but the example policies name one Region in each ARN: add the new Region |
| Spot vCPU quota | check it before the move; a new Region can start with a low one |
| Customer-managed KMS keys | create one, if you use them |

**The usual trap:** the user data of a launch template can name the Region of the
token. The bootstrap of this repository does not: it reads the token in the Region of
the worker. An older or your own bootstrap can. A copied template then still reads the token in the old Region. All looks well
until someone cleans up there. From then on each worker starts, fails to register and
shuts down: you pay for the starts and no job runs.

## 1. Build the new Region

Create the network, the image and the launch template, and add the new Region to the
policies of the scaler, the cleanup identity, the worker role and, if you use it, the
image build. Do not remove the old Region from a policy yet.

## 2. Copy the token

Run this with your own administrator identity, not with an identity of the controller.
Without `--apply` it only reports what it would do:

```sh
uv run python deploy/runner/copy_parameter.py \
  --from-region eu-central-1 --to-region eu-north-1 \
  --name /ci-burst/runner/registration-token \
  --policy-arn arn:aws:iam::123456789012:policy/forgejo-runner-read-token
```

With `--apply` it copies the value and adds the copy to the managed policy, next to
the old one. It never prints the value, and it prints the command that undoes the
policy change. Run it again after an interruption: it does only what is missing. It
refuses when:

- the new Region has another value under that name;
- the parameter in one of the Regions is not a SecureString under the AWS-managed key
  `aws/ssm`;
- the policy does not name the old parameter by its full ARN, or has no free version.

If `aws login` made your credentials, use `uv run --with 'boto3[crt]' python`. Until
you remove the old copy, a [rotation](runner-setup.md#rotation) must change both.

## 3. Make the workers read the new copy

Print how the template version chooses the Region:

```sh
aws ec2 describe-launch-template-versions --region eu-north-1 \
  --launch-template-name <template> --versions <version> \
  --query 'LaunchTemplateVersions[0].LaunchTemplateData.UserData' --output text \
  | base64 -d | grep 'ssm get-parameter'
```

`--region "$REGION"` is the Region of the worker, so nothing is left to do. If the line
names the old Region, change the bootstrap and publish a new template version.
Compressed user data needs `| gunzip` after `base64 -d`.

## 4. Test one worker

Launch one worker from the new template version and let it take a job
([Verify](runner-setup.md#5-verify)). Only this proves the token, the policy and the
network together. The canary of a warm image registers no runner, so it proves none of
them.

## 5. Switch

`apply` refuses with `SCOPE_CHANGED` while an operation in the old Region is open
([ownership scope](state.md#durable-state-and-ownership)), and the cleanup sees only
the Region in its own configuration.

1. Keep a copy of the deployment TOML of each host.
2. [Drain the old scope](deployment.md#drain-the-old-scope), then stop the `apply`
   timer.
3. On each host, change the Region, the template name and version, the zones and the
   subnets in the TOML. Put the allowance back.
4. Run `plan`, start the `apply` timer, and watch the first jobs.

To go back, drain the new Region in the same way and restore the saved files. This works
as long as the old Region is complete.

## 6. Remove the old Region

Wait a few days. Then prove that no worker reads the old token. CloudTrail keeps
the event history of a Region for 90 days:

```sh
aws cloudtrail lookup-events --region eu-central-1 \
  --lookup-attributes AttributeKey=EventName,AttributeValue=GetParameter \
  --start-time "$(date -u -d '2 days ago' +%FT%TZ)" \
  --query "Events[?contains(CloudTrailEvent, 'registration-token')].[EventTime,Username]" --output table
```

The same command for the new Region must show your workers. That proves that the check
can find a read. An event can appear some minutes late. When the old Region shows no
worker, remove in this order:

1. the router, its address, its disk and its peer entry at the other end of the tunnel;
2. launch templates, images and their snapshots;
3. the token, the router configuration parameter, which can hold a private key, and the
   old Region in each policy;
4. subnets, security groups and the VPC.

Removing the router first is safe for the token: the token is in SSM, not on the
router. Without the old router there is no quick way back.
