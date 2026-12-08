# Deploy ci-burst

This is the end-to-end walkthrough. It sequences the other operator documents
and adds the two pieces they do not cover: the control-plane AWS identities and
the order in which everything is installed. The details stay with their owners:

| Document | Owns |
| --- | --- |
| [runner-setup.md](runner-setup.md) | worker IAM role, registration credential, network placement, launch template, user data |
| [warm-image.md](warm-image.md) | the optional warm-cache layer for the worker image: the automated build, the manual fallback runbook and per-ecosystem examples |
| [container.md](container.md) | image build, host paths, container mounts, credential files, systemd units, the one-off image commands |
| [operations.md](operations.md) | configuration contract, queue contract, cost scope, identities, the image commands and their evidence, rollback, status semantics |
| [pilot-checklist.md](pilot-checklist.md) | the preparation record you fill in, which is not authorization |
| [../SECURITY.md](../SECURITY.md) | the threat model and what ci-burst deliberately does not do |

You are building one control plane and a bounded fleet of workers:

```text
Forgejo queue  ──read──▶  scaler host (apply timer)  ──launch──▶  AWS Spot worker ──register──▶ Forgejo
     ▲                                                   │
     └──────────────── one independent host (reap timer) ┘   expiry cleanup, no launch permission
```

The scaler launches up to `controller.max_instances` workers, each for one job.

Read the whole page before starting. Every step is reversible except the AWS
identities' access keys, which you can deactivate at any time.

## 1. Choose four values

| Value | Meaning | Example |
| --- | --- | --- |
| `OWNER/REPOSITORY` | the one Forgejo repository whose queue is observed | `example-owner/example-repo` |
| `LABEL` | the runner label your worker advertises and the job asks for | `cloud-ci` |
| Region, zone, subnet, security group, instance type(s) | the worker placement | `eu-central-1`, `eu-central-1a`, `subnet-...`, `sg-...`, `c7g.xlarge` |
| `MAX_SPOT_PRICE`, `ALLOWANCE` | the two money limits | `0.1200`, `10.00` |

`LABEL` is the routing contract. A job runs on the worker only when its
`runs-on` matches a label the worker advertises. Use a label the persistent
fleet does not advertise, or accept the overlap explicitly: two runners with
the same label compete for the same jobs, and the burst can take work the warm
fleet would have finished faster.

## 2. Prepare the worker

Follow [runner-setup.md](runner-setup.md) sections 1–4. You create:

- an IAM role and instance profile whose only permission is reading one SSM
  parameter;
- a repository-scoped registration token in an SSM SecureString;
- a network placement that reaches Forgejo, the SSM endpoint and your package
  mirrors;
- a pinned launch template with a literal AMI, an instance type,
  `InstanceInitiatedShutdownBehavior = terminate` and bootstrap user data. An
  optional `aws.instance_types` list may widen the pools; every listed type must
  have the template type's exact vCPU count and memory size and the image's
  architecture.

Two additions this walkthrough needs:

- the bootstrap registers the routing label, the heavy pool's label and the
  image's architecture, for example
  `--labels cloud-ci:host,strong-ci:host,linux-arm64:host`. The part before `:`
  is the label; `host` is the executor. A job with `runs-on: cloud-ci` matches
  the first, and a `runs-on: strong-ci` job matches the second — that is how
  cloud capacity adds to the pool that backs up instead of forming its own
  island. `[worker].labels` below must list the same set.
- record the template id, the numeric version, the subnet and the security
  group. Step 5 uses them.

The repository bootstrap is published as a launch-template version, so a
bootstrap change is never active until the operator publishes it. While
`tests/test_runner_bootstrap.py` declares a pending publication
(`PENDING_TEMPLATE_VERSION` and `PENDING_TEMPLATE_SHA256`), the committed bytes
belong to the next version, not the pinned one: publish that version from the
current one with the new user data
([runner-setup.md § Worker bootstrap](runner-setup.md#worker-bootstrap) has the
command), set `aws.launch_template_version` in the deployment TOML to the
published number, then flip `PUBLISHED_TEMPLATE_VERSION`/`PUBLISHED_TEMPLATE_SHA256`
to the pending pair and clear both pending values in a follow-up change.
`check-prerequisites` reports template drift until the published version and the
TOML agree. The contract test does not fail while the publication is pending: it
compares the committed file with the recorded pending digest, so the pin stays
exact and the drift is reported by the prerequisite check rather than by a red
unit test.

A template that pins its network (`NetworkInterfaces` or a subnet) keeps that
placement and cannot be used with the ordered zone-candidate list in Step 5:
the controller then passes a top-level `SubnetId` and EC2 refuses both. Pin the
network in the template only for the single-zone form. `operations.md` §
"Availability-zone candidates" owns the rule.

A private worker subnet with no NAT device of its own needs the optional in-VPC
router: one instance that is the subnets' default route target and rewrites
their source address. [router.md](router.md) owns what it is, how it is built
and how a candidate is qualified. It is not part of the controller, and it reads
one SSM parameter.

## 3. Create the two control-plane identities

The controller never launches as your human identity. Create two IAM users
with programmatic access and no console access:

| User | Policy | Purpose |
| --- | --- | --- |
| `ci-burst-scaler` | [deploy/iam/scaling-policy.json](../deploy/iam/scaling-policy.json) | reads the queue, launches the one template, reads owned worker consoles, terminates only owned instances |
| `ci-burst-reaper` | [deploy/iam/cleanup-policy.json](../deploy/iam/cleanup-policy.json) | describes and terminates only owned instances; no launch |

Replace the placeholders in both files before attaching them: account id,
Region, launch-template id, subnet id, security-group id and the worker role
name. The policies are deliberately small:

- `RunInstances` names exactly one launch template, the subnets the deployment
  may use — one for the single-zone form, one per zone candidate — and one
  security group. Step 5 owns that rule: a candidate whose subnet is missing
  from the policy is a denied launch, not a fallback. A configured instance type
  is a top-level request field and needs no grant of its own, because the
  policy's condition is on the launch template;
- `TerminateInstances` carries an `ec2:ResourceTag/ci-burst:managed = true`
  condition, so an instance the controller did not tag cannot be terminated;
- `ec2:GetConsoleOutput` is one read grant, on `instance/*`, for the `export`
  command only. The shipped scaler policy is not tag-scoped: the boundary is the
  identity that holds the grant, so keep it on the scaler user and off every
  other identity. (The image-build policy below does tag-scope the same read;
  whether the provider honours a tag condition on this action is not
  established, see that section.) Skip the
  grant if you do not install the export unit; nothing else reads a console;
- the reaper has no `RunInstances` at all, and the scaler cannot create users,
  read other parameters or change IAM.

The deployment identifier is a placeholder in every policy as well: both
termination grants require `ec2:ResourceTag/ci-burst:deployment` to equal the
TOML's `deployment` value. Change them together — changing only the TOML keeps
launch working but denies every later termination.

Create one access key per user. The secret is shown once; write it straight
into the credential file on the host that uses it (Step 4) and never into a
repository, a terminal history, a chat or a ticket. Both keys are long-lived:
rotate them on your own schedule and record the rotation with the deployment.

### Image-build role and source identity (optional)

The optional automated warm-image build, `ci-burst image`, uses its own AWS
identity. The commands exist in source and are opt-in: while `[image]` is absent
or `enabled = false`, every image command loads the configuration and answers
`disabled`, before it opens a state file or a network connection. No live build
has been qualified. The verification gates G1 to G13 of the
`automated-warm-image-build` change are your steps, so create this IAM only when
you intend to run them. They do not all come before enabling. Record G1 to G5, G9,
G10, G12 and G13 first: they need only the IAM and the provider APIs, not an
enabled build, and `[image].enabled` stays false until they are recorded. G6 is
recorded in two parts: `image plan` shows that the token reads the branch and its
protected flag, every basis file and the first chunk of the archive, and a
separate inspection of the archive before the first build shows its layout and what
`export-ignore` drops, which `image plan` does not (it reads one chunk and closes
the stream). G7 and G11 come from the first enabled build, and G8 only after a
timer unit exists and is qualified; this repository ships none today. The
[pilot checklist](pilot-checklist.md#9-automated-warm-image-build-optional) lists
them in that order.
The manual runbook in [warm-image.md](warm-image.md#manual-runbook) stays the
fallback. You apply all of this IAM yourself: the controller creates and changes
none of it and has no IAM client.

The role's permissions are in
[deploy/iam/image-build-policy.json](../deploy/iam/image-build-policy.json).
It is a separate role from the scaler and the reaper. Replace its placeholders
(account id, Region, deployment, build and worker template ids, build subnet and
security group, base image id, bucket and prefix) before attaching it. The
prefix placeholder is the configured prefix with its trailing slash. The policy
has no IAM action at all, no `ec2:ModifyLaunchTemplate`, no
`ec2:DeleteLaunchTemplateVersions`, no `ec2:ModifyImageAttribute` and no
`ssm:*`. It denies `ec2:RunInstances` for an instance with an instance profile
and outside the build launch template. IAM cannot restrict what a launch-template
version contains, so a person still reads and pins every candidate.

The policy lets the role describe security groups (`ec2:DescribeSecurityGroups`).
It sits in the describe-only statement, because a describe action cannot be
limited to one resource. Before a build starts, the controller reads the groups
that the build launch template names. It refuses to start unless the template
names at least one group and no named group has an inbound rule. Apply this
action together with the rest of the policy: a role without it makes `plan` and
every pass that would start a build fail with the provider's refusal, and no
build starts.

The policy conditions `ec2:GetConsoleOutput` on the `ci-burst:image-build` tag
of the instance. This guide does not establish that the provider evaluates a
tag condition for that action, and none of the verification gates G1 to G13 in
the design covers it directly; the nearest is G7 (console blind-probe cause).
Treat it as an evidence gap: check it with the IAM policy simulator or a real
call before enabling. If the condition does not match, the Allow does not apply
and the console read is refused. Before the build deadline each pass then raises
the provider refusal and exits nonzero; the pass that reaches the deadline ends the
build `CONSOLE_BLIND`, which counts as a failure, and names the refusal in
`notes` (`console_read:<reason>`). Watch for builds that fail `CONSOLE_BLIND` with
that note. Do not widen the grant to `instance/*` without the tag to work
around that; record the result and decide with the maintainer.

Images and snapshots may carry the keys `ci-burst:image-build`,
`ci-burst:deployment`, `ci-burst:build-id`, `ci-burst:basis-digest`,
`ci-burst:source-sha`, `ci-burst:script-sha` and `ci-burst:base-image`, and
`ci-burst:expires-at`. Any other tag key on a created image or snapshot is
refused.

A source identity (an IAM user with programmatic access and no console access)
may only assume that role. Its whole policy is:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "AssumeOnlyTheImageBuildRole",
      "Effect": "Allow",
      "Action": "sts:AssumeRole",
      "Resource": "arn:aws:iam::<account-id>:role/<image-build-role>"
    }
  ]
}
```

The role's trust policy names that one principal and requires the external ID:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "TrustOnlyTheSourceIdentity",
      "Effect": "Allow",
      "Principal": {
        "AWS": "arn:aws:iam::<account-id>:user/<image-build-source-user>"
      },
      "Action": "sts:AssumeRole",
      "Condition": {
        "StringEquals": {
          "sts:ExternalId": "<external-id>"
        }
      }
    }
  ]
}
```

