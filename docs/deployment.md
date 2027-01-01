# Deploy ci-burst

This is the end-to-end walkthrough. It sequences the other operator documents
and adds the two pieces they do not cover: the control-plane AWS identities and
the order in which everything is installed. The details stay with their owners:

| Document | Owns |
| --- | --- |
| [runner-setup.md](runner-setup.md) | worker IAM role, registration credential, network placement, launch template, user data |
| [warm-image.md](warm-image.md) | the optional warm-cache layer for the worker image: the build runbook, the cleanup of old images and per-ecosystem examples |
| [container.md](container.md) | image build, host paths, container mounts, credential files, systemd units |
| [operations.md](operations.md) | the entry page of the operator contract: the commands and a map of its pages |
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
  meet the [instance type rule](configuration.md#instance-type-rule).

Two additions this walkthrough needs:

- the bootstrap registers the labels that the publish command fills in from
  `[worker].labels` below, for example
  `--labels cloud-ci:host,aws:host,strong-ci:host,linux-arm64:host`. The part
  before `:` is the label; `host` is the executor.
  [contracts.md § The routing decision](contracts.md#the-routing-decision) owns
  the meaning of each label.
- record the template id, the numeric version, the subnet and the security
  group. Step 5 uses them.

The repository bootstrap is published as a launch-template version, so a
bootstrap change is never active until the operator publishes it. While
`tests/test_runner_bootstrap.py` declares a pending publication
(`PENDING_TEMPLATE_VERSION` and `PENDING_FILE_SHA256`), the committed bytes
belong to the next version, not the pinned one: publish that version from the
current one with the new user data
([runner-setup.md § Worker bootstrap](runner-setup.md#worker-bootstrap) has the
command), set `aws.launch_template_version` in the deployment TOML to the
published number, then flip `PUBLISHED_TEMPLATE_VERSION`/`PUBLISHED_FILE_SHA256`
to the pending pair and clear both pending values in a follow-up change.
Until the TOML pins a version whose user data matches the committed file,
`scripts/check_prerequisites.py` reports `template_bootstrap_drift`. The contract
test still passes while the publication is pending, because it compares the
committed file with the pending digest.

A template that pins its network (`NetworkInterfaces` or a subnet) keeps that
placement and cannot be used with the ordered zone-candidate list in Step 5:
the controller then passes a top-level `SubnetId` and EC2 refuses both. Pin the
network in the template only for the single-zone form.
[Availability-zone candidates](configuration.md#availability-zone-candidates) owns
the rule.

A private worker subnet with no NAT device of its own needs the optional in-VPC
router: one instance that is the subnets' IPv4 default route target and rewrites
their source address. [router.md](router.md) owns what it is, how it is built
and how a candidate is qualified. It is not part of the controller, and it reads
one SSM parameter.

## 3. Create the identities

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
- the launch must be the one the controller sends: the image comes from the
  launch template (`ec2:IsLaunchTemplateResource`), whoever owns it, the market
  is Spot (`ec2:InstanceMarketType`), and the instance carries the four ownership
  tags. `managed` and `deployment` are compared by value; `operation` and
  `expires-at` must not be empty. An on-demand, untagged or other-image launch is
  denied. `CreateTags` needs the same tags and works only during `RunInstances`;
- the policy does not limit the instance type or count, the user data, the template
  version or a metadata option that a request overrides, so a stolen scaler key can still start its own code on a tagged Spot
  instance with the worker role. Keep that role small;
- `TerminateInstances` carries an `ec2:ResourceTag/ci-burst:managed = true`
  condition, so an instance the controller did not tag cannot be terminated;
- `ec2:GetConsoleOutput` is one read grant for the `export` command only. It
  carries the `ec2:ResourceTag` conditions for `ci-burst:managed` and
  `ci-burst:deployment`, so the scaler reads the consoles of this deployment's
  instances only. Keep it on the scaler user and off every other identity. Skip the
  grant if you do not install the export unit; nothing else reads a console;
- the reaper has no `RunInstances` at all, and the scaler cannot create users,
  read other parameters or change IAM.

The deployment identifier is a placeholder in every policy as well: the launch
and tagging grants (`aws:RequestTag/ci-burst:deployment`), both termination
grants and the console grant (`ec2:ResourceTag/ci-burst:deployment`) require it to
equal the TOML's `deployment` value. Change them together - changing only the TOML denies every
later launch, termination and console read.

These files are examples. An operator attaches them and applies each later change
to them; no command, release or merge in this repository does. To update an
attached policy, keep the previous document, attach the new one and confirm one
launch. If the launch is refused with `UnauthorizedOperation`, attach the previous
document again.

If you attached an earlier scaler policy, attach this one again to limit console
reads by tag. Then confirm an `export` run that read a console, best with a worker
that just ended: `console_reads` is above 0, and the notes hold neither
`console_read_failed` nor `console_retry_failed`. If reads are refused, attach the
previous document again.

Each user needs one access key, in the credential file on the host that uses it.
[`create-identity.sh`](../deploy/iam/create-identity.sh) creates the user, the policy
and the key, and sends the key from AWS to the host over SSH. The secret is shown once,
and by hand it easily stays in a terminal history, a chat or a ticket; the script never
prints it. Run it with your administrator login and root SSH access to the host.

First fill copies of the policies with your values. This example covers
`scaling-policy.json`, `cleanup-policy.json` and the optional
`image-build-policy.json`; leave the files in `deploy/iam/` unchanged. Replace each
`<...>` and run it in the root of the checkout:

```sh
fill() {
  sed -e 's|123456789012|<account-id>|g' \
      -e 's|eu-central-1|<region>|g' \
      -e 's|lt-0123456789abcdef0|<launch-template-id>|g' \
      -e 's|subnet-0123456789abcdef0|<subnet-id>|g' \
      -e 's|sg-0123456789abcdef0|<security-group-id>|g' \
      -e 's|example-ci-burst|<deployment>|g' \
      -e 's|role/forgejo-runner|role/<worker-role>|g' \
      "deploy/iam/$1"
}
fill scaling-policy.json >scaler.json
fill cleanup-policy.json >reaper.json
fill image-build-policy.json >image-build.json
```

With more than one subnet, add one subnet ARN line for each further subnet to the
`RunInstances` resources in `scaler.json`. Then create the identity:

```sh
deploy/iam/create-identity.sh ci-burst-scaler scaler.json <scaler-host> /etc/ci-burst/aws-scaling
# The same with apply at the end does it.
```

| User | Directory on its host |
| --- | --- |
| `ci-burst-scaler` | `/etc/ci-burst/aws-scaling` |
| `ci-burst-reaper` | `/etc/ci-burst/aws-cleanup` |
| image builder, optional ([warm-image.md](warm-image.md#scheduled-refresh)) | `/etc/ci-burst/aws-image` |

Without `apply` it prints the plan. It refuses example values, a policy of another
account, an existing user and an existing directory, so it does not rotate a key. After a failure it removes what it
created and names what it could not remove. Then check a right that the user must not
have with the `simulate-principal-policy` command that it prints. The keys are long-lived:
rotate them on your own schedule and record the rotation with the deployment.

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

Then follow [container.md](container.md#prepare-the-host-paths), "Prepare the host paths",
on each host.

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
it `repo` in the UI) and put it in a file containing only the token value:

```sh
install -o root -g 10001 -m 0640 forgejo.token /etc/ci-burst/forgejo.token
```

Set `forgejo.token_file = "/etc/ci-burst/forgejo.token"` in the deployment TOML.
The apply unit mounts this path read-only into the container, and the loader
reads the value there, so `podman inspect` and the process environment do not
show it. How the file is produced is the operator's choice — written by hand,
rendered by configuration management, or fetched from a secret manager.
ci-burst integrates with no secret manager and does not require one.

`forgejo.token_env` remains supported for compatibility, but an env-file value
is visible in `podman inspect`; treat inspect access on that host as token
access and keep that file mode `0600`. A token file must be a regular file of at
most 4096 bytes with no world-access bits (`0600` or `0640`); links, FIFOs and
oversized files are refused. An existing `token_env` + `--env-file` deployment
must move to the mounted token file and `token_file` setting when updating the
shipped units; see [container.md](container.md) § "Forgejo token".

## 5. Write the deployment TOML

`/etc/ci-burst/deployment.toml` on both hosts, identical content:

```toml
deployment = "example-ci-burst"

[forgejo]
base_url = "https://forgejo.example.com"
repository = "example-owner/example-repo"
token_file = "/etc/ci-burst/forgejo.token"
contract = "forgejo-17.0.1-runners-jobs"
qualification = "fixtures-only"

[worker]
# The publish command fills this list into the bootstrap, in this order: here the
# cloud, provider, pool and architecture labels. After a change, publish a new
# template version. The controller matches a job's whole runs_on set against
# this list, so a `strong-ci` job is demand here too.
labels = ["cloud-ci:host", "aws:host", "strong-ci:host", "linux-arm64:host"]

[controller]
# docs/configuration.md has the allowed range of each [controller] key.
# Optional, default 1. A worker launched for one job occupies one
# slot until it terminates.
max_instances = 4
# Optional pass budget in seconds, default 240. It ends one
# apply pass with headroom below the shipped unit's TimeoutStartSec=300.
pass_deadline_seconds = 240
# Optional, default 300. A launch that is still booting or
# running covers one waiting job for this long, so the next pass does not launch
# another worker for the same job.
claim_grace_seconds = 300
# Optional, default 0 (off). A waiting job counts as demand for a
# launch only after it has waited this long, so persistent runners can absorb short
# waits. Forgejo, not ci-burst, decides which matching job a started worker claims.
min_queue_wait_seconds = 0

[aws]
region = "eu-central-1"
launch_template_name = "example-ci-burst-runner"
launch_template_version = 3
# Optional, ordered, at most four. Each type multiplies every candidate into one
# pool; docs/configuration.md has the instance type rule.
instance_types = ["m8g.xlarge", "m7g.xlarge"]
# Optional, 0..99, default 0. A listed type this many percent cheaper than the
# first goes first; needs at least two types.
prefer_cheaper_by_percent = 0
# Optional, at most eight types that are no candidates of a new launch; export
# reports when one is cheaper. See docs/configuration.md "Watch a type".
# watch_instance_types = ["m6g.xlarge"]
# watch_saving_percent = 5
max_spot_price = "0.1200"
max_lifetime_seconds = 3600
# Omit it when the AWS keys come from environment variables.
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
[configuration.md](configuration.md) owns the allowed range of each `controller`
setting.

`controller.max_instances` is optional: it bounds the owned fleet and defaults to
`1`, so a deployment that omits it keeps the original one-slot behaviour. Raise
it only after one burst is understood; the allowance still caps every batch.
Before you raise it, multiply the value by the vCPUs of the template's instance
type and add other Spot use in the account. The provider refuses a launch above
the Spot vCPU quota of the Region.
In a large fleet, the allowance, this quota and `controller.pass_deadline_seconds`
limit launches: they go one after another, and the next pass continues. One
`export` run starts no first console read after 120 seconds, and the
[report](panel.md) refuses more than 100,000 launches in 30 days.
[Fleet size and fan-out](admission.md#fleet-size-and-fan-out) owns the admission
rule.

`controller.pass_deadline_seconds` is optional: it bounds one `apply` pass, in
seconds, and defaults to `240`. The pass budget is not the worker lifetime:
`apply` admits only when
`aws.max_lifetime_seconds` is `3600`, the lifetime `deploy/runner/bootstrap.sh`
arms on the instance (`WORKER_LIFETIME_MISMATCH` otherwise).
[Scheduler, cleanup and rollback](scheduling.md#scheduler-cleanup-and-rollback)
owns the full relation to the systemd unit and the transport timeouts.

`controller.claim_grace_seconds` is optional: it is how long a launch covers one
waiting job. It defaults to `300`, the claim window of the worker bootstrap. A
value outside the allowed range is refused as `CONFIG_INVALID`; there is no off
value.
[Claim grace](admission.md#claim-grace) owns the rule.

`controller.min_queue_wait_seconds` is optional and defaults to `0` (off). `300`
is the production suggestion. The controller measures the
wait from the first `apply` pass that saw the job (a resolution of 60 seconds) and
keeps those times in `queue-seen.json` beside the ledger, so a restart keeps them;
`plan` never writes it. [configuration.md](configuration.md) owns the rule.

`budget.allowance` caps tracked spend in the anchored window.
`budget.incidental_per_hour` is the estimated non-compute cost of one
instance-hour, added to tracked cost, and defaults to zero (compute only).
`budget.non_compute_allowance` is not spend: it is the buffer added to every live
worker's forward commitment. A cost setting edit applies to new admissions and
never reprices an operation already admitted; a raised `aws.max_spot_price` is
the one exception, because it may raise the forward commitment of a live
operation.
[Cost tracking and the allowance](costs.md#cost-tracking-and-the-allowance)
owns the formulas and the reconciliation with the provider bill.

Start with the one candidate the scaling policy authorizes. An optional
`aws.instance_types` list multiplies that candidate over several types, and
when it is present its order is the priority: workers start on the first listed
type and a later type is used only after a capacity rejection. The exception is
[`aws.prefer_cheaper_by_percent`](configuration.md#prefer-a-cheaper-type), which
can move a clearly cheaper type to the front. The template's
own type is then the reference for the type rule and the default when the list is absent; it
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

### Change the deployment name

The deployment name is the ownership scope of every frozen launch request, so
`apply` refuses with `SCOPE_CHANGED` while any operation started under the old
name is still nonterminal. Rename in this order:

1. [Drain the old scope](#drain-the-old-scope), then stop the `apply` timer and wait
   until its service is inactive.
2. Change `deployment` in the TOML and in every attached policy, put the allowance
   back, then start the `apply` timer.

The ledger keeps the old rows as history and settled cost; new operations append
their own rows under the new name. A rename with outstanding intent launches
nothing and changes nothing, so clean up the old scope first.

### Drain the old scope

Do this before a new deployment name, Region or account. Keep the `apply` timer running:
only `apply` closes the operation of a worker that ended. Without it, `status` lists
that operation for ever.

1. Set `budget.allowance = "0.000001"` in the TOML. `apply` then starts no new launch and
   still records the workers that end. It can still complete a launch that it had begun.
2. Run `status` until every operation is `terminal` or `failed`. Resolve every
   unresolved intent ([`close-intent`](troubleshooting.md#close-an-unresolved-launch)).
   Do not edit, retag or delete the ledger rows.
3. Confirm that `reap` has nothing left to terminate.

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

- every configured instance type is offered in every configured zone and meets
  the [instance type rule](configuration.md#instance-type-rule), read from
  `VCpuInfo.DefaultVCpus`, `MemoryInfo.SizeInMiB` and the supported
  architectures
  (`instance_type_not_offered`, `instance_type_shape_mismatch`,
  `image_architecture_unsupported`). A failed read of the types, offerings or
  images, or a missing vCPU, memory or architecture fact, is
  `instance_types_unavailable` and exits 3. The check's operator identity
  therefore also needs `ec2:DescribeInstanceTypes` and
  `ec2:DescribeInstanceTypeOfferings`;
- every configured template version exists and still satisfies the controller's
  own template contract — a literal `ImageId`, an `InstanceType` and
  `InstanceInitiatedShutdownBehavior = terminate` — and reports the image,
  instance type, shutdown behaviour and bootstrap presence the controller will
  launch;
- every configured template version requires IMDSv2
  (`template_imdsv2_not_required`, also when the template leaves `HttpTokens` to
  the account or image default) and does not set a hop limit above 1
  (`template_metadata_hop_limit_above_one`). An absent hop limit is reported as
  `null` and is not drift, but an account or image default can then exceed 1, so
  set it;
- the root volume is deleted with the worker
  (`root_volume_not_deleted_on_termination`). A template mapping for the root
  device must set `DeleteOnTermination` to `true`. Without such a mapping the
  image's own value applies and is the one compared. The image also names the root
  device, so this check always needs `ec2:DescribeImages`; an unreadable image or
  an image without that value is `root_volume_read_unavailable` and exits 3;
- the pinned version's user data still matches
  `deploy/runner/bootstrap.sh` byte for byte, with `[forgejo].base_url` and
  `[worker].labels`, in its order, in place of the placeholders and trailing newlines
  aside (`template_bootstrap_drift`);
- every configured candidate's subnet exists in that zone and Region, and its
  route table (or the VPC's main route table) has an active IPv4 default route
  (`0.0.0.0/0`); an IPv6 default route (`::/0`) does not satisfy worker egress;
- when that IPv4 default route targets a network interface or an instance, the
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
([Futile launch hold](troubleshooting.md#futile-launch-hold)). Install it only if a collector reads the directory you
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
collector reads elsewhere. [Worker evidence](observation.md#worker-evidence)
owns the event schema, the metric names and the bounds.

The registration prune is optional too: it deletes the offline registrations that
ended workers leave behind ([Prune runner registrations](observation.md#prune-runner-registrations)
owns the rule). Its token can delete a runner, so it is never the queue token: use a
dedicated Forgejo bot account that administers this one repository, with a
`write:repository` token in its own token file, and set
`[registration_cleanup].token_file = "/etc/ci-burst/forgejo-registrations.token"`
(or keep `token_env` for compatibility):

```sh
install -o root -g 10001 -m 0640 forgejo-registrations.token /etc/ci-burst/forgejo-registrations.token
install -o root -g root -m 0644 deploy/ci-burst-prune.service /etc/systemd/system/
install -o root -g root -m 0644 deploy/ci-burst-prune.timer   /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now ci-burst-prune.timer
```

The unit ships as a dry run. Read one report in `journalctl -u ci-burst-prune.service`,
then add `Environment=CI_BURST_PRUNE_ARGS=--apply` under `[Service]` with
`systemctl edit ci-burst-prune.service`.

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
[container.md](container.md) § "Run one command manually":

```sh
podman run --rm --init --network ci-burst --name ci-burst-manual --read-only \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m \
  --volume /etc/ci-burst/deployment.toml:/etc/ci-burst/deployment.toml:ro \
  --volume /var/lib/ci-burst:/var/lib/ci-burst:rw \
  --volume /var/lib/ci-burst-pause:/var/lib/ci-burst-pause:ro \
  --volume /etc/ci-burst/aws-scaling:/etc/ci-burst/aws:ro \
  --volume /etc/ci-burst/forgejo.token:/etc/ci-burst/forgejo.token:ro \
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
2. with an operator identity, not the scaler key, launch one canary instance carrying **all** the ownership tags: `ci-burst:managed=true`,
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
Forgejo. With the same read token
([Qualifying live support](contracts.md#qualifying-live-support)):

1. confirm the endpoint returns the documented shape for your repository,
   including the mandatory `labels` filter and `null` for no match;
2. observe one known waiting job and one running job, and check that `plan`
   classifies them as demand and assigned. Dependency-blocked work cannot be
   part of this evidence: the endpoint does not list it
   ([Queue contract](contracts.md#queue-contract));
3. record that evidence beside the deployment — timestamps, job names and the
   `plan` output — not in this repository;
4. only then set `qualification = "live-verified"` and reinstall the TOML on
   both hosts.

Re-qualify live after a Forgejo or runner upgrade; a new contract identifier is
needed only when the response shape changes
([Qualifying live support](contracts.md#qualifying-live-support)).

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
journalctl -u ci-burst-apply.service -f     # one indented JSON document per run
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
| `FORGEJO_TOKEN_MISSING` | the configured token variable or mounted token file is missing or empty |
| `FORGEJO_TOKEN_INVALID` | the token holds a space, a line break or another character that is not printable ASCII, or the token file is not a safe regular file |
| `FORGEJO_CONTRACT_UNQUALIFIED` | `qualification` is still `fixtures-only`; `apply` is refused |
| `WORKER_LIFETIME_MISMATCH` | `aws.max_lifetime_seconds` is not `3600`, the lifetime the worker bootstrap arms; the controller refuses `apply` before it takes the writer lock or opens the ledger |
| `FORGEJO_UNEXPECTED_SHAPE` | the endpoint returned something other than an array or `null` |
| `AWS_SDK_UNAVAILABLE` | the `boto3` runtime dependency is not installed in the command's environment |
| `AWS_REFUSED` | the identity lacks a permission, or a condition (tag, template, subnet) does not match |
| `AWS_CREDENTIALS_UNAVAILABLE` | the SDK could not resolve the profile or its credentials (for example an unknown profile, missing credentials or a malformed shared config); the requested AWS operation was not sent, and the detail is the error class only |
| `AWS_SETUP_FAILED` | the SDK could not be imported, configured or build the session or a client for another reason; the requested AWS operation was not sent, and the detail is the error class only |
| `AWS_UNCERTAIN` | the provider outcome is unknown; the recorded client token resumes the same operation for 900 seconds, and [`close-intent`](troubleshooting.md#close-an-unresolved-launch) closes one that left no instance |
| `AWS_INVENTORY_INCOMPLETE` | the inventory response is not a complete, parseable result; no operation is settled and no replacement is admitted |
| `UNRECORDED_OWNED_INSTANCE`, `OWNERSHIP_TAGS_MISSING`, `OPERATION_TAG_INVALID` | an owned instance needs reconciliation before another launch |
| `spot_price_above_cap`, `spot_price_stale` | the price evidence is above `max_spot_price` or older than `price_max_age_seconds` |

`status` prints the recorded operations, the budget and the cloud inventory
without mutating anything. It does not print the last decision; the journal of the
unit that made it does. A refused cleanup stays visible and does not free its slot; a
termination request is not evidence that the instance is gone.
