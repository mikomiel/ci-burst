# Configuration

Part of the [operator contract](operations.md).

Configuration is one TOML file. It carries product input, never a credential;
the Forgejo token is read from the environment variable named by
`forgejo.token_env` or the mounted file named by `forgejo.token_file`, and AWS
uses the SDK credential chain. Edit it by hand, or change one of four settings
with [the settings command](panel.md#change-a-setting).

```toml
deployment = "example-ci-burst"

[forgejo]
base_url = "https://forgejo.example"
repository = "example-owner/example-repository"
token_env = "CI_BURST_FORGEJO_TOKEN"  # or token_file = "/etc/ci-burst/forgejo.token"
contract = "forgejo-17.0.1-runners-jobs"
qualification = "fixtures-only"

[worker]
# The publish command fills this list into the worker bootstrap.
labels = ["cloud-ci:host", "aws:host", "strong-ci:host", "linux-arm64:host"]

[aws]
region = "eu-central-1"
availability_zone = "eu-central-1a"
launch_template_name = "example-ci-burst-runner"
launch_template_version = 3
max_spot_price = "0.0400"
max_lifetime_seconds = 3600

[budget]
window_seconds = 86400
allowance = "10.00"
non_compute_allowance = "0.50"

[state]
database = "state.sqlite3"
```

`[forgejo]` requires exactly one of `token_env` (an environment variable name
matching `ENV_NAME`) or `token_file`. A relative `token_file` resolves against
the configuration file directory. A token file is opened without blocking or
following a link; it must be a regular file of at most 4096 bytes with no
world-access bits (`st_mode & 0o007 == 0`, so `0600` and `0640` are accepted),
hold UTF-8 printable-ASCII token text without a space and have at most one
trailing newline stripped. Every run reads the file again. A tool that renews the
token must replace the file with an atomic rename of a regular file, not with a
changed link, as a mounted Kubernetes Secret does. A refusal names the variable or
path and never the token value. The same rules apply to `[registration_cleanup]` and are described
with its keys in [observation.md](observation.md#prune-runner-registrations).

`aws.profile` names a profile of the shared AWS files. When it is set, also to
`default`, the AWS SDK ignores `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` in the
environment. Omit the key if a wrapper supplies the credentials as variables.

Optional keys: `forgejo.timeout_seconds` (an integer in `1..60`, default `10`),
`forgejo.max_response_bytes` (an integer in `1024..64000000`, default `2000000`),
`aws.price_max_age_seconds` (an integer in `60..86400`, default `900`), `aws.profile`,
`aws.availability_zones`, `aws.instance_types` (an ordered list of at most four
type names), `aws.prefer_cheaper_by_percent` (an integer in `0..99`, default `0`,
see [Prefer a cheaper type](#prefer-a-cheaper-type)), `aws.watch_instance_types`
(at most eight type names, default empty) and `aws.watch_saving_percent` (an integer
in `1..99`, default `5`, see [Watch a type](#watch-a-type)), `controller.max_instances` (an integer of `1` or more, default `1`),
`controller.pass_deadline_seconds` (an integer in `30..290`, default `240`),
`controller.claim_grace_seconds` (an integer in `60..1800`, default `300`),
`controller.min_queue_wait_seconds` (an integer in `0..3600`, default `0`).
`budget.window_seconds` is an integer in `60..31536000`. `aws.router_instance_id` has
its own section [below](#router-instance-id). Two settings have their own page:
[`budget.incidental_per_hour`](deployment.md#5-write-the-deployment-toml) and the table
[`[registration_cleanup]`](observation.md#prune-runner-registrations).
Relative state paths resolve against the configuration file directory. Unknown
keys, floating-point money, a template-version alias, a non-`https` Forgejo URL,
a `controller` value that is not an integer in its range above, a
malformed zone-candidate list (`ZONE_CANDIDATES_INVALID`) and a malformed
instance-type list (`INSTANCE_TYPES_INVALID`) are refused.

`forgejo.base_url` is `https://`, a host name, IPv4 or bracketed IPv6 address, an
optional port and an optional path. The path takes letters, digits and `._~-` between
slashes, without a trailing slash. The publish command fills this URL and the labels into
the worker user data, which has a size limit in EC2. So `forgejo.base_url` and the
`worker.labels` joined with commas can have at most 256 bytes together.
Each label is 1 to 200 characters of letters, digits, and `._:/@-`, starting
with a letter or digit, so a Docker label such as
`docker-build:docker://docker.io/library/node:24-trixie@sha256:<64 hex>` is
accepted.

`controller.claim_grace_seconds` is how long a recent launch covers one waiting job
([Claim grace](admission.md#claim-grace)), so a job that arrives within this time can
wait for that worker. To choose it, read `<seconds>` in the `STEP register up=<seconds>s`
console line of several of your own workers: it is the time from boot until the
registration succeeded. Add the time from the launch request to the boot and one `apply`
interval as margin, and stay above the slowest worker; too low a value can start a
second worker for the same job.

`controller.min_queue_wait_seconds` holds a job back from a launch until it has
waited that many seconds in the Forgejo queue, so persistent runners can absorb a
short wait. Forgejo gives a job no queued-at time, so the controller measures the
wait from the first pass that saw it (a resolution of one `apply` interval, about
60 seconds). `apply` keeps those times in `queue-seen.json` beside the ledger,
replaced atomically under the writer lock; `plan` never writes it. A missing,
unreadable or invalid file counts as empty, which only delays launches, and the
pass reports `queue_seen_reset`; a file that cannot be written refuses the pass
(`QUEUE_SEEN_UNWRITABLE`). `demand` counts the jobs that have waited long enough
and `queue_wait_held` the rest; with none old enough the decision waits with
`queue_wait_not_reached`. With the default `0` the file is not read or written
and no field is added. Above `0`, the loader refuses a `state.database` named
`queue-seen.json`, and `plan` and `apply` refuse a ledger path that resolves to it
before they open or write anything (`CONFIG_INVALID`). The hold is meant to lower, on
average, the launches that short waits cause. It does not guarantee fewer launches in
every sequence: a persistent runner that takes a long job can leave short jobs to age
into demand.

## Notifications

The optional tables `[notify.apprise]` (`url_file`), `[notify.ntfy]` (`url_file`, optional
`token_file`) and `[notify.pushover]` (`token_file`, `user_file`) make `export` send
[notifications](notifications.md). Each value is an absolute path of a file. A release from before
these tables refuses the whole file (`CONFIG_INVALID`), so update every host that reads it before
you add one, and remove them before you go back.

## Router instance id

`aws.router_instance_id` is the EC2 instance id of [the optional router](router.md):
`i-` followed by exactly 8 or 17 hexadecimal characters. With it, each `export` run reads
the state of that instance and publishes [`ci_burst_router_running`](observation.md#router).
Without it, nothing is read and nothing is published. The key does not change which
workers start.

```toml
[aws]
router_instance_id = "i-0123456789abcdef0"
```

A release from before this key refuses the whole file (`CONFIG_INVALID`, unknown key).
Then `apply` starts no worker and `reap` ends no expired worker. So the order matters:

1. Update ci-burst on every host that reads this file, the cleanup host included.
2. Add the key.
3. Before you go back to an earlier release, remove the key on every host first.

After you [replace the router](router.md#8-replacing-or-removing-the-router), write the
new id. After you remove the router, remove the key.

## Availability-zone candidates

`aws.availability_zone` above is the original one-candidate form: the launch
template keeps the network choice. To let a capacity rejection in one zone fall
through to another, replace it with an ordered array of tables:

```toml
[aws]
region = "eu-central-1"
launch_template_name = "example-ci-burst-runner"
launch_template_version = 3
max_spot_price = "0.0400"
max_lifetime_seconds = 3600

[[aws.availability_zones]]
zone = "eu-central-1a"
subnet_id = "subnet-0123456789abcdef0"

[[aws.availability_zones]]
zone = "eu-central-1b"
subnet_id = "subnet-0123456789abcdef1"
launch_template_version = 4
```

The order is the priority. Every candidate requires `zone` and `subnet_id`; an
optional `launch_template_version` overrides the top-level version for that
candidate. A `subnet_id` is `subnet-` followed by exactly 8 or 17 hexadecimal
characters. A candidate list that is empty, repeats a zone, lacks a valid
subnet, carries an unknown key, uses a non-integer template version, names a
zone outside the configured Region, or is supplied together with
`availability_zone` is refused at load time with the stable code
`ZONE_CANDIDATES_INVALID`. Placement is static configuration: ci-burst never
discovers zones and never substitutes a zone that is not configured.

The candidate subnet is sent as the `RunInstances` request's `SubnetId`
parameter, so a template used with a candidate list must not pin network
interfaces or a subnet itself. The single-zone form sends no subnet override and
keeps the network choice in the launch template.

## Instance-type pools

Every configured candidate can be multiplied by an ordered instance-type list,
so the Region can offer more Spot capacity than one type has across its zones:

```toml
[aws]
region = "eu-central-1"
launch_template_name = "example-ci-burst-runner"
launch_template_version = 6
instance_types = ["m8g.xlarge", "m7g.xlarge"]
max_spot_price = "0.0400"
max_lifetime_seconds = 3600

[[aws.availability_zones]]
zone = "eu-central-1a"
subnet_id = "subnet-0123456789abcdef0"
```

The order is type-major and it is the priority: every zone of `m8g.xlarge`
first, then every zone of `m7g.xlarge`. Only
[`aws.prefer_cheaper_by_percent`](#prefer-a-cheaper-type) can move a type to the
front. The example lists the newer generation
first and the older one as the capacity fallback;
[deployment.md](deployment.md#5-write-the-deployment-toml) gives the rule and the
measurement that checks it. [Admission](admission.md) owns how a batch and a
capacity rejection walk that order.

The list is optional. When it is absent, the launch template's own
`InstanceType` is the only pool per candidate, which is the original behaviour.
When it is present it is authoritative, and `RunInstances` carries the selected
pool's `InstanceType` explicitly; the template's type stays required as the
default and as the reference for the type rule.

### Prefer a cheaper type

`aws.prefer_cheaper_by_percent` lets the Spot price change which type goes
first. It is off at `0`, the default. A value above `0` needs
`aws.instance_types` with at least two types, else the configuration is refused
with `CONFIG_INVALID`.

```toml
[aws]
instance_types = ["m8g.xlarge", "m7g.xlarge"]
prefer_cheaper_by_percent = 5
```

Each decision takes the lowest usable price of each type over the zones. A price
is usable when its pool is eligible. The reference is the first listed type that
has one. Another type qualifies when its price is at least that many percent
lower: exactly 5% lower qualifies at `5`, 4% lower does not. The cheapest
qualifying type goes first with all its zones, and a tie keeps the listed order.
All other types, and the zones inside each type, keep their order. A type without
a usable price does not stop another one.

With the reference at `0.0200` and the second type at `0.0190`, the second type
goes first. A capacity rejection of all its pools then leads to the first listed
type. When a type moves, `plan`, `apply` and `explain` show
`price_preference` with both types and both prices. The reservation does not
change: it follows `aws.max_spot_price`, not the price of a pool.

### Watch a type

`aws.watch_instance_types` names types that you do not use, so that you see when
one of them becomes cheaper. This is information only: a watched type is never
a candidate of a new launch. A launch that was recorded before you removed the type
from `aws.instance_types` can still go out, as for each type that you remove.

```toml
[aws]
instance_types = ["m8g.xlarge", "m7g.xlarge"]
watch_instance_types = ["m6g.xlarge"]
watch_saving_percent = 5
```

The list takes at most eight unique type names and no name from
`aws.instance_types`. It needs a non-empty `aws.instance_types`.
`aws.watch_saving_percent` needs a watch list. A wrong name, a double name or a
ninth name is refused with `INSTANCE_TYPES_INVALID`, the other cases with
`CONFIG_INVALID`.

Each `export` run reads the prices once, so the export timer is the interval.
A watched type counts as cheaper when its lowest price over the configured zones
is at least that many percent below the lowest price of the listed types.
[Observation](observation.md#spot-prices-of-watched-types) has the metrics, and
[notifications](notifications.md#events) can send a message.

Before you move a watched type to `aws.instance_types`, check its vCPU count,
memory and architecture against the [instance type rule](#instance-type-rule),
and measure how long a job takes on it. A lower hourly price does not show a
lower cost of a job.

### Instance type rule

Every configured type must have the same vCPU count as the template type and at
least its memory, and it must support the architecture of the template image. With
several template versions, this applies to each of them.
`aws.max_spot_price` applies to every type, so it also limits the price of a
larger one. The controller does not read instance-type metadata:
`scripts/check_prerequisites.py` verifies the rule and that each type is offered
in each configured zone, so drift is visible before the list is enabled.
A list that is empty,
repeats a type, names a malformed type, or holds more than four types is
refused at load time with `INSTANCE_TYPES_INVALID`. The bound exists because
every admission prices every pool: four types in three zones is twelve Spot
price reads per tick.