Set the role's maximum session duration to 3600 seconds, which is the IAM
minimum. A source-identity condition would be stronger than the external ID, but
whether a shared-config profile alone can supply one is not established, so do
not rely on it. The external ID is a second secret: keep it in the same
credential directory as the source key, never in a repository. The SDK assumes
the role from a profile such as:

```ini
[profile image-build]
role_arn          = arn:aws:iam::<account-id>:role/<image-build-role>
source_profile    = image-build-source
external_id       = <external-id>
duration_seconds  = 3600
role_session_name = ci-burst-image
```

Both profiles live in one directory, the image role profile directory. Step 4
creates it and the image container mounts it read-only; no other unit mounts it.
It holds two standard AWS shared files. `config` holds the `[profile
image-build]` block above. `credentials` holds the source key under the name that
`source_profile` gives, written without the word `profile`:

```ini
[image-build-source]
aws_access_key_id = <from the access key>
aws_secret_access_key = <shown once>
```

`[image].profile` names the role profile (`image-build` here) and must differ from
`aws.profile`: the image path never uses the scaling profile. The controller
accepts it only as an assume-role route that ends in static keys. The role profile
needs `role_arn` and `source_profile`. The `source_profile` chain may span at most
five profiles and must end in a profile that holds both static keys. No profile in
the chain may name `credential_source`, `web_identity_token_file`,
`credential_process`, `login_session` or an `sso_` key. Anything else is refused
as `IMAGE_PROFILE_INVALID`, and a missing profile name as `IMAGE_PROFILE_MISSING`,
before the SDK asks for a credential. The image commands build an EC2 client, an
S3 client and an STS client (for `GetCallerIdentity` alone) and no IAM client. Every pass builds a new SDK session, so a role
that cannot be assumed (an expired source key, a trust policy that denies it)
fails that pass with the provider's error code, not with a stale session.

A pass starts a build only when the assumed session is known to outlive
`[image.source].presign_seconds`, the life of the archive URL it gives the
builder. Otherwise, including when the expiry is unknown, it answers `refused` with `IMAGE_CREDENTIAL_SHORT`, counts no
failure and starts nothing. The default of 1800 seconds fits the 3600-second
session; a value near 3600 does not.

The source key is long-lived. Rotate it on your own schedule, at least every 90
days, and record the date with the deployment. Replace it by replacing the
`credentials` file in the image role profile directory and then deactivating the
old key; the next pass builds a new session from the new file. If you change the
external ID, change the role's trust policy and the `config` file in the same
step.

## 4. Prepare the two hosts

Each host needs rootful podman with `catatonit`, systemd, and the image built
from this repository. The scaler also needs the state directory and the Forgejo
token; the reaper needs neither. Use two hosts: a hung apply timer must not stop
expiry cleanup.

On both hosts:

```sh
git clone https://github.com/<owner>/ci-burst.git /opt/ci-burst-src
cd /opt/ci-burst-src
podman build --network=host --tag localhost/ci-burst:latest .
```

Then follow [container.md](container.md) § "Prepare the host paths". On the
scaler:

```sh
install -d -o root -g root -m 0755 /etc/ci-burst
install -o root -g root -m 0644 deployment.toml /etc/ci-burst/deployment.toml
install -d -o 10001 -g 10001 -m 0700 /var/lib/ci-burst
install -d -o root -g 10001 -m 0750 /etc/ci-burst/aws-scaling
install -o root -g 10001 -m 0640 scaling-credentials /etc/ci-burst/aws-scaling/credentials
install -o root -g root -m 0600 forgejo.env /etc/ci-burst/forgejo.env
```

On the reaper host use the same commands without the state directory, the token
file and the scaling directory, and install the reaper key as
`/etc/ci-burst/aws-cleanup/credentials`.

The credential files are standard AWS shared-credentials files:

```ini
[default]
aws_access_key_id = <from the access key>
aws_secret_access_key = <shown once>
```

The container reads them from the mounted directory. Do not copy the scaler
file to the reaper host: cleanup would inherit launch permission, and a broken
scaler identity would take cleanup with it.

### The Forgejo read token

The scaler reads the repository's runner-job list. That endpoint admits only
the repository owner or a site administrator: an account that can read the
repository but is neither is refused with `403 user should be the owner of the
repo`. Create an owner-scoped access token with `read:repository` (Forgejo calls
it `repo` in the UI) and put it in `/etc/ci-burst/forgejo.env`:

```sh
CI_BURST_FORGEJO_TOKEN=<token>
```

For this read token the env-file is the provisioning contract: Podman loads the
file into the container environment, and ci-burst reads the variable named by
`forgejo.token_env` (`CI_BURST_FORGEJO_TOKEN` here). How the file is produced is
the operator's choice — written by hand, rendered by configuration management,
or fetched from a secret manager. ci-burst integrates with no secret manager
and does not require one.

The env-file is visible in `podman inspect`; treat inspect access on the scaler
as token access, keep the file mode `0600`, and rotate the token if that access
changes hands. See [container.md](container.md) § "Forgejo token".

### The registration cleanup token (optional)

Skip this subsection unless you want `apply` to delete the Forgejo registration
that a worker leaves behind. Forgejo 17.0.1 removes an ephemeral runner only
after it has run a job, so a worker that ends its claim window without one
leaves an `offline` registration for good. The runner list then grows without
bound, and an alert on offline runners stays true whatever the fleet does. The
cleanup is off until `[registration_cleanup]` names a token variable
([the table](#the-registration_cleanup-table-optional)). With the table absent,
`apply` behaves as before: it sends no request for the cleanup and builds no
client for it.

The read token cannot delete a runner, and ci-burst never widens it: the cleanup
has a credential of its own. Forgejo has no runner-only scope. `DELETE
/api/v1/repos/{owner}/{repo}/actions/runners/{id}` needs a token with
`write:repository` whose owner is an administrator of the repository. A token
limited to "Specific repositories" cannot do administrative operations, so it
cannot delete a runner. The least scope that works is:

1. a dedicated Forgejo user that administers the one CI repository and no other
   repository or organization;
2. an access token of that user with `write:repository` and no other scope, not
   limited to specific repositories.

Whoever holds this token can delete any runner of that repository, persistent
ones included, and can change the repository's settings. It reaches no other
repository, because the user administers only this one. The code does not narrow
what a stolen token can do. It narrows what the controller does with it: it
deletes only a registration that is ephemeral, offline and named exactly as the
ledger recorded for a worker that the provider reported `terminated`, at most
`cap` of them per pass, and it uses the token for nothing but one re-read and one
delete by identifier. The queue read and the registration snapshot keep the read
token.

Put the token in a variable of its own in the env-file that the `apply` unit
loads, beside the read token's variable:

```sh
CI_BURST_FORGEJO_CLEANUP_TOKEN=<token>
```

The name is an example. It is the value of `registration_cleanup.token_env`, and
it must differ from `forgejo.token_env` and from `[image.source].token_env`: the
loader refuses the file as `CONFIG_INVALID` otherwise. The shipped unit loads one
env-file, so the variable lives in `/etc/ci-burst/forgejo.env`. Keep that file
mode `0600` and out of the repository, as for the read token. It is visible in
`podman inspect`, so with the cleanup on, inspect access on the scaler is write
access to the repository's runner list and settings. The refresh smoke run loads
the same file, and its command (`plan` or `reap`) never reads the cleanup
variable. The image commands load `forgejo-image.env` and never see it. See
[container.md](container.md#forgejo-token).

Rotate it like the read token, with no source change and no restart. Create a new
token for the dedicated user, replace the line in the env-file, and revoke the old
token after the next `apply` run: each run is a new container and reads the file
fresh. A revoked or expired token never refuses a pass. The re-read or the
delete answers `401` or `403`, the result counts it as `failed` with the reason
`http_401` or `http_403`, and nothing is retried in that pass. A variable that is absent,
empty or malformed is a skip with the reason `token_missing` or `token_invalid`.
Either way the decision, the exit code and admission stay what they were.
Record the rotation date in your own deployment records.

To remove it, delete the `[registration_cleanup]` table from the TOML on the
scaler, delete the variable from the env-file, revoke the token and remove the
dedicated user. `apply` then behaves as before the cleanup existed. A registration
that was already deleted cannot be restored; it was an unusable leftover. The
ledger keeps its `runner_name` column and leaves it unused. § Registration
cleanup in [operations.md](operations.md#registration-cleanup) owns the rules, the
result and the reason codes.

### The image build paths (optional)

Skip this subsection and the next two unless you will run `ci-burst image`. No
unit or timer runs the image commands: you run them as one-off containers on the
scaler host, and nothing here changes the apply, reap or export units. The reaper
host takes none of it. [container.md](container.md#run-the-image-commands) owns
the container lines and the mount of each command. These paths are new, and the
names are examples that Step 5 repeats in the TOML:

| Path | Purpose |
| --- | --- |
| `/var/lib/ci-burst-warm-image` | the image state directory: the image state file, its lock, the event file, the metrics textfile and the counters |
| `/etc/ci-burst/aws-image` | the image role profile directory: the `config` and `credentials` files of the section above |
| `/etc/ci-burst/forgejo-image.env` | the image token, as a podman env-file |
| `/etc/ci-burst-deployment` | the dedicated TOML directory: the build line mounts it read-only and `promote --write` writes in it |

```sh
install -d -o 10001 -g 10001 -m 0700 /var/lib/ci-burst-warm-image
install -d -o root -g 10001 -m 0750 /etc/ci-burst/aws-image
install -o root -g 10001 -m 0640 image-config /etc/ci-burst/aws-image/config
install -o root -g 10001 -m 0640 image-source-credentials /etc/ci-burst/aws-image/credentials
install -o root -g root -m 0600 forgejo-image.env /etc/ci-burst/forgejo-image.env
```

`image-config` holds the `[profile image-build]` block and `image-source-credentials`
holds the source key, both from the section above. The image state directory must
differ from the scaling ledger's directory (the parent of `[state] database`) and
lie neither inside it nor around it, so the image container never sees the ledger;
the loader refuses anything else as `CONFIG_INVALID`.

### The image token

The image path reads the repository source with its own token and never with the
token of `apply`: `[image.source].token_env` must name a different variable from
`forgejo.token_env`, and the loader refuses the file otherwise. Create a read-only
access token for it, ideally of a dedicated account that is a read-only
collaborator of the repository, and put it in its own env-file:

```sh
CI_BURST_FORGEJO_IMAGE_TOKEN=<token>
```

The variable name is the value of `[image.source].token_env`; the name above is an
example. The image commands read the branch, which must be protected, the basis
files at its head and the source archive. A `401` or `403` on any of them is
`IMAGE_SOURCE_FORBIDDEN`. ci-burst reads no scope from the token and this guide
names none for it: record the scope the token was created with, and the account
that owns it, in your own deployment records, as the
[pilot checklist](pilot-checklist.md#9-automated-warm-image-build-optional) asks.
The first live read is yours to qualify: `image plan` with `enabled = true` reads
the branch, every basis file and the first chunk of the archive. Treat the file
like `forgejo.env`: mode `0600`, visible in `podman inspect`, rotated on your own
schedule.

### The dedicated TOML directory

`image promote --write` edits one line of the deployment TOML and writes beside
it: a backup named `<file>.bak.<UTC stamp>`, the lock file `<file>.lock` and the
temporary file `<file>.promote-tmp`. Its container mounts the directory of the
file writable, so that directory must hold only the TOML, its `.bak.*` backups,
its lock file and its promote temporary file. Any other entry, a subdirectory or a
symbolic link included, is refused as `PROMOTE_DIRECTORY_NOT_DEDICATED` before
anything is written. `/etc/ci-burst` cannot serve, because it holds the credential
directories and the env-files. The build line mounts the same directory read-only
instead of the file: a promotion replaces the file atomically, and a mount of the
single file keeps serving the old one to a build container that is still running
([container.md](container.md#run-the-image-commands)). The stale-file check
protects journal resolution (`PROMOTE_FILE_STALE`) and every image and snapshot
deletion (`IMAGE_DELETION_UNSAFE`, which skips the deletions and does not end the
pass), also when a hard link keeps the old file named. `image` refuses a file that is itself a
mount point (`IMAGE_CONFIG_MOUNTED`). A running `--until-done` container ends with
`IMAGE_CONFIG_CHANGED` before its next pass when the file changed, but a pass in
flight keeps the pin it loaded, so finish or stop it before a promotion. Give the file its own
directory, owned by the container user so the container can create files in it:

```sh
install -d -o 10001 -g 10001 -m 0755 /etc/ci-burst-deployment
install -o root -g root -m 0644 deployment.toml /etc/ci-burst-deployment/deployment.toml
```

Every consumer of the file on the scaler host must read it from the new path: the
apply and export units, the refresh script and your manual runs. Otherwise a
promotion moves a pin that the consumer never sees. Each shipped unit mounts the
host file at the container path `/etc/ci-burst/deployment.toml` and passes
`--config /etc/ci-burst/deployment.toml`. Change only the host side of that one
`--volume`: a systemd drop-in that clears `ExecStart=` and repeats the unit's
command with the new host path, as `deploy/ci-burst-reap-host-network.conf` does
for the network, and the `CI_BURST_CONFIG` variable for the refresh script. The
container side and `--config` stay as they are. Then remove the old file, so that
no second copy keeps an old pin. A container that is running keeps the file it
started with, and the next run of each unit reads the new pin. The shipped units
are not changed by the image feature.

A promotion edits the file of the host that runs it. The reaper host keeps its own
copy, and Step 5 asks for identical content on both hosts, so copy the new pin
there after a promotion.

If you do not want `--write`, leave it out. `image promote` without it prints the
evidence and the one-line diff, and you edit the pin by hand, in this directory. A
pin you edit by hand is not checked: the drift check and the other verification
checks run in `promote`, and a hand-written pin bypasses them. Before a promotion,
a rollback or a hand edit, finish or stop a running build container, and start a
fresh one afterwards.

While any image command runs, do not edit a setting of the file other than the pin,
replace or re-link the file, swap a mount or move the state directory. The one
exception is `enabled = false`, which stops the image path. It does not stop a
running command: follow [Rolling back an image](operations.md#rolling-back-an-image)
and wait until no `image run --apply` runs.
[Operator contract while an image command runs](operations.md#operator-contract-while-an-image-command-runs)
says what ci-burst checks and what it does not promise.

## 5. Write the deployment TOML

`/etc/ci-burst/deployment.toml` on both hosts, identical content. If you use the
image feature, the scaler's copy lives at `/etc/ci-burst-deployment/deployment.toml`
instead ([The dedicated TOML directory](#the-dedicated-toml-directory)); use that host path on the
scaler in this step and in every later command that mounts the file:

```toml
deployment = "example-ci-burst"

[forgejo]
base_url = "https://forgejo.example.com"
repository = "example-owner/example-repo"
token_env = "CI_BURST_FORGEJO_TOKEN"
contract = "forgejo-17.0.1-runners-jobs"
qualification = "fixtures-only"

[worker]
# Exactly what the bootstrap registers: the routing label, the pool label and
# the image's architecture label. The controller matches a job's whole runs_on
# set against this list, so a `strong-ci` job is demand here too.
labels = ["cloud-ci:host", "strong-ci:host", "linux-arm64:host"]

[controller]
# Optional, integer 1..12, default 1. A worker launched for one job occupies one
# slot until it terminates.
max_instances = 4
# Optional pass budget in seconds, integer 30..290, default 240. It ends one
# apply pass with headroom below the shipped unit's TimeoutStartSec=300.
pass_deadline_seconds = 240
# Optional, integer 60..1800, default 300. A launch that is still booting or
# running covers one waiting job for this long, so the next pass does not launch
# another worker for the same job.
claim_grace_seconds = 300

[aws]
region = "eu-central-1"
launch_template_name = "example-ci-burst-runner"
launch_template_version = 3
# Optional, ordered, at most four. Each type multiplies every candidate into one
# pool; all types must share the template type's vCPU count and memory size.
instance_types = ["m8g.xlarge", "m7g.xlarge"]
max_spot_price = "0.1200"
max_lifetime_seconds = 3600
profile = "default"

[[aws.availability_zones]]
zone = "eu-central-1a"
subnet_id = "subnet-0123456789abcdef0"

[budget]
window_seconds = 86400
allowance = "10.00"
non_compute_allowance = "0.50"
incidental_per_hour = "0.005"

[state]
database = "/var/lib/ci-burst/state.sqlite3"
```

`worker.labels` lists what the worker advertises, with the executor suffix; the
adapter sends the bare names (`cloud-ci`) as the queue filter. `[state]
database` must be absolute and inside `/var/lib/ci-burst`. Keep
`qualification = "fixtures-only"` until Step 7 is complete: it blocks `apply`.
`controller.max_instances` is optional: it bounds the owned fleet to `1..12` and
defaults to `1`, so a deployment that omits it keeps the original one-slot
behaviour. Raise it only after one burst is understood; the allowance still caps
every batch, and § Fleet size and fan-out in
[operations.md](operations.md#fleet-size-and-fan-out) owns the admission rule.

`controller.pass_deadline_seconds` is optional: it bounds one `apply` pass to
`30..290` seconds and defaults to `240`. The accepted range stays below the
shipped unit's `TimeoutStartSec=300`, so a pass that reaches its budget can
return `refused` with `pass_deadline_exceeded` and `phases_deferred` instead of
being killed at the unit's outer bound. The connect (10 s) and read (30 s)
transport timeouts bound a transport step, not a whole response or the whole
pass, so a read already in flight is allowed to return and the next check
reports the overrun. A deployment that needs a longer pass must raise the
unit's `TimeoutStartSec`; `pass_deadline_seconds` is not offered above `290`.
The pass budget is not the worker lifetime: `aws.max_lifetime_seconds` bounds
the instance itself, and with the shipped defaults the order is
`240 < 300 < 3600`. `apply` admits only when the value is `3600`, the lifetime
`deploy/runner/bootstrap.sh` arms on the instance (`WORKER_LIFETIME_MISMATCH`
otherwise; [operations.md](operations.md#scheduler-cleanup-and-rollback)). `reap`, `status` and `export` are not bounded by it.
§ Scheduler, cleanup and rollback in
[operations.md](operations.md#scheduler-cleanup-and-rollback) owns the full
relation to the systemd unit and the transport timeouts.

`controller.claim_grace_seconds` is optional: it is how long a launch covers one
waiting job, an integer from `60` to `1800` that defaults to `300`, the claim
window of the worker bootstrap. A recent launch is an owned operation in the
state `starting` or `running` that was created less than the grace ago, and the
age counts from the creation time in the ledger, so a restart does not reset it. A
value outside the range is refused as `CONFIG_INVALID`; there is no off value.
The grace changes neither the slot limit, the allowance nor the price checks,
and it matters only when `controller.max_instances` is above `1`, because one
slot already stops a second launch while a worker is outstanding. § Fleet size
and fan-out in [operations.md](operations.md#fleet-size-and-fan-out) owns the
rule.

`budget.allowance` caps tracked spend in the anchored window.
`budget.incidental_per_hour` is the estimated non-compute cost of one
instance-hour, added to tracked cost, and defaults to zero (compute only).
`budget.non_compute_allowance` is not spend: it is the buffer added to every live
worker's forward commitment. Cost settings apply to new admissions: an operation
already admitted keeps the incidental rate, buffer, frozen `MaxPrice` and
lifetime it was admitted under, so editing `budget.incidental_per_hour`,
`budget.non_compute_allowance` or `aws.max_lifetime_seconds` never reprices it.
A raised `aws.max_spot_price` is the one conservative exception: the forward
commitment of a live operation is priced at no less than the configured
maximum, so raising it may increase that commitment. It can never lower one. § Cost tracking and the allowance
in [operations.md](operations.md#cost-tracking-and-the-allowance) owns the
formulas and the reconciliation with the provider bill.

Start with the one candidate the scaling policy authorizes. An optional
`aws.instance_types` list multiplies that candidate over same-shape types, and
when it is present its order is the priority: workers start on the first listed
type and a later type is used only after a capacity rejection. The template's
own type is then the shape reference and the default when the list is absent; it
does not decide where workers land.

Order the list by one rule: the newest generation of the same shape first, and an
older generation after it as the capacity fallback. When the template's type is
already the newest, keep it first. When it is older, list the newest first
anyway, so the first listed type, not the template's, is the preferred landing
place; publish the newest type in the template at its next version so the two
agree, which is tidiness and not a requirement. Verify the order with a
measurement, and reorder when it does not hold: job duration per instance type
and cost per job, before and after the change (the instance type in worker
events is GitHub issue #156). One
consumer measured the newer same-shape generation 16-23% faster (median, small
sample) at about 7% lower Spot price. Treat that as one result, not a guarantee.

Add a `[[aws.availability_zones]]` table per further candidate, in priority
order, and add that candidate's subnet to the policy's `RunInstances` resources
in the same change: the policy — not the TOML — is what decides which placements
are allowed, so a candidate the policy omits is a denied launch rather than a
fallback. A zone without a subnet cannot be used at all.

### The `[registration_cleanup]` table (optional)

Add the table only after the token of [the section above](#the-registration-cleanup-token-optional)
exists. While the table is absent, or names no `token_env`, the cleanup is off
and `apply` is what it was. A table that is present is checked either way: an
unknown key, a `cap` outside `1..100` and a `token_env` that equals another token
variable are `CONFIG_INVALID` before you turn anything on. The names below are
synthetic:

```toml
[registration_cleanup]
token_env = "CI_BURST_FORGEJO_CLEANUP_TOKEN"
cap = 20
```

| Key | Meaning |
| --- | --- |
| `token_env` | Optional. The name of the environment variable that holds the cleanup token: capital letters, digits and underscores, starting with a letter. Absent means the cleanup is off. It must differ from `forgejo.token_env` and from `[image.source].token_env`, whether or not the image path is enabled. |
| `cap` | Optional integer, `1..100`, default `20`. The most registrations that one `apply` pass tries to delete; the rest wait for a later pass, lowest identifier first. A value above `100`, below `1` or not an integer is `CONFIG_INVALID`, also while `token_env` is absent. |

`plan` reports the registrations that `apply` would delete, under
`registration_cleanup.candidates`, as soon as `token_env` is set. It never reads
the variable and sends nothing that changes Forgejo, so read that list before the
first `apply` with the cleanup on, then start with a small `cap`.

The match rests on one fact about the worker image: `hostname` returns only the
first label of the instance's private DNS name (`ip-<a>-<b>-<c>-<d>`), because the
bootstrap registers `burst-$(hostname)`. Before you enable the cleanup, check it on
one running worker: compare the name of its registration with the first label of
its instance's private DNS name. If `hostname` returns the full DNS name, no
registration ever matches. The cleanup then stays inert, deletes nothing and
leaves `candidates` empty.

### The `[image]` tables (optional)

Add `[image]` only for the automated warm-image build. While the table is absent
or `enabled = false`, every `image` command answers `disabled`. A table that is
present is checked either way: an unknown key or an out-of-range value is
`CONFIG_INVALID` before you enable it, and the required keys below are enforced
only when `enabled = true`. Start with `enabled = false`, run `image plan` and
confirm the answer `disabled`. Set it to `true` only as the approved step that
[pilot-checklist.md](pilot-checklist.md#9-automated-warm-image-build-optional)
lists, after the IAM gates. The names below are synthetic:

```toml
[image]
enabled = false
profile = "image-build"
state_directory = "/var/lib/ci-burst-warm-image"

[image.source]
branch = "main"
token_env = "CI_BURST_FORGEJO_IMAGE_TOKEN"
basis_paths = ["uv.lock", "package-lock.json"]

[image.warm]
commands = ["uv sync --frozen", "npm ci"]
# Offline switches stop the tools' own fetches, not a lifecycle script's download.
gate_command = "rm -rf .venv node_modules && UV_OFFLINE=1 uv sync --frozen && npm ci --offline"

[image.build]
launch_template_name = "example-ci-burst-image-build"
launch_template_version = 1

[image.storage]
bucket = "example-ci-burst-image-staging"
prefix = "warm-image-source/"
```

`[image]` itself:

| Key | Range | Default | Meaning |
| --- | --- | --- | --- |
| `enabled` | `true` or `false` | `false` | the opt-in |
| `profile` | non-empty string | required | the SDK profile of the image role; it must differ from `aws.profile` |
| `state_directory` | absolute path | required | the image state directory; it differs from the ledger's directory and lies neither inside it nor around it |
| `min_build_interval_seconds` | `3600..604800` | `86400` | the least time since the newest build row of any state, a refused one included; `--force` skips it |
| `max_builds_per_day` | `1..6` | `2` | builds that may start in 24 hours; `--force` does not skip it |
| `build_deadline_seconds` | `900..14400` | `2700` | a build with no verdict by then ends `failed` in a pass that reaches the deadline check; a pass that raises earlier, such as in reconcile, leaves it in flight; a console read refused at or after the deadline ends it `CONSOLE_BLIND` |
| `failure_cooldown_seconds` | `600..172800` | `21600` | the wait after a failed build |
| `max_consecutive_failures` | `1..10` | `3` | consecutive failed builds that set `blocked` |
| `retain` | `2..6` | `3` | the image count at which retention stops pruning |
| `retain_min_age_seconds` | `3600..2592000` | `86400` | retention takes only an image older than this |
| `promote_max_age_seconds` | `3600..2592000` | `172800` | the oldest verification that `promote --write` accepts |

`[image.source]`:

| Key | Range | Default | Meaning |
| --- | --- | --- | --- |
| `branch` | a branch name | `main` | the branch whose head is built; it must be protected |
| `token_env` | an `ENV_NAME` | required | the variable that holds the image token; it differs from `forgejo.token_env` |
| `basis_paths` | 1 to 32 paths | required | files in the archive whose content decides whether a build is due; no `..`, no leading `/` |
| `max_archive_bytes` | `1048576..2147483648` | `268435456` | the size cap of the streamed archive |
| `presign_seconds` | `300..3600` | `1800` | the life of the archive URL given to the builder |
| `strip_components` | `0` or `1` | `1` | the leading path components that extraction drops from every archive member |

`[image.warm]`:

| Key | Range | Default | Meaning |
| --- | --- | --- | --- |
| `commands` | non-empty array of non-empty strings | required | the warm commands, one per entry |
| `gate_command` | a string | empty | the gate command; empty means no gate. The script runs it like a warm command, on the same network, and tests only its exit status, so write it to fail on a download ([warm-image.md](warm-image.md#the-candidate-and-what-the-gate-proves)) |
| `allow_no_gate` | `true` or `false` | `false` | accept an empty gate |
| `lifetime_seconds` | `600..14400` | `3600` | the builder's own lifetime bound |
| `snapshot_seconds` | `60..3600` | `1800` | how long the script sleeps after the marker; the lifetime timer or the controller can end the builder sooner |

`[image.build]`:

| Key | Range | Default | Meaning |
| --- | --- | --- | --- |
| `launch_template_name` | a launch template name | required | the build template; it differs from `aws.launch_template_name` |
| `launch_template_version` | `1..10000` | required | the numeric version of the build template that the builder launches from |

`[image.storage]`:

| Key | Range | Default | Meaning |
| --- | --- | --- | --- |
| `bucket` | a bucket name | required | the private staging bucket |
| `prefix` | a key prefix, no `..`, no leading `/` | required | the archive key is the prefix, one `/` and `<build id>.tar.gz`, however many slashes you write at the end. The prefix must be exclusive to this deployment (see the notes below) |

Notes on the values:

- `basis_paths`: name every file the warm commands read to decide what to
  install, the lockfiles first. A file that is not listed does not make a build
  due when it changes. The `image-build` capability spec of the
  `automated-warm-image-build` change owns the exact inputs of the digest.
- `commands` and `gate_command` become the builder's `WARM_COMMANDS` and
  `WARM_GATE_COMMAND`; [warm-image.md](warm-image.md#inputs) owns their meaning
  and its examples show one pair per ecosystem. An entry with a control character
  is refused. With an empty `gate_command` and `allow_no_gate = false`, `image plan`
  and an applying pass with no build in flight refuse with `IMAGE_GATE_REQUIRED`;
  a pass that finds a build in flight settles it and refuses only the launch it
  would make ([operations.md](operations.md#when-a-build-starts)). The rendered user
  data must stay under 16384 bytes; `image plan` prints its size, measured with a
  synthetic URL of 4096 characters, and a longer one is a refusal there
  (`IMAGE_USERDATA_TOO_LARGE`, exit `2`). A real presigned URL can be longer, so an
  applying run can still hit the limit while it renders: that build ends `failed`
  with the same code and exit `1`. Leave headroom, and move long command lists into
  a script in the repository and list that script in `basis_paths`.
- Do not change `[image.warm]` (`commands`, `gate_command`, `allow_no_gate`) while a
  build is active, that is `building` or `imaging` in `image status`: wait until it
  is `candidate` or `failed`
  ([warm-image.md](warm-image.md#the-candidate-and-what-the-gate-proves)).
- `strip_components` follows the forge's archive layout, which wraps the source in
  one directory. Keep `1` unless you have confirmed the layout your forge returns.
  Confirm it by listing the archive yourself: `image plan` reads one chunk of it
  and shows neither the layout nor what `export-ignore` drops.
- `build_deadline_seconds` ends a build that has no verdict in a pass that reaches
  the deadline check; it is not a hard bound, because a pass that raises earlier
  leaves the build in flight. The builder's own `lifetime_seconds` timer powers it
  off if no pass ends it. A `blocked` state
  begins after `max_consecutive_failures` failed builds in a row; refusals are not
  failures. [operations.md](operations.md#image-commands) owns the states and their
  recovery.
- The build launch template is yours to create. The controller reads the
  version `[image.build]` names, and the security groups it names, before every
  start. It refuses with `IMAGE_BUILD_TEMPLATE_UNSAFE`, naming the property and
  never a value, unless the template has: no instance profile and no market
  options (an on-demand builder), IMDSv2 required with a hop limit of 1, terminate
  on shutdown, a literal image id, EBS volumes that are `gp3` and deleted on
  termination, and at least one security group, none of which has an inbound rule.
  The image id of that template is the cold base image: the builder starts from it,
  never from the warm image.
- The staging bucket must not have versioning enabled. A delete in a versioned bucket
  only adds a delete marker and leaves the source archive as a noncurrent version,
  so the deletion that ci-burst records as done would not remove the archive.
  ci-burst does not check this setting. Suspending versioning does not remove the
  noncurrent versions that already exist. The rule also applies to an old bucket that
  a build in flight still names.
- Every S3 call that ci-burst makes against a staging bucket names the account of the image
  role as the bucket's expected owner (`ExpectedBucketOwner`), which it reads once per pass
  from `sts:GetCallerIdentity` and which asks for no permission. The row of a build records
  that account (`archive_owner`) with the bucket and the key when the archive is first
  staged, and a stage done again and every delete of that archive name the recorded one. The
  presigned URL of the archive signs the recorded owner too, and the builder sends it with
  its GET (`WARM_SRC_OWNER`, see [warm-image.md](warm-image.md#inputs)). A
  pass whose role is in another account than the one that staged the archive makes no S3
  call about it: a stage done again ends refused with `IMAGE_STAGING_OWNER_CHANGED`, and a
  delete is noted as failed, even where a bucket of that name exists in the new
  account. A bucket name that was released and now belongs to another account is refused with
  `IMAGE_STAGING_BUCKET_DENIED`, never written to or deleted from, and never retried without
  the owner. The staging bucket must therefore be in the account of the image role. The build policy carries the same bound
  as an `s3:ResourceAccount` condition on both S3 statements: replace `<account-id>` there
  with that account.
- The staging bucket and its lifecycle rule are yours: the row of a build records
  the bucket and the key before the upload starts. When the build ends, ci-burst
  deletes that object once, so a change of `bucket` or `prefix` does not strand an object that
  S3 had stored by then (a completion that S3 still processes is
  [issue #224](https://github.com/mikomiel/ci-burst/issues/224)), as long as the
  image role may still delete at the old location: its policy scopes
  `s3:DeleteObject` to `<bucket>/<prefix>*`. A refused deletion is noted
  `archive:delete_failed` and is not retried. The archive stays until you remove it, or
  until a lifecycle rule that you put on the bucket does: ci-burst ships none, and the
  [pilot checklist](pilot-checklist.md) asks for one of 7 days on the prefix.
  [operations.md](operations.md#leaked-builders-and-the-backstop) says where to find the
  archive and when you may delete it. The lifecycle rule is a backstop only. A bucket and prefix that this deployment
  staged to stays its own after you change `bucket` or `prefix`: the end of a build deletes the recorded
  key, whatever object is there, and a lifecycle rule on the old prefix keeps expiring
  what is under it. Do not give the old location to anything else, do not
  restore objects into it, and when you remove the old bucket, do not create one of that
  name again for another use. Give each
  deployment a prefix of its own that nothing else uses: no other deployment, tool
  or person writes under it, and no prefix of another deployment is the same as
  yours, inside it or around it. Every applying pass that starts with no active build
  deletes each object under the prefix that is more than one hour old, except an archive
  that a build row names with no recorded deletion,
  but starts no delete once the pass is 30 seconds old (a backlog that does not fit takes
  several passes, and a pass whose listing of the prefix returns after that time deletes
  nothing), and it checks neither the name of the key nor who wrote the object. A prefix
  shared with another deployment, or the example prefix reused in a shared bucket,
  can delete that deployment's archive or unrelated objects.

### Change the deployment name

The deployment name is the ownership scope of every frozen launch request, so
`apply` refuses with `SCOPE_CHANGED` while any operation started under the old
name is still nonterminal. Rename in this order:

1. Stop admission (disable or stop the `apply` unit) and leave expiry cleanup
   running.
2. Drain the old scope: run `status` until every operation is `terminal` or
   `failed`, and resolve every unresolved intent and every owned instance under
   the old name. Do not edit, retag or delete the ledger rows.
3. Confirm the old scope is clean: `status` reports no nonterminal operation and
   `reap` has nothing left to terminate.
4. Change `deployment` in the TOML and restart the apply unit.

The ledger keeps the old rows as history and settled cost; new operations append
their own rows under the new name. A rename with outstanding intent launches
nothing and changes nothing, so clean up the old scope first.

## Verify the prerequisites

The worker prerequisites in [runner-setup.md](runner-setup.md) stay
**manual-only**: this repository has no infrastructure-as-code for the network,
security groups, instance profile, registration parameter or launch template.
The tutorial remains the build procedure, and a changed or missing resource is
otherwise invisible until a launch fails.

`scripts/check_prerequisites.py` is the runnable check. Run it from the
checkout with the deployment TOML and a read-only operator identity that may
describe the resources. (The scaling identity deliberately cannot describe
subnets, route tables, security groups, SSM metadata or IAM.) It only reads:
it never mutates a resource, and it never retrieves, decrypts or prints the
registration parameter's value.

```sh
python3 scripts/check_prerequisites.py --config deployment.toml
```

`--config` defaults to `deployment.toml`, and `aws.profile` selects the
credential route. The SSM parameter defaults to the name the published bootstrap
reads, `/ci-burst/runner/registration-token`; pass `--registration-parameter` if
you used another name. The command needs Python 3.12 or newer and the runtime
`boto3` dependency (`pip install -e .`).

It checks, from read-only describe calls:

- every configured instance type is offered in every configured zone, matches
  every configured template type's `VCpuInfo.DefaultVCpus` and
  `MemoryInfo.SizeInMiB`, and supports the template image's architecture
  (`instance_type_not_offered`, `instance_type_shape_mismatch`,
  `image_architecture_unsupported`; an unreadable type or image read, or a
  type described without vCPU or memory facts, is `instance_types_unavailable`
  and exits 3). The check's operator identity
  therefore also needs `ec2:DescribeInstanceTypes`,
  `ec2:DescribeInstanceTypeOfferings` and `ec2:DescribeImages`;
- every configured template version exists and still satisfies the controller's
  own template contract — a literal `ImageId`, an `InstanceType` and
  `InstanceInitiatedShutdownBehavior = terminate` — and reports the image,
  instance type, shutdown behaviour and bootstrap presence the controller will
  launch;
- the pinned version's user data still matches
  `deploy/runner/bootstrap.sh` byte for byte, trailing newlines aside;
- every configured candidate's subnet exists in that zone and Region, and its
  route table (or the VPC's main route table) has an active default route;
- when that default route targets a network interface or an instance, the
  owning instance is running and its boot configuration names the candidate's
  subnet CIDR (`router_forwarding_missing_cidr` when a configured CIDR is
  absent, `router_user_data_unavailable` when it cannot be read, and
  `router_forwarding_unverified` when no CIDR is declared in its user data —
  read from SSM or a baked image, for example. An unreadable, undeclared or
  externally-configured router is never a pass and never drift);
- that router's source/destination check is read for either target kind: an
  enabled setting is drift (`router_source_dest_check_enabled`), and a disabled
  setting does not prove reachability. An interface target's setting comes from
  `DescribeNetworkInterfaces`, so a refused read there is
  `router_read_unavailable`; an instance target's setting comes from
  `DescribeInstanceAttribute`, so a refused read there, an absent field or a
  non-boolean value is `router_source_dest_check_unavailable`. Both codes mean
  the check is incomplete and exit 3;
- the template's security groups exist;
- the template's instance profile and its role exist;
- the registration parameter exists — metadata only.

The output is one JSON document with stable reason codes and two top-level
lists: `reasons` collects drift and `unavailable` collects every reason a check
could not run. A check record that proved drift before a later read failed
keeps the drift in its own `drift_reasons` list; the aggregation copies those
codes into the top-level `reasons`, so a drift code never appears in
`unavailable`. Exit `0` means every check passed, `2` means drift, and `3`
means the check could not run completely. An incomplete check takes precedence
over drift: if any check is unavailable the command exits `3`, while the drift
reasons are still listed in `reasons`. A missing `ec2:DescribeSubnets`,
`ssm:DescribeParameters` or `iam:GetInstanceProfile` permission, and an
expected credential, session or session-configuration failure such as
`ProfileNotFound` or `ConfigParseError`, are reported as `unavailable` and exit
`3`; they are neither a pass nor drift.

What it does not prove: nothing about a worker's runtime behaviour — boot,
registration, job execution or termination; network reachability (security
group rules, NACLs, DNS, NAT health or VPN/mesh routes); the semantic
correctness of the compared bootstrap — that those bytes register and run on
boot — or the IAM policy's statements; and nothing about the control plane. A
satisfied result is not a substitute for the recorded live evidence in
[runner-setup.md](runner-setup.md) § 5 and
[pilot-checklist.md](pilot-checklist.md).

## 6. Install the units

From the checkout, on the scaler. The units run on a named container network, so
create it first with the MTU the host's path supports —
[container.md](container.md) § "The container network" explains why:

```sh
podman network create --opt mtu=1300 ci-burst
install -o root -g root -m 0644 deploy/ci-burst-apply.service /etc/systemd/system/
install -o root -g root -m 0644 deploy/ci-burst-apply.timer   /etc/systemd/system/
systemctl daemon-reload
```

Install the apply unit and timer, but do not enable or start the timer yet. An
enabled timer also starts at boot (`OnBootSec=30s`), so enabling it before the
supervised burst would let a reboot begin unsupervised admission as soon as
Step 7 sets `live-verified`. Step 8 enables it only after that burst.

The observation unit is optional and may be installed with admission. It reads
consoles and writes a textfile and its record; it launches nothing, and its timer
can be enabled immediately. Where it runs, `apply` reads its record as a brake
that can withhold a launch after repeated futile launches; where it does not run,
admission behaves as before
([operations.md](operations.md#futile-launch-hold)). Install it only if a collector reads the directory you
pass to `ExecStartPost` — the unit stages the textfile beside the collector's
file and renames it into place, because the container runs as an unprivileged
user and the collector's directory is root-owned:

```sh
install -o root -g root -m 0644 deploy/ci-burst-export.service /etc/systemd/system/
install -o root -g root -m 0644 deploy/ci-burst-export.timer   /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now ci-burst-export.timer
```

The default textfile directory in this repository's unit is
`/var/lib/prometheus/node-exporter`, which is where a node-exporter or Alloy
textfile collector normally reads. Change both `ExecStartPost` lines if your
collector reads elsewhere. [operations.md](operations.md) § "Worker evidence"
owns the event schema, the metric names and the bounds.

On the reaper host, with the same network created first:

```sh
podman network create --opt mtu=1300 ci-burst
install -o root -g root -m 0644 deploy/ci-burst-reap.service /etc/systemd/system/
install -o root -g root -m 0644 deploy/ci-burst-reap.timer   /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now ci-burst-reap.timer
```

Check the timers with `systemctl list-timers 'ci-burst-*'`. Do not start
`apply` yet: the next two steps qualify it first.

Run one command by hand before trusting the timer. The shape is in
[container.md](container.md) § "Run one command manually". With the image feature,
replace the host side of the deployment-file `--volume` with
`/etc/ci-burst-deployment/deployment.toml`; the container side and `--config` stay
as they are:

```sh
podman run --rm --init --network ci-burst --name ci-burst-manual --read-only \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m \
  --volume /etc/ci-burst/deployment.toml:/etc/ci-burst/deployment.toml:ro \
  --volume /var/lib/ci-burst:/var/lib/ci-burst:rw \
  --volume /etc/ci-burst/aws-scaling:/etc/ci-burst/aws:ro \
  --env-file /etc/ci-burst/forgejo.env \
  localhost/ci-burst:latest plan --config /etc/ci-burst/deployment.toml
```

`plan` performs no cloud mutation and no durable write. It prints one JSON
document. A refusal names its reason code; the troubleshooting table in Step 9
maps the common ones.

The template, pool and price evidence appears only when there is
eligible waiting demand and a slot is free: the command returns `wait` before
reading a template or a price when there is nothing to launch. On an idle queue
the decision is `wait` with reason `no_runnable_demand` and no price evidence —
that is a healthy installation, not a failed one. Push a job that asks for your
label, or wait for one, to see the priced decision.

### Prove the cleanup identity terminates something

The controller terminates its own expired instance on the next `apply` tick, so a
cleanup identity that is never observed terminating can still be correct — and a
reap that reports nothing is indistinguishable from a reap that would be denied.
To see it work, arrange for the reaper to be the only actor that may act:

1. stop admission on the scaler. On a fresh installation it was never enabled:
   leave it stopped and enable it only at Step 8, because a scheduled tick before
   qualification can launch capacity. On an existing installation follow the
   admission-stop procedure in Step 9 rather than disabling the timer alone,
   which does not stop an active service or a surviving manual container;
2. launch one canary instance carrying **all** the ownership tags: `ci-burst:managed=true`,
   `ci-burst:deployment` equal to the TOML's value, a `ci-burst:operation` value
   that is non-empty and not `pending`, and a positive Unix-epoch
   `ci-burst:expires-at` in the past. Discovery selects on the managed and
   deployment tags, so an instance missing either is invisible to the reaper
   rather than refused; and an instance whose operation tag is missing, empty or
   `pending` blocks admission even after it terminates, which makes it the wrong
   canary. Give it a no-op bootstrap so it registers no runner and takes no job.
   The reaper reads tags, not the ledger, so a tagged canary is exactly its
   production input;
3. observe the termination. The reap timer is already enabled here, so it may act
   before a manual command does, and either route is evidence — but only a
   **successful** one. The same conditions apply to a scheduled
   `ci-burst-reap` journal entry and to a manual `reap --apply`:

   - `"decision": "termination_requested"`;
   - the canary's id in `termination_requested`;
   - `"refused_resources": []`;
   - a top-level `cleanup` object with `inventory_verified: true`, `observed`
     at least `1`, `refused: 0`, `denied: 0`, `requested` at least `1` and
     `terminated: 0` — a request is not a confirmed removal;
   - **no top-level `refusal`**.

   `"decision": "cleanup_degraded"` (exit `1`) is **not** success, even when a
   different instance was terminated in the same run: the reaper refused at
   least one owned resource, and the scheduled unit reports a failure until it
   is resolved. The last condition is not redundant. `termination_requested` is
   filled in before the provider call, so a denied termination returns
   `"decision": "cleanup_failed"` with a top-level `refusal`, a `cleanup.denied`
   count and an empty `refused_resources`, which describes tag validation rather
   than the call. A Spot instance later reclaimed by the provider would then
   satisfy the terminal check below without the cleanup identity ever having
   terminated anything. If no scheduled run has happened, run `reap --apply` by
   hand and read all of these fields;
4. confirm the instance reaches `terminated` with `status` or
   `describe-instances`: a termination request is not confirmed removal. A later
   `reap` run — a dry run is enough — adds inventory evidence: the canary is
   counted in `cleanup.terminated`, `cleanup.unresolved` drops, and `requested`
   is zero because that run sent no request;
5. re-enable admission only if it was enabled before this test **and** the
   deployment has completed qualification (Step 8).

Two failures look alike and are not. An instance absent from the reaper's
inventory — no `ci-burst:managed`, or a `ci-burst:deployment` that differs from
the TOML — is excluded by discovery and never refused. A refusal with
`reason: AWS_REFUSED` and `UnauthorizedOperation` means the call was attempted
and denied, which can come from a missing termination grant, a resource scope
that excludes the instance, an explicit deny, or denied inventory access; the
deployment-tag condition is one cause among them.

EC2 keeps listing a terminated instance for about an hour. A terminated
unrecorded instance whose operation tag is a real id the ledger does not know is
reported in `status` under `slot.ignored_discrepancies` and does not block
admission; one whose operation tag is missing, empty or `pending` still blocks.

## 7. Qualify live support

`apply` is refused until the queue contract is verified against the running
Forgejo. With the same read token ([operations.md](operations.md) § "Qualifying
live support"):

1. confirm the endpoint returns the documented shape for your repository,
   including the mandatory `labels` filter and `null` for no match;
2. observe one known waiting job and one running job, and check that `plan`
   classifies them as demand and assigned. Dependency-blocked work cannot be
   part of this evidence: the endpoint does not list it
   ([operations.md](operations.md) § Queue contract);
3. record that evidence beside the deployment — timestamps, job names and the
   `plan` output — not in this repository;
4. only then set `qualification = "live-verified"` and reinstall the TOML on
   both hosts.

A different Forgejo version or a changed response shape needs a new contract
identifier, not a re-declaration.

## 8. First burst

Keep the `apply` timer stopped and run one decision by hand with the same
command as Step 6, replacing `plan` with `apply`. Watch three things:

- the JSON decision reports `launched`, with one `launches` entry per admitted
  worker and the top-level `operation` repeated from the first of them;
- the instance appears with all four ownership tags
  (`ci-burst:managed`, `ci-burst:deployment`, `ci-burst:operation`,
  `ci-burst:expires-at`) and terminates after its one job;
- Forgejo, not ci-burst, reports the job result.

Only after that burst is understood, turn admission on:

```sh
systemctl enable --now ci-burst-apply.timer
journalctl -u ci-burst-apply.service -f     # one JSON line per run
```

Keep the `reap` timer running on its own host for the whole pilot. Its output
is the only expiry evidence.

## 9. Rollback and troubleshooting

Stop admission without touching cleanup. Disabling the timer stops future
triggers; it does not stop a run that is already executing, so stop the unit and
remove its container too:

```sh
systemctl disable --now ci-burst-apply.timer
systemctl stop ci-burst-apply.service
podman rm --force --ignore ci-burst-apply
podman rm --force --ignore ci-burst-manual
podman ps --all --filter name=ci-burst          # must print no container
```

The manual invocation from Step 8 runs under the fixed name `ci-burst-manual`
and would otherwise keep running after the rollback.

The unit's `ExecStopPost` removes the named container, and the second command
is the verification, not a duplicate. A launch request already sent to AWS is
not recalled by stopping the unit: run `status` to read the operation, and let
the reaper (or the expiry) reconcile it before you re-enable admission.

The ledger keeps the operation; the reaper still terminates expired instances.
Do not disable the reaper to "finish" the rollback: an interrupted `RunInstances`
request can still produce an instance after you stop looking, and stopping
cleanup first leaves that instance without expiry enforcement. Keep the reaper
enabled until every outstanding request is resolved and every owned instance is
terminal, and retire the cleanup host only by the procedure in
[container.md](container.md) (a verified replacement scheduler, or exactly those
conditions). Reverting the source is a reviewed change, not a history rewrite.

| Refusal | Meaning |
| --- | --- |
| `CONFIG_MISSING`, `CONFIG_INVALID`, `CONFIG_UNREADABLE` | the TOML path or content is wrong |
| `TEMPLATE_NOT_FOUND` | the template name or numeric version does not exist in the Region |
| `TEMPLATE_IMAGE_NOT_LITERAL`, `TEMPLATE_INSTANCE_TYPE_MISSING`, `TEMPLATE_SHUTDOWN_NOT_TERMINATE` | the template version does not satisfy the worker contract |
| `ZONE_CANDIDATES_INVALID` | a zone candidate is malformed, repeated or empty |
| `INSTANCE_TYPES_INVALID` | the instance-type list is malformed, repeated, empty or longer than four |
| `FORGEJO_TOKEN_MISSING` | the env-file is not mounted or lacks the variable |
| `FORGEJO_CONTRACT_UNQUALIFIED` | `qualification` is still `fixtures-only`; `apply` is refused |
| `WORKER_LIFETIME_MISMATCH` | `aws.max_lifetime_seconds` is not `3600`, the lifetime the worker bootstrap arms; the controller refuses `apply` before it takes the writer lock or opens the ledger |
| `FORGEJO_UNEXPECTED_SHAPE` | the endpoint returned something other than an array or `null` |
| `AWS_SDK_UNAVAILABLE` | the `boto3` runtime dependency is not installed in the command's environment |
| `AWS_REFUSED` | the identity lacks a permission, or a condition (tag, template, subnet) does not match |
| `AWS_CREDENTIALS_UNAVAILABLE` | the SDK could not resolve the profile or its credentials (for example an unknown profile, missing credentials or a malformed shared config); the requested AWS operation was not sent, and the detail is the error class only |
| `AWS_SETUP_FAILED` | the SDK could not be imported, configured or build the session or a client for another reason; the requested AWS operation was not sent, and the detail is the error class only |
| `AWS_UNCERTAIN` | the provider outcome is unknown; the recorded client token resumes the same operation |
| `AWS_INVENTORY_INCOMPLETE` | the inventory response is not a complete, parseable result; no operation is settled and no replacement is admitted |
| `UNRECORDED_OWNED_INSTANCE`, `OWNERSHIP_TAGS_MISSING`, `OPERATION_TAG_INVALID` | an owned instance needs reconciliation before another launch |
| `spot_price_above_cap`, `spot_price_stale` | the price evidence is above `max_spot_price` or older than `price_max_age_seconds` |

A malformed inventory is a refusal, not an empty fleet: the controller neither
settles an operation nor launches a replacement from a response it could not
parse.

The registration cleanup never refuses a pass. Its counts and reasons are in the
`registration_cleanup` object of the `apply` result, and none of them is a row of
the table above; § Registration cleanup in
[operations.md](operations.md#registration-cleanup) owns the reason codes.

`status` prints the last decision and the operation's state without mutating
anything. A refused cleanup stays visible and does not free its slot; a
termination request is not evidence that the instance is gone.
