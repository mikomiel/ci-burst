# Operating ci-burst

This document is the operator contract for the product source in this
repository. It does not authorize a deployment, a cloud account change or a
pilot. Read [SECURITY.md](../SECURITY.md) first.

## Scope and authority

ci-burst observes one Forgejo repository queue and decides how many AWS Spot
workers should exist, up to a configured bound. It is a capacity decision, not a
scheduler:

- Forgejo owns job assignment, dependencies, retries and CI results.
- AWS owns instance lifecycle and billing.
- ci-burst owns launch intent, ownership metadata and a conservative forward
  cost commitment.

A release publishes a semantic-version tag, the controller image and an
immutable GitHub Release. Warm worker images, deployment, and live Forgejo
qualification each have their own approval and evidence. A green validation
run establishes source behavior.

## Configuration

Configuration is one TOML file. It carries product input, never a credential;
the Forgejo token is read from the environment variable named by
`forgejo.token_env`, and AWS uses the SDK credential chain.

```toml
deployment = "example-ci-burst"

[forgejo]
base_url = "https://forgejo.example"
repository = "example-owner/example-repository"
token_env = "CI_BURST_FORGEJO_TOKEN"
contract = "forgejo-17.0.1-runners-jobs"
qualification = "fixtures-only"

[worker]
labels = ["ci-burst:host"]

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

Optional keys: `forgejo.timeout_seconds` (10), `forgejo.max_response_bytes`
(2,000,000), `aws.price_max_age_seconds` (900), `aws.profile`,
`aws.availability_zones`, `aws.instance_types` (an ordered list of at most four
type names), `controller.max_instances` (an integer in `1..12`, default `1`),
`controller.pass_deadline_seconds` (an integer in `30..290`, default `240`),
`controller.claim_grace_seconds` (an integer in `60..1800`, default `300`),
`controller.min_queue_wait_seconds` (an integer in `0..3600`, default `0`).
Relative state paths resolve against the configuration file directory. Unknown
keys, floating-point money, a template-version alias, a non-`https` Forgejo URL,
a `controller.max_instances` outside `1..12`, a
`controller.pass_deadline_seconds` outside `30..290`, a
`controller.claim_grace_seconds` outside `60..1800` or not an integer, a
`controller.min_queue_wait_seconds` outside `0..3600` or not an integer, a
malformed zone-candidate list (`ZONE_CANDIDATES_INVALID`) and a malformed
instance-type list (`INSTANCE_TYPES_INVALID`) are refused.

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

### Availability-zone candidates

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

### Instance-type pools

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
first, then every zone of `m7g.xlarge`. The example lists the newer generation
first and the older one as the capacity fallback;
[deployment.md](deployment.md#5-write-the-deployment-toml) gives the rule and the
measurement that checks it. A definite capacity rejection walks to
the next pool in that order within the same admission and operation, and a
rotation that starts inside the first type stays there until that type's pools
are exhausted. A worker always starts on the first type: a batch spreads across
its zones only, and if none of them has fresh price evidence the batch stops
with `spot_price_stale` rather than starting a later type. Without a configured
list each candidate keeps its template version's type and the batch rotates
across every eligible candidate as before.

The list is optional. When it is absent, the launch template's own
`InstanceType` is the only pool per candidate, which is the original behaviour.
When it is present it is authoritative, and `RunInstances` carries the selected
pool's `InstanceType` explicitly; the template's type stays required as the
default and as the shape reference.

Every configured type must have the template type's exact vCPU count and memory
size, and the template image must support its architecture. The controller does
not read instance-type metadata: `scripts/check_prerequisites.py` verifies that
each type is offered in each configured zone and that shape and architecture
match, so drift is visible before the list is enabled. A list that is empty,
repeats a type, names a malformed type, or holds more than four types is
refused at load time with `INSTANCE_TYPES_INVALID`. The bound exists because
every admission prices every pool: four types in three zones is twelve Spot
price reads per tick.

The source runs on Python 3.12 or newer and needs `boto3` at runtime. The
standard-library tests run without the SDK, a token or a cloud account.

## Commands

```sh
python -m ci_burst plan   --config deployment.toml   # observation only
python -m ci_burst explain --config deployment.toml [--json]  # plan in plain words
python -m ci_burst apply  --config deployment.toml   # may launch the configured fleet
python -m ci_burst status --config deployment.toml   # evidence, no mutation
python -m ci_burst export --config deployment.toml --state-file PATH --events-file PATH --metrics-file PATH
python -m ci_burst report --config deployment.toml [--format json|html] [--output PATH]  # settings, history, cost
python -m ci_burst reap   --config deployment.toml   # expired resources, no launch
python -m ci_burst reap   --config deployment.toml --apply
python -m ci_burst prune-registrations --config deployment.toml          # dry run
python -m ci_burst prune-registrations --config deployment.toml --apply  # deletes
python -m ci_burst close-intent --config deployment.toml --operation ID          # dry run
python -m ci_burst close-intent --config deployment.toml --operation ID --apply  # ledger only
```

Exit codes of these commands: `0` for a completed decision; `2` for a refusal,
which includes a provider error that a command does not turn into a decision;
`1` for a `launch_failed`, `uncertain`, `cleanup_failed`, `cleanup_degraded` or
`prune_failed` decision and for an unexpected error. A refusal is not proof that
nothing changed: `apply` records what it reconciles before it can refuse. A
cleanup pass that refused at least one owned resource is `cleanup_degraded`.
Every command prints one JSON document with stable reason codes; `explain` prints
text unless `--json`, and `report --format html` prints [a page](panel.md).
`explain` evaluates exactly what `plan` does and exits `2` when the
decision is `refused`. `ci_burst/explain.py` owns the meaning and next step of
each reason code. `plan`, `explain`,
`status`, `export` and `report` perform no cloud mutation and no ledger write; `apply` is
the only launch path; `reap` never needs Forgejo or the scaling ledger;
`prune-registrations --apply` is the only path that deletes a runner registration;
`close-intent --apply` changes one ledger row and nothing at the provider
([Close an unresolved launch](#close-an-unresolved-launch)).

## Worker evidence

The queue cannot tell you about a worker that never arrived. `export` reads the
console of the instances this deployment owns and turns the shipped first-boot
markers into two artefacts:

```sh
python -m ci_burst export --config deployment.toml --state-file PATH \
  --events-file PATH --metrics-file PATH
```

`--state-file` and `--events-file` default to `observed.json` and
`worker-events.ndjson` in `<ledger directory>/export/`: the unit's files.
A run also keeps the [configuration history](panel.md) beside the state file.

**One writer.** A set of export files (the record, the configuration history, the
event file, the metrics textfile and the collector file that the unit publishes it to) has one writer:
the shipped unit `ci-burst-export.service`. For a manual export of that set, run
`systemctl start ci-burst-export.service`; systemd runs one instance of the unit
at a time, its publication step included. When you run `ci-burst export`
outside the unit, pass your own `--state-file`, `--events-file` and
`--metrics-file`, put the state file in a directory of its own (the history is
per directory), and do not write the unit's collector file. The command does
not check this: only `--metrics-file` is required, so a run without the other two
writes the unit's record and event file. Any other sharing is unsupported, and
the guarantees of this section do not hold for it.

Each run opens the directory of each of its files to lock it and to sync a
rename into it, so the exporter must be able to read each directory as well as
write and search it. A directory it cannot read stops the run with exit 1 before
it reads or replaces any file.

Each run reads the event file without blocking and without following a link.
Only a missing event file is an empty stream; a run that cannot read an existing
one, or finds a link, a FIFO or a directory there, exits 1 before it replaces
any file.

### The event stream

One JSON object per line:

```json
{"id":"i-0123456789abcdef0:step:register","ts":"2026-11-11T16:55:17Z","deployment":"example","instance":"i-0123456789abcdef0","zone":"eu-central-1a","operation":"...","event":"step","step":"register"}
{"id":"i-0123456789abcdef0:exit:0","ts":"...","deployment":"example","instance":"i-0123456789abcdef0","zone":"eu-central-1a","operation":"...","event":"exit","rc":0}
{"id":"i-0123456789abcdef0:job-process:failed:42","ts":"...","deployment":"example","instance":"i-0123456789abcdef0","zone":"eu-central-1a","operation":"...","event":"job-process","outcome":"failed","rc":42}
{"id":"i-0123456789abcdef0:spot-interruption:terminate:ip-10-0-0-1:0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b","ts":"...","deployment":"example","instance":"i-0123456789abcdef0","zone":"eu-central-1a","operation":"...","event":"spot-interruption","reason":"spot_interruption","action":"terminate","host":"ip-10-0-0-1","runner":"0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"}
```

Every event also carries `instance_type` (for example `"m8g.xlarge"`) when the provider reports the worker's instance type; the key is absent otherwise.

`event` is `step` (a step name from the shipped script's fixed set), `exit`
(`bootstrap exiting rc=N`), `job-process` (`bootstrap one-job <outcome> rc=N`,
where `outcome` is one of `completed`, `failed` or `timeout`), `spot-interruption`
or `error`, where `kind` is one of `forgejo_ping`, `ssm_timeout`, `apt_failed`,
`register_failed` or `runner_error`. The `job-process` event and the `exit` marker
describe the worker process lifecycle and never the Forgejo job result: a runner
can exit 0 after a job that failed, so no success metric or job verdict is derived
from them and the job result stays with Forgejo. No console text is published: a
failure line contributes its kind only. The console is not a trusted channel, and
truncation is not redaction — read the raw line with the provider CLI when you
need it.

The shipped step names are `mount-options`, `register`, `claim-timeout` and `job`.
`claim-timeout` is the expected end of a worker that took no job. The bootstrap
prints it once, when its claim window passes without a task (see
[runner-setup.md § The claim window](runner-setup.md#the-claim-window)). It is
published as one `step` event with the same identity form as every other step
(`<instance>:step:claim-timeout`), and it carries no console text. No `job` step
and no `job-process` event follow it, because no job attempt happened, and the
`exit` event for that worker carries `rc=0`. The marker is not an `error` kind,
not a registration failure and not a job result. A worker that printed
`register` and then `claim-timeout` counts as registered once and never as
unregistered. The marker does not finish the record: the instance stays a
candidate until a read observed it `terminated` or `stopped` and the record holds
an exit marker, or until the provider no longer lists it. A runner can
also exit 0 after a job that failed, so tell an idle worker from a finished one
by this step and the missing `job-process` event, never by `rc=0` alone.

### The Spot interruption marker

The worker's bootstrap reads the two-minute Spot interruption notice and, on the
notice, prints one fixed marker to its console and then tries to end its one
job within a bounded window; the `spot-interruption` event above is that
marker. It carries four validated values:
`reason`, the constant `spot_interruption` that a consumer filters on; `action`,
the notice's own value (`terminate`, `stop`, `hibernate`, or `unknown` when the
notice body has no documented action); `host`, the worker's hostname; and
`runner`, the registration id captured at registration (`null` when the worker
could not capture it). Nothing else from the line is copied.

`host` is the value the job's own `forgejo-ci-attribution` line records as
`host=`, so a consumer that has that line can join the marker to a run and a job
without a provider call. `runner` is the registration id, so the same join can be
made from a runner registration when attribution is missing; it is not a job
identity, because a Forgejo job record carries no runner field. The marker is
evidence that the notice was observed and that a signal delivery was attempted;
it is not proof that the worker or the job ended, and it is never a job
result. Like
every line in this file it comes from the console, which no party is trusted to
write, so treat a marker as one input among the job's, not as proof on its own.

A missing marker proves nothing: it does not show that the loss was not a Spot
reclaim. The worker's record shows how far the reads got. A `console` value of
`failed` or `empty` means that the last read gave no text. A `state` other than
`terminated` or `stopped` means that no read saw the worker after its end.

The notice is read by the bootstrap as root because the job account is denied the
metadata service, and the watcher starts after registration, so a notice during
registration is not observed. A worker that cannot read the notice behaves as
before: the instance lifetime and the job timeout still bound it, and no marker
is written. The watcher prints the marker once and then keeps trying to signal
the runner for up to two minutes, because it starts before the job does.

The file is replaced atomically on each run rather than appended to in place, so
a collector must open it by path and must not hold a descriptor across runs; that
rewrite is also what makes rotation and the size bound possible.

Delivery is at least once. `id` is derived from the instance and the marker, so
a repeat after a crash between publishing an event and saving the dedupe record
carries the same identity and a consumer can drop it. `export` publishes the
events, then saves the dedupe record before it replaces the textfile. A run that
cannot write the textfile keeps the record that it saved, so the next run does
not emit those events again. The dedupe record keeps what was
already emitted and is pruned after seven days; deleting it loses the history and
the cumulative counters. It can change a decision in one way only: `apply` and
`plan` read the record as a brake after repeated futile launches (§ Futile launch
hold).

### The metrics textfile

Every series carries the deployment label. `ci_burst_worker_launches_total`,
`ci_burst_worker_registered_total` and `ci_burst_worker_unregistered_total` are
cumulative counters kept separately from the expiring per-instance records, so
they do not fall when an instance ages out of the provider's record window or
when a record is pruned. `export` saves the record, which holds the totals,
before it replaces the textfile, so a textfile never carries a total that the
record lacks, and that holds for a collector that reads `--metrics-file` itself
as well as for the shipped unit. Only a lost, damaged or unreadable dedupe
record (deleted, or replaced by `export` because it cannot read or load it)
restarts a counter. `export` reads the record once per run, without blocking and
without following a link, and treats a read that fails, even for a moment, a
link or a FIFO as a damaged record, which it replaces.
After such a reset the textfile of an earlier run can hold higher totals until a
run replaces it.
`ci_burst_worker_unregistered_total` counts a worker
without the registration marker in two cases: its console showed an exit marker,
or a read observed it `terminated` or `stopped`, the provider no longer lists it
and its last read is more than one hour old. The second case is late by design:
EC2 can publish a console several minutes after the end of the worker, it lists a
terminated instance for up to about one hour, and its inventory is eventually
consistent. Evidence observed once is never un-learned by a later empty console.
A worker that was already counted as unregistered and then shows a registration
is counted as registered as well, because a counter cannot go down.
A worker that vanished before a read observed a final state or an exit marker is
in neither counter, if it showed no registration. `ci_burst_spend_micros`, `ci_burst_committed_micros`,
`ci_burst_allowance_micros` and `ci_burst_remaining_micros` come from the
read-only ledger, are gauges in micro-units, and are omitted — with a
`ledger_omitted` note in the JSON result — when it cannot be read.
`ci_burst_export_last_run_timestamp_seconds` is what a consumer uses to detect a
stopped exporter, and a consumer sees a new value only after the textfile reaches
the collector. `export` saves the dedupe record, then replaces the textfile at
`--metrics-file`, then advances the record's modification time, which is the
heartbeat that `apply` reads (§ Futile launch hold). A run that cannot save the
record exits 1 before it replaces the textfile. A run that cannot replace the
textfile keeps the record that it saved, under the modification time of the
record that it read, or the epoch when it read none, and exits 1. Either way the
record is not refreshed, so it ages, and the failed unit shows it. In the shipped unit,
`--metrics-file` is in the state directory and `ExecStartPost` publishes the
textfile into the collector's directory. systemd runs `ExecStartPost` only after
`export` exits 0, so a failed run publishes nothing: the collector's timestamp
does not advance. A unit that fails at the publication has already advanced the
record's modification time, and the collector's timestamp does not advance
either. Where `--metrics-file` names the collector's own file (direct mode, as in
the commands above), the collector reads each textfile as soon as `export`
replaces it, and a textfile that it has read never carries a total that a later
run lowers: the record already holds it. A run that read its record and then
stops after it replaced the textfile, or cannot replace it, leaves the record
level with the textfile or ahead of it, under the modification time that it read,
and a later run writes totals that are not lower, even when an instance has left
the provider's inventory in between. A run that could not read its record
restarts the counters, as for a deleted record (see above), and saves the new
record under the epoch.

### Bounds

| Bound | Value |
| --- | --- |
| console reads per run | 16, over the records that can still carry new evidence |
| non-terminal owned instances | above `controller.max_instances`: reported with `above_configured_limit` |
| unfinished live workers per run | refused above 16 (`console_read_cap_exceeded`) |
| bytes read per console | the last 64 KiB |
| error kinds per instance | 3 |
| published console text | none |
| event file | rotated at 4 MiB |
| dedupe record | pruned after 7 days |

The table above bounds one export run. The controller has a separate bound:
`controller.pass_deadline_seconds` (30..290, default 240) caps one `apply`
pass, including its provider reads. A pass that reaches it returns `refused`
with `pass_deadline_exceeded` and a `phases_deferred` list, with headroom below
the unit's `TimeoutStartSec`; a read already in flight is allowed to return and
the next check reports the overrun. `reap`, `status` and `export` do not take
it. § Scheduler, cleanup and rollback owns the full relation.

A terminated worker keeps its ownership tags for about an hour after termination,
so a busy fleet legitimately shows many terminal records at once. A record is
read again only while its console can still change. A record is finished, and
never read again, when a read observed the worker `terminated` or `stopped` and
the record holds an exit marker. Neither fact is sufficient alone: the bootstrap
can finish while the instance and its console carry on, and EC2 publishes the
console of a worker some minutes after its end. An ended worker without an exit
marker (its console is late, or it was reclaimed) is a candidate in each run
while the provider lists it, and is read when the budget allows. Such a read
updates only the read time and the state, and publishes only new markers: the
zone, type and operation stay as the first final read saw them. A published exit
marker counts too, so a damaged or future-dated record whose exit code the loader
cleared is finished: its console is not read again and it stays no evidence.
A first read is a worker that no read has seen ended; every other candidate is
a repeated read, whatever its state now. First reads go first, as on the release
that finished a record on its first final read: live workers, whose consoles
still grow, then terminated ones, each in provider order. A `stopped` worker
counts as live for its first read in that state. Repeated reads take only the
capacity that first reads leave, oldest read first, one at a time, and all
within 20 seconds of their start (on a monotonic clock): a read still in flight
then is abandoned, and the rest waits for a later run. The run publishes its first reads before it
makes any repeated read, so a refused or slow repeated read, or a run that the
unit stops meanwhile, costs nothing that the first reads found; each repeated
read is published as it is made. If the provider refuses or does not answer one in time, the run dates the record as read
(`seen`), so that worker goes to the back of the queue, and notes
`console_retry_failed`. Nothing in the repeated reads changes the run's result:
a failure there is logged and noted, and the run still exits as it would have
without them, so the unit publishes the metrics. A run lasts at most 20 seconds
longer than without repeated reads; the export unit allows 240. Without a new ended worker, no ended worker is deferred
on every run. A steady inflow of newly ended workers can still defer an
already-read one until the provider drops it, and it is then counted under the
one-hour rule.

A run whose unfinished non-terminal candidates fit within the budget but whose
candidate list exceeds it defers the surplus terminal history with the note
`console_read_deferred`, and a later run picks it up while it is still visible.
Above that budget the run refuses instead, because live evidence cannot be
covered in one run. A deferred run is partial observation: the note is the
signal, and the run must not be read as complete evidence.

Each console is read by its own call, so one refused read costs only that worker:
the run publishes the others and notes `console_read_failed` and
`console_read_deferred`. No first read starts 120 seconds or more after the first
one, so stalled reads do not use up the start timeout of the unit; the workers
left wait for a later run (`console_read_deferred`). When no first read answers, the run refuses and writes
nothing, so the record ages and a provider outage is not reported as a quiet
fleet. Each worker's record holds in `console` what its last read gave: `read`
(text), `empty` (no text) or `failed` (refused, or a repeated read that did not
answer in time). A worker that no read ever answered has no record.

The read budget is independent of the admission ceiling. A deployment running
more non-terminal owned workers than its configured `controller.max_instances`
is a supported drain, not a refusal: the run reports `above_configured_limit` and
still writes both artefacts. `shutting-down`, `stopping` and `stopped` still
occupy a slot, so the count matches the controller's. The only refusal is the
read budget itself: when more than 16 unfinished non-terminal workers are
candidates, live evidence cannot be covered in one run and the command refuses
(`console_read_cap_exceeded`, exit 2, nothing written).

An instance without the ownership tags — a hand-launched canary — is invisible
here on purpose; read its console directly with the provider CLI instead.

What the command reads from the provider, the ledger and its record is validated
before it is published. An ownership tag that is not one this deployment generated
is omitted; a record or an instance key that no longer matches the schema is
dropped (`state_rebuilt` in the result), but a damaged registration value does not
drop its record (below); a record with no usable retention timestamp is dropped
rather than kept forever; a ledger state outside the ledger's own vocabulary is
counted as `invalid` (`ledger_state_unknown`). None of those is a failure: derived
evidence that cannot be validated is discarded, not published.

The event file is the command's own output, and its earlier lines are not checked
again. Each run replaces the file whole, so an interrupted run leaves no partial
line, and carries those lines forward as they are until the size bound drops the
oldest. Do not edit the file by hand.

The same rule covers the decoding of the record. `export` refuses a record file
that holds `NaN`, `Infinity` or `-Infinity`, or in which a JSON object names a
member twice, at any level. It writes neither. It drops such a file whole and
notes `state_rebuilt`, so the emitted history and the cumulative counters start
again, as when the record is deleted, and the run reads again the consoles that
it selects within its read budget. The launch hold reads the same file with the
same two refusals (§ Futile launch hold), so `export` carries no record over from
a file that the hold would call `malformed` for either reason. A loader that kept
the last value of a repeat could keep a futile record in place of a registered
one, skip its finished console and rewrite the file with a fresh heartbeat.

A record whose registration evidence is damaged stays in the file. The hold
decides `registered` or `futile` from the `registered` flag, the `steps` and
`emitted` lists, `job_process` and `spot_interruption`. Damage is a key that is
absent, or a value that `export` cannot keep: a `job_process` whose outcome and
status disagree, a `spot_interruption` of a shape that `export` does not write, a
`steps` or `emitted` list with an element that is not text, or a `registered` flag
that is not true or false.
The hold refuses such a file (§ Futile launch hold). `export` keeps the record
with its valid values, its emitted markers and its counted flags, so no counter
counts the launch, or what a flag already counts, again, and no marker that was
emitted is emitted again. It reads a `registered` flag that is not true or false
as true when Python counts the value as true, as before. A record file that an
older version wrote lacks the keys that the version did not write yet, and the
same rule covers it.

A published marker in `emitted` (the registration step, a later step, a job outcome
or a Spot notice) is registration evidence too, for `export` and for the hold, so a
registration survives the loss of its own field. A record whose registration step
was published is registered and counted.

When the record shows no registration evidence, `export` also clears its
exit marker, if it has one, and notes `state_rebuilt`. A worker that has ended is not read again,
so with the marker the record would be a futile launch that nobody observed.
Without it, the hold reads the record as no evidence. When registration evidence
survives, the worker stays registered and the record keeps its exit marker.

While the provider lists a worker that had not ended, the run reads its console
again within its read budget. That read can fill the keys and supply the exit
marker again. The limit is a record that lost its only registration marker and its
published marker: it is no evidence, and three other futile workers can still hold, because
lost evidence cannot be recovered.

Some repairs are not damage. A Spot notice whose registration identifier `export`
normalises, and a `steps` list from which it removes a name outside the
vocabulary, keep the evidence that they carry. A bad `state`, `operation` or
`exit_code` becomes null, and the record stays. The hold reads that value as no
evidence for the record, so the repaired record cannot count as a futile launch.

`export` keeps a record that is dated after the clock, with its registration and
its emitted markers, and drops its exit marker: the date is wrong, and a futile
record would otherwise outrank the workers that are read before the clock reaches
it. The hold reads that file as `malformed`, so it is open,
until the clock reaches the date or a console read of a worker that has not
finished dates the record again. After a backward clock step, the hold is open
for at most the size of that step. The same holds for `ended`: a read after the
step keeps it, and the hold reads the file as `malformed` until the clock passes
it. Retention counts from the date, so a finished
record that damage dated far ahead keeps the hold open until that date or until
the file is deleted.

The command never calls Forgejo and never mutates a resource, so it keeps working
when the queue or the admission path is the thing that is broken.

### Fleet snapshot

`apply` also records one bounded registration snapshot per pass. It reads
`GET /api/v1/repos/{owner}/{repo}/actions/runners` with the same owner-scoped
token as the queue and reports `running_attempts` (running jobs whose labels the
worker supports, from the same queue response), `active_registrations` and
`offline_registrations` (ephemeral registrations only), and
`idle_registrations = max(0, active - running)`.

Forgejo reports each registration as `active`, `idle` or `offline`. A connected
runner is `active` or `idle`: `active` had task activity in the last ten
seconds, and `idle` had none. Both count in `active_registrations`. An `offline`
runner counts in `offline_registrations`. No registration counts twice.
`idle_registrations` is still the estimate above. It is not the number of
registrations that Forgejo reports as `idle`, and no metric is added for that
status.

Any status other than these three refuses the whole read with
`FORGEJO_RUNNERS_UNKNOWN_STATUS`. A status that is not a string, and a missing
status, are refused the same way. A response that is not JSON, or that the JSON
decoder cannot read, is refused with `FORGEJO_RUNNERS_INVALID_JSON`.
The snapshot is then unavailable for that pass, as for any refused read, and is
never a zero count. The detail gives only the zero-based position of the
registration in the list, for example `runner 2 status is not recognized`; no
part of the value is echoed. The match is exact, so `Idle` is refused.

A runner sends its labels after it registers. Until then Forgejo reports
`"labels": null`, and a runner that ends in between keeps that value. Such a
registration counts by its status, and `prune-registrations` treats it as any
other. A missing `labels` key, or any other value that is not a list of names,
refuses the whole read with `FORGEJO_RUNNERS_UNEXPECTED_SHAPE`.

The two endpoints are read separately and are not atomic: the snapshot can show
more running attempts than active registrations, and the result then carries a
note rather than a negative estimate. The registrations are the repository's,
not this deployment's: a persistent runner on the same repository is excluded
from the ephemeral counts, while the queue counts still include every job with
the supported labels. Nothing here links a registration to a job attempt or
claims an assignment; the job result remains Forgejo's.

The controller writes the counts to the ledger (`fleet_observations`, added in schema 4,
one row per successful pass, pruned after seven days) and keeps the previous
pass when the read fails. It reads the snapshot only after the admission
decision is fixed, and after the launch when the pass launches; it skips the
read when the remaining pass budget is below the configured Forgejo timeout.
Either case reports `fleet.available: false` and never changes the decision. `status` prints the
newest row. `export` emits `ci_burst_fleet_active_registrations`,
`ci_burst_fleet_running_attempts` and `ci_burst_fleet_idle_registrations` as
gauges, plus `ci_burst_fleet_observation_timestamp_seconds`; a snapshot older
than fifteen minutes is not published as current (`fleet_stale` in the result)
and only its timestamp remains, so an alert can fire on staleness itself.

### Prune runner registrations

Forgejo 17.0.1 removes an ephemeral registration only after its runner ran a job,
so a worker that ends without one leaves an `offline` registration for ever.
`prune-registrations` deletes those. It is its own job, timer and write token, so
`apply` never holds a token that can delete a runner. It is off until the table
exists; [deployment.md](deployment.md#6-install-the-units) installs it.

```toml
[registration_cleanup]
token_env = "CI_BURST_REGISTRATION_TOKEN"  # required; not forgejo.token_env
cap = 20                                   # 1 to 100 deletions per run
margin_seconds = 600                       # 300 to 3600, added to the worker lifetime
```

A runner name is never an identity: a worker on a reused address registers under
its predecessor's name. A registration is its id and uuid, and its age is the time
this job first saw that id, kept in `registrations.json` beside the ledger. A
candidate is ephemeral, offline, named `burst-...`, and first seen at least
`WORKER_LIFETIME_SECONDS` (3600) plus `margin_seconds` ago. A worker alive at first
sight ends within the lifetime (the bootstrap arms a hard stop and `reap` terminates
expired instances), and a reused name or an id with another uuid starts a new clock.
The rule assumes that a worker that has already started created every `burst-`
registration, so do not enable `[registration_cleanup]` with pre-created runner
credentials: a credential created ahead of launch can age past the threshold before
its worker starts ([runner-setup.md](runner-setup.md#alternative-pre-registered-runner-credentials)).
With the table, the loader refuses a `state.database` named `registrations.json`.

Without `--apply` the job deletes nothing and reports `would_delete`. With it, the
job reads each candidate again by id, oldest first, up to `cap`, and deletes it only
when the id and uuid are unchanged and the rule still holds; a 404 means it is gone.
A refusal about one registration goes to `failed` and the job goes on to the next;
the failed registration still counts against `cap`. A refusal that every request
would meet ends the run: a missing or invalid token, HTTP 401 or 403, or
`FORGEJO_UNAVAILABLE`. Any entry in `failed` makes the decision `prune_failed`.

The result carries `decision` (`disabled`, `planned`, `pruned` or `prune_failed`,
which exits `1`), `apply`, `listed`, `tracked`, `candidates`, `would_delete`,
`deleted`, `skipped` (id to `gone`, `id_mismatch`, `uuid_changed` or `not_eligible`),
`failed` (id to the refusal) and `state_reset`. A refused list read exits `2` and
leaves the state file alone. Two more refusals exit `2` before any request or write:
a state file that resolves to the ledger, and `--apply` while `token_env` holds the
same token as `forgejo.token_env`. A missing or unreadable state file starts every
clock again (`state_reset: true`), which only delays a deletion.

When the job is off, delete a registration by hand in the repository's Actions
runner settings, or with `DELETE /api/v1/repos/{owner}/{repo}/actions/runners/{id}`,
only after its worker ended.


## Queue contract

The qualified contract is `forgejo-17.0.1-runners-jobs`:
`GET /api/v1/repos/{owner}/{repo}/actions/runners/jobs`, authenticated with
the operator's token, returning one JSON array of `ActionRunJob` records.

A record is eligible demand only when:

- its `status` is `waiting`, whatever its `needs` array says;
- its complete `runs_on` set is supported by the configured worker labels;
- its `handle` is present, and repeated records for that attempt agree.

Records with `running`, `success`, `failure`, `cancelled` or `skipped` do not
contribute, and a `blocked` record is counted but is never eligible demand. Any
status outside those and `waiting`, a missing required field, a non-array
payload other than `null`, invalid JSON, a response above the size bound or an
unreadable request makes demand unavailable rather than zero. The contract
defines no pagination, so one response is the complete queue for that
repository.

`needs` is metadata, not a dependency signal. The server fills it from the
workflow and leaves it populated after the dependency has succeeded, so an
empty-`needs` rule would hide every dependent job forever. A record without the
`needs` key is still refused: absent dependency metadata is an unexpected
shape, and it is not an empty queue.

**Dependency-blocked work is not listed.** This endpoint answers with the jobs a
runner with these labels may take and the ones already assigned; a job whose
dependencies are unfinished is not in that set. Measured on `forgejo
17.0.1+gitea-1.22.0` (`mikolajm/ai-agents` run 25399, 2026-11-10T20:33Z): the
run reported three `blocked` jobs (`route`, `c1`, `c2`, all `homelab`), and the
label-filtered response returned only one `running` record. `status` `blocked`
is therefore accepted and counted defensively — a server that starts returning
it is not treated as an unknown status — but no live record has been observed
and a deployment cannot qualify against one.

The `labels` query is mandatory, not an optimisation: the server applies no
label filter when it is absent and admits every waiting or running job in the
repository. The adapter sends the worker's bare label names (the part before the
executor suffix, so `strong-ci` for `strong-ci:host`) and reads `null` as an
empty queue, because the server marshals an empty selection — a filter that
matches nothing, or no waiting or running job at all — as `null`. The filter is
a union prefilter, so a job selected by one shared label is still compared
against its complete `runs_on` set above; it never substitutes for that
comparison.

Attempts are deduplicated by `handle`. A retry is a new handle and remains
distinguishable. ci-burst never assigns, requeues or reserves a job, and it does
not promise exclusivity merely because it observed a record. Untrusted values of
the queue response (status, handle) are never echoed in refusal details; an
echoed handle must match a bounded identifier shape or is reported as
`<redacted>`. The registration list has its own rule: see
[Fleet snapshot](#fleet-snapshot).

### Qualifying live support

`qualification = "fixtures-only"` is the shipped default and blocks `apply`.
To qualify a deployment, the operator must, with an owner-scoped read token:

1. confirm the endpoint returns the shape above for the repository when the
   adapter's explicit `labels` filter is sent — this qualification does not use
   an unfiltered request;
2. observe one known waiting job and one running job, and verify the demand
   classification. Dependency-blocked work cannot be part of this evidence: the
   endpoint does not list it (see § Queue contract);
3. record the evidence with the deployment;
4. only then set `qualification = "live-verified"`.

Observed on `forgejo 17.0.1+gitea-1.22.0`: `runs_on` holds bare label names
(`strong-ci`, `homelab`), a non-matching filter returns `null`, and the filter
is a union over the job's labels. Statuses observed in one run
(`mikolajm/ai-agents` run 25336, 2026-11-10): a job waiting for a runner reports
`waiting` and still lists the dependency that already succeeded, while a
dependent job reports `blocked` until it does. A changed response shape or a
different Forgejo version needs a new contract identifier, not a
re-declaration; correcting how the adapter reads an unchanged shape does not.

#### Replayable contract reading

`tests/fixtures/forgejo/contract.json` is the versioned contract reading. It
names the pinned upstream project and tag (`forgejo` `v17.0.1`), the handler
(`GetActionRunJobs` in `routers/api/v1/shared/runners.go`), the response record,
the request variant behind every fixture in `tests/fixtures/forgejo/`, and the
demand, counters, notes or refusal the parser must produce for it. Each fixture
is marked as a shape the pinned handler can emit or as a defensive shape that
only exercises the parser. The manifest states that it is a reading of the
source, not a live observation: no server, request, token or credential produced
it. The reading shows that the handler selects only `waiting` and `running`
jobs, and that an absent `labels` parameter applies no filter at all, so the
response can list every waiting and running job in the repository rather than
`null`.

The manifest also records the route's authorization: the repository-scoped route
is registered with `reqOwner`, which admits the repository owner or a site
administrator and otherwise answers `403 user should be the owner of the repo`;
an account that can merely read the repository is refused.

`tests/test_forgejo.py` replays every fixture through the real observer and
compares the result with the manifest. The matrix therefore proves the parser's
classification against the pinned contract — including shapes the endpoint does
not emit — and that the adapter always sends an explicit, non-empty `labels`
parameter. It proves nothing about a running server.

Only an isolated operator canary can establish live compatibility: a
repository-scoped ephemeral runner registers, takes exactly one job to
completion and exits, and an idle worker ends at its claim deadline without
taking a job. The canary must record the exact Forgejo server version and the
exact runner version it ran. This change ran no server and no runner, and the
matrix does not set `qualification = "live-verified"`.

Requalification is required when either recorded version changes, or when a
server returns a response shape no fixture pins. A changed shape or a different
Forgejo version needs a new contract identifier and a new manifest reading;
passing the matrix does not re-qualify a server the operator has not run.

## Worker image and launch template

The image and template are operator-owned prerequisites. ci-burst launches a
pinned template; it does not build images, configure networks or distribute
registration credentials. A person builds the optional warm image with a script
([warm-image.md](warm-image.md#runbook)). A complete setup guide, with the
IAM role, SSM SecureString parameter, network choices and bootstrap, is
[runner-setup.md](runner-setup.md). The controller refuses a template that is not
usable:

- numeric `launch_template_version`, never an alias;
- literal `ImageId`, never `resolve:ssm:` or another indirection;
- `InstanceType` set — the template's type, and the shape anchor for any
  configured `aws.instance_types` list;
- `InstanceInitiatedShutdownBehavior = terminate`;
- bootstrap `UserData` present (the controller checks presence only and never
  reads, stores or reports its contents).

The repository's [`deploy/runner/bootstrap.sh`](../deploy/runner/bootstrap.sh) is
the user data of the version a candidate pins: edit it, publish a new template
version and bump the pin together. `scripts/check_prerequisites.py` compares the
pinned version's user data with that file and reports drift, so an edit that was
merged but never published does not pass unnoticed; the controller itself still
checks presence only.

The worker contract the template must implement:

- a repository-scoped ephemeral runner that executes at most one job
  (`forgejo-runner one-job` or equivalent);
- process exit after the assigned job, and exit on bootstrap failure or when
  no job arrives within the bounded claim window
  ([runner-setup.md § The claim window](runner-setup.md#the-claim-window)),
  followed by instance shutdown and termination;
- disposable volumes with delete-on-termination;
- no controller, provisioning or AWS credential on the worker;
- registration credentials acquired through an operator-owned secure channel.
  Inline user data, image layers and logs are not accepted channels, and
  ci-burst never generates or forwards that secret. The pinned runner CLI
  accepts its token only as an argument, so the published bootstrap reads it
  from a `0600` file and shreds that file before the job starts; the exposure
  this leaves to host root and exec auditing, and its bounds, are in
  [runner-setup.md § Threat model](runner-setup.md#threat-model);
- a maximum lifetime that covers image boot, the claim window, one job and a
  failed bootstrap. Ephemeral registration is not an expiry mechanism;
- the job toolchain the deployment's queue needs, not only the runner binary.
  Runner classes differ by architecture and by cost tier, never by which
  packages are installed: a job may be batched onto any runner of its
  architecture, so every image carries the same set the persistent fleet
  provides. `jq`, `promtool`, the pinned node/uv/ruff toolchain, the PostgreSQL
  server binaries and whatever parsers a job invokes are the usual members.

  A missing tool does not reliably fail the job. Depending on the workflow it
  either fails, or skips the checks that needed it and exits green — a green
  result that validated less than it claims. So the requirement lives here
  rather than in a label, and a job keeps its own assertions about what it
  needs; the image is verified rather than assumed.

A candidate may pin its own numeric template version. Every version a candidate
names must satisfy this contract; a template whose `Placement` pins one zone
makes the other candidates ineligible instead of overriding that pin.

Changing the image or bootstrap means a new template version and a
configuration change; an approved version is not edited in place. For a version that
differs only in the image, `worker_image.py promote` makes that change and can undo it
([warm-image.md § Canary and cutover](warm-image.md#canary-and-cutover)).

The controller never deletes a worker image. The snapshot storage of an image is
billed and untracked, so tracked cost does not bound it (see
[Cost tracking and the allowance](#cost-tracking-and-the-allowance)).
[warm-image.md § Remove old images](warm-image.md#remove-old-images) owns the
retention rule and the command that a person runs.

## Labels

Labels are routing claims, not evidence of hardware, architecture or toolchain
capability. A job label matches a worker label when the two are equal or the
worker label's name part before `:` is equal (for example `homelab` matches
`homelab:host`). The whole job label set must match.

A broad label can also accept jobs outside the intended class. Exclusive burst
routing requires a label only the burst worker advertises, and the operator
must qualify that label against the image and machine before relying on it.

### The routing decision

The worker advertises the heavy pool's label as well as its own: `strong-ci` and
`cloud-ci`, plus the image's architecture label (`linux-arm64`). Cloud capacity
is therefore extra capacity for the pool that actually backs up, not a separate
island — a `runs-on: strong-ci` job can be picked up by the burst worker, which
is the point of bursting. `cloud-ci` remains the explicit route: a workflow that
asks for it is asking for cloud capacity specifically, which is what a manual
dispatch uses to qualify a deployment without adding work to the pool. It is not
a guarantee that the qualification job is the one the worker runs — a shared
label means the worker takes whichever matching job Forgejo assigns next.

Both pools see `strong-ci` demand, and that is intended. It has consequences an
operator must budget for:

- the controller counts `strong-ci` demand, so it launches when the pool is busy
  rather than only when someone dispatches. Each launch reserves the configured
  maximum price × lifetime against the window, so a busy day consumes the
  allowance faster than a dispatch-only deployment would; the window guard is
  what stops it, and it refuses rather than overspending;
- a job the worker takes can fail if the worker or its network does. Forgejo
  records that failure like any other and the job can be re-run; nothing about
  the label makes the job less safe to run, because the worker runs the same
  repository code as the pool;
- the worker's own labels decide what Forgejo may **assign**, while
  `[worker].labels` in the deployment decides what the controller **counts** as
  demand. A supported deployment configures the same set; a mismatch either
  launches for work the worker cannot take, or misses work it could.

Complete-label-set matching is a subset check, so a job whose `runs_on` is a
subset of the worker's labels is eligible — including a job that asks only
`[strong-ci]` or only `[linux-arm64]`. That is consistent with sharing the pool
label. It also means a workflow that asks for a label the worker does not
advertise stays waiting for another runner, and no label match proves anything
about capability.

Because the toolchain is part of every image, the labels a job names are
expected to say *where* it runs, not *what is installed*: a pool or arch label
must never be the mechanism that keeps a job away from a runner whose image is
missing a package. An image that lacks part of the queue's toolchain is a
runner-baseline defect, fixed by changing the image, and routing around it hides
the defect for as long as the label holds.

Accepted risk, stated plainly:

- a job that names only labels the worker advertises, and needs a capability the
  image lacks, may fail at run time **or may appear to succeed while producing
  the wrong artifact** — a host-architecture selection is the obvious example,
  and labels cannot detect it. Qualification of the image for the job class, and
  assertions inside the job, are the mitigations; neither the label match nor the
  controller verifies what a job produces;
- a worker that dies mid-job takes that job down with it. That is a failed run,
  not a wrong result, and it is why the burst label stays available for
  workloads that should only ever run on cloud capacity;
- removing a label is a coordinated change, not one edit. Taking `cloud-ci` out
  of `[worker].labels` alone still lets Forgejo assign a cloud-only job to a
  worker launched for pool congestion, because the worker keeps registering the
  label; taking it out of the bootstrap alone leaves the controller counting
  cloud-only demand and committing cost to a worker that cannot take those
  jobs. Both sets change together, with the new template version this repository
  requires for any bootstrap change, and this section and the deployment example
  are the owners that record it.

## Cost tracking and the allowance

Tracked cost is an estimate of what the fleet will be billed, in exact
micro-units, not a provider invoice. Each operation records the Spot price of the
request that was accepted, the incidental hourly rate and the non-compute buffer
it was admitted under, the `MaxPrice` frozen in its request and, on the first
reconcile that observes the instance, the provider's launch time. Its cost is
computed per second:

```
cost = ceil(price * billable_seconds / 3600)
     + ceil(incidental * billable_seconds / 3600)
billable_seconds = clamp(max(60, end - launch_time), 0, lifetime_seconds)
```

`price` is the accepted quote. A row without one — created before this ledger
schema, or whose write was lost — uses the higher of `max_spot_price` and the
`MaxPrice` frozen in its request, which over-states but never under-states.
`incidental` is the rate recorded on the operation at admission, falling back to
the configured `incidental_per_hour` for a row that predates schema 3; it covers
public IPv4 and EBS and defaults to zero. The 60-second floor is the provider's
per-instance minimum, and it is counted once: it starts `billable_seconds`, so
the same interval is not priced again as remaining life. A 60-second worker
therefore commits one billed minute, not two.

Admission does not use accrued cost alone. For every non-terminal operation the
controller commits:

```
commitment = accrued cost
           + ceil(remaining_price * remaining_seconds / 3600)
           + ceil(incidental * remaining_seconds / 3600)
           + buffer
remaining_seconds = max(0, lifetime_seconds - billable_seconds)
remaining_price = max(max_spot_price, admitted MaxPrice, accepted_price or 0)
lifetime_seconds = max(60, ceil(expires_at - created_at))
```

so a newly admitted worker commits `max_spot_price * max_lifetime +
incidental_per_hour * max_lifetime + non_compute_allowance` — the earlier
reservation plus the incidental term, which is zero unless configured — and that
commitment shrinks every second it lives.

`incidental`, `buffer` and `remaining_price` are the inputs the operation was
admitted under, not the current configuration. Admission records the configured
incidental rate and buffer on the operation, and the ceiling is the highest of
the configured maximum, the `MaxPrice` frozen in the operation's request and its
accepted price. Editing `max_spot_price`, `incidental_per_hour`,
`non_compute_allowance` or `max_lifetime_seconds` cannot lower the ceiling of a
request already sent, erase cost already accrued, or release a commitment an
outstanding worker still carries. A raised `max_spot_price` is the one edit that
can raise an outstanding operation's forward commitment, because unlived time is
priced at the higher ceiling; that is conservative and can only hold allowance
back. A lowered ceiling cannot reprice an operation already admitted, and no cost
edit can release one. The lifetime comes from the operation's own durable expiry
window for the same reason.

The schema-3 upgrade marks every non-terminal row whose admitted inputs it
backfilled with `admitted_inputs_backfilled = 1`; a terminal row keeps `0` and
its stored settled cost. Only that stored mark makes the row's reservation the
commitment floor. The floor is not inferred from a whole-life estimate, because
such an estimate includes the current configured ceiling: raising
`max_spot_price` could then reach the reservation, switch the floor off and
release allowance admission had committed. A row admitted normally carries a
zero mark, no floor, and keeps only the commitment its own recorded basis
reproduces. Terminal rows are never repriced.

A batch is affordable while the window's `spend` plus the forward commitment
plus one new worker's worst case stays inside `allowance`:

```
affordable = (allowance - committed) // per_launch
```

`spend` is the settled cost of completed operations plus the accrued cost of
operations still running; `committed` is `spend` plus the forward commitment.

The launch decision reports `budget.remaining` as the allowance minus
`committed`, and `budget.remaining_after` as the allowance left after the
reported batch is admitted:

```
remaining_after = allowance - committed - launch_count * per_launch
```

A zero-worker decision therefore reports `remaining_after` equal to
`remaining`, and a budget-capped batch subtracts only the workers it admitted.
The field is planned headroom for the decision, not evidence that those launches
completed or that the provider billed that amount.

An operation settles once, when a reconcile observes its instance `terminated`.
An instance that disappears before the provider retention window settles at a
full stored lifetime at the price the launch was accepted at, or at the
`MaxPrice` frozen in its request when no price was recorded (the configured
maximum only for a row whose request carries none). That bound keeps the
settlement inside the commitment the operation carried while unresolved; a raised
configuration never settles above it. A definite pre-launch rejection settles
zero, and a settled or failed operation is never charged again: `settle` writes
only a row that has no settled cost yet, so a later reconcile or configuration
edit cannot rewrite it. A restart does not reset the window.

The unspent part of a commitment is released as the operation ages and fully
released when it settles, so a one-job worker that exits after ten minutes stops
reserving its full lifetime. That is the only release this accounting makes:
money already spent stays counted, and a completed operation is charged to the
window it started in. An accepted launch stays charged even if the instance
never reaches `running`, and an uncertain outcome keeps its commitment until the
intent is resolved.

Tracked cost does not bound EBS, data transfer, public IPv4 beyond the configured
rate, AMI and snapshot storage, log delivery, billing increments longer than the
60-second minimum, Spot price changes after launch, or resources left by failed
cleanup. Tracked cost is an estimate and not a guaranteed cap on the AWS bill, and
no status, lifetime or alert in this project should be described as one.

Burstable CPU credits are a separate residual. A burstable instance in
`unlimited` CPU-credit mode can keep bursting after its earned credits are spent
and accrue surplus CPU credits, which the provider bills on top of the instance
price; a short, immediately busy worker is exactly the shape that incurs them.
T3, T3a, T4g and T8i launch in `unlimited` mode by default and T2 in `standard`
mode, unless the launch template's `CreditSpecification` or the account-level
default says otherwise. Every plan candidate therefore carries a `credit`
object: whether the family is burstable, the observed or default mode, whether
that mode came from the template or the AWS family default, and that surplus
credits are unquantified. The plan does not query the account-level default
credit specification: where the template sets none it reports the family
default, not the account's effective default. A family outside the product's
explicit table reports `unknown` rather than a guessed mode, and a non-burstable
family reports the question as not applicable. A template value that is present
but not `standard` or `unlimited` is reported as unknown evidence, never as the
default mode: the plan reports no mode with a `template-unrecognized` source,
and a launch carrying it would fail provider validation. A value the adapter
cannot represent -- empty, over-long or non-printable -- is still present and
takes that same unknown path; it is never reported as an absent specification.
`scripts/check_prerequisites.py` reports the template's
`CreditSpecification` value when it is representable, and whether the template
and each configured pool type is burstable; an unrecognized or unrepresentable
value is `credit_specification_invalid` drift, while an absent specification
stays absent and is not drift. The
estimate does not bound surplus credits in either mode: choosing the instance
family, setting the credit mode and any billable comparison are operator
decisions, and the product only reports the exposure.

### Reconciling with the provider bill

The provider's cost report is the billing reference, not this estimate. Compare
a completed day's final `ci_burst_spend_micros` (the last sample before the
window rolls) with the account's EC2 usage for that day. A difference is
expected from data transfer, storage and price movement; a large or persistent
difference means `incidental_per_hour` or `max_spot_price` does not describe the
deployment. The product carries no billing permission, so the comparison is an
operator read, not a controller call.

### Sizing the window

The window is anchored at a multiple of `window_seconds` from the epoch, not a
trailing period, so the end of one window and the start of the next are two
budgets that can be spent back to back. What carries between windows is the
forward commitment of every non-terminal operation: a worker that started before
the boundary and is still running keeps blocking admission in the new window
until it settles, while its spend stays charged to the window it started in.

The allowance admits roughly `allowance // per_launch` workers **at any
instant**, not per window: as workers settle, their unspent commitment returns
and later launches become affordable. A window can therefore settle far more
than `allowance // per_launch` operations while its `spend` stays under
`allowance`. "Per day" is the same statement only when `window_seconds` is 86400.

"Per dispatch" is not a safe unit either. The controller admits a launch whenever
eligible demand remains and a slot is free, so one dispatched workflow with
several eligible jobs can spend several launches as its one-job workers finish.

Worked example: a `0.1200` maximum price, a one-hour lifetime, a `0.0500`
non-compute allowance and a `0.0050` incidental rate commit `0.1750` per new
worker. A `5.00` window admits 28 workers at once (`28 * 0.175 = 4.90`); if each
lives about ten minutes it settles near `0.025` each, so the window can settle
far more than 28 launches while `spend` stays under `5.00`.

## Fleet size and fan-out

Admission is demand-driven. One tick computes a batch size from three bounds:

```
launches = min(max(0, waiting jobs - recent launches), free slots, affordable workers)
```

- **Waiting jobs** is the eligible demand in the qualified queue observation.
- **Recent launches** is the number of owned operations in the state `starting`
  or `running` that were created less than `controller.claim_grace_seconds` ago.
  Each one covers one waiting job, so only the demand it does not cover is
  requested (§ Claim grace below).
- **Free slots** is `controller.max_instances` minus the non-terminal owned
  operations in the ledger. An intent, starting, running, terminating or
  uncertain worker occupies a slot; a terminal or failed one does not.
- **Affordable workers** is `(allowance - committed) // per_launch` for the
  current anchored window, with `committed` and `per_launch` as defined in
  § Cost tracking and the allowance.

A zero bound is not an error. No free slot waits with `slot_busy`, no demand waits
with `no_runnable_demand` (or `queue_wait_not_reached` when every eligible job
is still inside `min_queue_wait_seconds`), demand that recent launches already cover waits with
`awaiting_claim`, repeated futile launches refuse with `recent_launches_futile`
(§ Futile launch hold), and no affordable worker refuses with
`budget_allowance_exhausted`. When the allowance allows fewer launches than both
the uncovered demand and the free slots, the batch is capped and the decision
carries the `budget_capped_batch` note. `plan` reports the same `demand`,
`recent_launches`, `free_instances` and `launch_count` that an `apply` would use,
when the ledger matches the provider inventory.

Each worker in a batch has its own launch intent, ledger operation, frozen
request, client token and reservation. A batch is not one admission with several
instances: every worker can be resumed, reconciled, expired and charged on its
own. Every request still sends `MinCount = MaxCount = 1`.

The launch order rotates the eligible pool list cyclically by the worker index,
inside the first eligible type's block, so a batch starts at successive pools of
that type and wraps: four workers over two zones start A, B, A, B. Rotation
spreads workers across the ordered zones; it is not a capacity guarantee, and a
later instance type is reached only by a definite capacity rejection, never by
batch spread. Each worker starts at the first pool in its rotation whose quote is
still fresh, records the earlier pools as `skipped` (`spot_price_stale`), and
walks its own pool order only on a definite capacity rejection.

The worker contract stays one job per worker. An idle worker polls for a task
during its claim window, then prints `STEP claim-timeout`, shuts down and
terminates. The claim window is the expected end of an idle worker, not a bound:
a poll that hangs is ended only by the job timeout and the instance lifetime, and
a failed shutdown or a provider fault only by the instance lifetime and by
expiry cleanup. A worker that boots from an earlier template version has no
claim window and waits for one job until the job timeout or its maximum
lifetime. A reservation prices the full configured lifetime, and its forward
commitment is released only when the worker settles, so an idle worker keeps its
worst case committed for as long as it lives, and money already spent is never
refunded. Fan-out therefore trades committed allowance for readiness: N workers
can take N jobs at once, and a worker that never gets a job is expected to end
soon after its claim window but can still cost up to its configured lifetime.

If any worker in the batch ends in anything other than an accepted launch, the
controller stops the batch and leaves the workers already launched in place. It
does not terminate them to make the batch uniform.

The pass deadline is checked before each worker is committed. If it passed while
an earlier request was in flight, the batch stops with `pass_deadline_exceeded`,
`phases_deferred` names `launch` and no further operation is created: the
decision is `launched` when a worker already launched, otherwise `refused`. The
next capacity fallback of a worker is not sent after the deadline either; its
operation is then `failed` and its slot is free. A later worker
with no fresh candidate stops the same way with `spot_price_stale`.

Lowering `controller.max_instances` below the number of live owned workers never
terminates anything. New admission waits with `slot_busy` and the decision
carries the note `above_configured_limit` until enough workers finish on their own
lifetime; expiry cleanup remains the only owner of termination. Observation
reports the same condition and keeps reading the draining workers' consoles, so
the drain stays visible while it lasts.

### Claim grace

A job stays `waiting` until a worker claims it, and a worker needs time to boot,
register and poll. Without a bound, every tick would launch another worker for the
same job, up to the free slots. Forgejo reports no link between a worker and a
job, so the controller uses time: each recent launch covers one waiting job for
`controller.claim_grace_seconds` (default `300`, the claim window of the worker
bootstrap; range `60..1800`; there is no off value).

- Only an owned operation in the state `starting` or `running` covers a job. A
  `terminating` operation is shutting down and will not claim one, but it still
  occupies a slot until it is terminal; an `intent`, `uncertain`, `terminal` or
  `failed` operation covers nothing.
- The age is the controller clock minus the `created_at` in the ledger, and the
  launch covers a job only while that age is less than the grace. A restart
  neither forgets a launch nor extends its grace.
- When no demand is left uncovered the decision is `wait` with `awaiting_claim`
  and a `launch_count` of `0`, and no launch intent, reservation or instance is
  created. `slot_busy`, `no_runnable_demand` and `queue_wait_not_reached` keep
  precedence and still report `recent_launches`.
- Every decision that admission computes reports `recent_launches`, the number it
  counted. A result that ends before admission computes a decision (an owned-state
  discrepancy, an invalid state, a changed scope or a refused observation), and a
  deadline deferral that holds no decision, need not carry one.
- After the grace, a job that is still waiting can get a new worker. That is the
  recovery path for a worker that failed its bootstrap or never registered; the
  replacement stays inside the slot limit and the allowance. When the three most
  recent finished workers all ended that way, the futile launch hold stops the
  replacement until their evidence ages out (§ Futile launch hold).

The grace does not change the slot limit, the allowance or the price checks, and it
matters only when `controller.max_instances` is above `1`: one slot already stops a
second launch while a worker is outstanding. It is an estimate, not proof that a
worker is healthy. A launch that has already taken its own job still covers one
waiting job until the grace ends, so a job that becomes runnable in that time can
wait up to the grace for its own worker. The grace starts when the ledger row is
created and the worker's claim window starts at registration, so the grace ends
earlier by the boot time, and a job that a slow-booting worker was about to claim
can get a second worker, which ends at its own claim deadline. That costs one
extra short-lived worker per lost race, bounded by the slot limit and the
allowance.

`plan` reads the ledger and the current queue and, when a launch is still possible
after the waits and the hold, the launch template and Spot prices. It reads no
instance inventory and does not resume or reconcile. It can show a
launch for a job that `apply` holds back while an operation has no instance, and
it counts a stored `starting` or `running` operation that reconciliation would
turn into `terminating`, until the next `apply` reconciles the row.

### Futile launch hold

A persistent worker fault, such as a registration parameter the worker cannot
read or an image that lacks a command the bootstrap needs, makes every worker end
before it registers. The slot frees, the job still waits, and the claim grace no
longer covers it, so each pass would launch again. The hold thins that loop.

`apply` and `plan` read the record that `export` writes, at
`<ledger directory>/export/observed.json`. They never write it. Only `export` writes
it: a hand edit, or a record that lost some of its fields, is outside what the
brake promises, and it can hold launches until the window passes or count a
worker twice. The read makes no
provider or queue call, and the reader makes no ledger call: it needs only the
file and the operations of this deployment that the pass reads from its open
ledger (see below). They open the file without blocking
and read it only when it is a regular file that is not a link, so a FIFO at the
path cannot stall a pass.
They take the type, the age and the size from the open file and decide before
they read a byte: a file that is not regular is `unreadable`, a file past the
freshness bound is `stale` whatever its size, and a file above 16 MiB is
`malformed`. They then read the open file itself, with no buffered stream in
between, and stop at 16 MiB plus one byte. A file that grows past 16 MiB after
they took its size is `malformed`, and they fetch no more than 16 MiB plus one
byte from it.
`--state-file` moves only the export run: the controller reads the default path
and does not look anywhere else.

A worker is classified only when its record shows that the instance ended
(`terminated` or `stopped`), it carries an operation identifier of the shape that
this deployment generates, and the ledger holds that operation for this
deployment (see below). It is:

- registered when the record shows the registration step, a later step
  (`job` or `claim-timeout`), a one-job process outcome or a Spot interruption
  notice, whether or not the record shows the exit marker;
- futile when the record shows the exit marker (`bootstrap exiting rc=<n>`) and
  none of that registration evidence.

Any other record is no evidence and is never counted: an ended worker with no
exit marker and no registration evidence (an empty console, a hard kill before
registration, a power-off), a worker that has not ended, a record with no
operation identifier of this deployment, and a record whose operation the ledger
does not hold for this deployment. A registered worker that ended without an exit
marker, for example after a hard kill, is counted and can clear a hold. A worker
that still runs is never counted, even when it registered.

A worker counts only when the ledger holds its operation for this deployment. The
pass reads the operation rows from the ledger that it has open. `plan` reads them
beside its state block. `apply` reads them at the end of reconciliation, inside
the transaction that has settled its rows and read the slot. The hold adds one
read of the open connection, no provider call and no schema change. A row counts
when its frozen request does not name another deployment and it holds the
configured Region and, in `apply`, the account that the pass resolved. The deployment is the
one that the scope check reads, the `ci-burst:deployment` tag of the frozen
request. A row with no readable tag is unbound, as in that check, and it counts.
`export` writes the operation tag of any owned instance that the provider lists,
and reconciliation ignores a terminated instance that no ledger operation names.
The hold ignores it as well. When the ledger names an
instance for the operation, the record must be filed under that instance. When
the ledger names none, the operation alone is enough. A record that fails this
check is not counted, and it takes no place among the newest three. A ledger that
is empty, or absent for `plan`, leaves no evidence, and the hold stays open.

A rename does not carry the hold over. The procedure to change the deployment
name leaves the old rows in the ledger as history (§ Durable state and
ownership; [Change the deployment name](deployment.md#change-the-deployment-name)),
and `export` keeps the records of their workers until its seven-day retention
drops them. The hold leaves those rows out, so those workers are no evidence for
the new name, and `plan` and `apply` admit under it as under any new deployment.
A drained move to another Region or account does not carry the hold over either;
`plan` resolves no account and compares the Region only.

The rule uses three fixed values. They are not configuration and there is no off
switch.

| Value | Meaning |
| --- | --- |
| 3 | workers that must be considered, all futile, for a hold |
| 3600 seconds | the window: a worker is inside while the controller clock minus its record's end time is at most this |
| 600 seconds | the record is evidence while its modification time is at most this old |

The end time is `ended`, the first read that observed the worker ended, or
`seen` for a record written without it. A later read of an ended worker for a
late console moves `seen` and not `ended`. The considered workers are the three
classified workers inside the window with the newest end time, plus any other
that ties the third. When at least three are
considered and every one is futile, the decision is `refused` with the single
reason `recent_launches_futile` and a `launch_count` of `0`. No template, price
or budget is read for that decision, and no intent, reservation or instance is
created. The command exits 2, as it does for any refusal. `slot_busy`,
`no_runnable_demand`, `queue_wait_not_reached`, `awaiting_claim` and an owned-state discrepancy keep
precedence.

Every decision that reaches the hold reports `launch_evidence` with the evidence
`state` and the `considered` and `futile` counts. The counts are `0` unless the
state is `fresh`. The states, in the order they are tested:

| State | Meaning |
| --- | --- |
| `missing` | no file at the path |
| `unreadable` | the file cannot be opened or read, is not a regular file (a FIFO, a directory) or is a link, or the reader failed in a way it did not foresee |
| `stale` | the modification time is more than 600 seconds old, or after the controller clock. The reader reads the clock after it has taken the file's status from the open descriptor, so a heartbeat that `export` refreshes while the pass reads is not after the clock; the age, the record dates and the window all use that one reading |
| `malformed` | larger than 16 MiB, not UTF-8 JSON (a `NaN`, `Infinity` or `-Infinity` constant counts as not JSON), a JSON object that names a member twice at any level (a decoder keeps only the last value, and `export` never writes one; `export` refuses a constant and a repeat in the same way when it loads its own record, § Worker evidence), another record version, or one record with a bad field the hold reads (a `seen` after the controller clock is one), an instance key that `export` rejects, or a registration marker (`job_process`, `spot_interruption`) of a shape that `export` does not write. The hold drops the whole file. When `export` loads its own record, it repairs or drops one bad record, and not the file (§ Worker evidence) |
| `fresh` | the hold is evaluated |

Only `fresh` evidence can hold. Every other state admits as if the hold did not
exist, and every other admission check still applies to a launch the hold lets
through. `export` stays optional: where it is absent, stopped or failing, the
record turns `missing` or `stale` and admission behaves as before. The record's
modification time is the heartbeat of the command's own work. `export` saves the
record before it replaces the textfile, under the modification time that the
record had, and advances that time as its last step, after the event file (when
the run has events to add or the file exists) and the textfile, so only a run
that completed those writes refreshes it. A refused run, or a run that fails
before it gets there (the textfile cannot be written, for example), lets it age:
a run that cannot replace the textfile keeps the record that it saved under the
modification time of the record that it read, or the epoch when it read none.
Until that time is 600 seconds old, a hold can rest on the evidence that the
failed run read. The heartbeat does not cover publication. The shipped unit publishes the textfile
into the collector's directory afterwards, from `ExecStartPost`, and a failure
there leaves the record fresh: a hold still rests on the record, because the
evidence in it was read, while the collector's copy of the textfile is not
replaced. A run that fails earlier does not reach that step, so the collector's
last-run timestamp does not advance either (§ The metrics textfile). `export`
creates the record owner-only, so a `plan` run as another user than the export
unit reads `unreadable` and plans as if the hold were open.

A hold ends on its own when a registered worker joins the newest three, when the
oldest of the three leaves the window, or when the record stops being fresh. It
lasts at most 3600 seconds after the newest futile worker was seen ended. A hold
launches nothing, so a fix to the fault produces no new evidence, and admission
still waits for the window after the fix. Evidence lags the end of a worker by
about one export interval, so the first burst of futile launches is not
prevented.

Under a persistent fault the hold thins the waste and does not end it. At one
slot, about three workers launch per hour: each time the oldest record ages out,
one launch is admitted, fails, and renews the hold. With more free slots, a whole
batch can launch each time the hold opens. The hold is not a cap on wasted
launches and not a spend control. The configured allowance remains the only
spend control.

Known residual cases:

- A worker that registered, flooded its console so the registration line
  scrolled out, and then ended through the exit path before any later marker
  reads as futile. Three such workers hold admission for at most one window.
- A registered worker that still runs does not clear a hold.
- A damaged record whose only registration marker is lost, with its published
  marker, is no evidence and takes no place among the newest three. Three other futile workers can hold,
  because lost evidence cannot be recovered. When its worker had not ended, the
  run reads the console again, and the first case above applies to it: a
  registration line that has scrolled out of the console reads as futile.
- A ledger operation that names no instance counts every record that carries its
  tag. The controller launches one instance for each operation, so two such
  records need a tag that the controller did not write.
- Records carry no deployment name, so the hold takes the deployment from the
  ledger row of the operation, and a rename does not mix their evidence. A row with no readable
  deployment tag is unbound and counts for every name; the controller never
  writes such a row.
- `export` reads at most 16 consoles per run, so heavy turnover defers some
  records to later runs.
- Only the shipped first-boot script prints the markers. Workers of another
  script are no evidence, and the hold never trips for them.
- `export` bounds the record by its seven-day retention and not by size. The
  reader accepts at most 16 MiB, which holds about 13,000 to 23,000 instances.
  A fleet that launches more than about 77 to 138 workers per hour for seven
  days passes that bound, and then every decision reports `malformed` and the
  hold stays off.

There is no acknowledgement command, and `status` does not report the hold,
because it builds no admission decision. For a pass that reaches new admission,
`plan` reports the same hold as `apply`, unless the ledger holds rows of another
account, which only `apply` leaves out. A pass with an unresolved launch intent
differs: `apply` retries that intent before it reaches the gate, so a hold does
not stop the retry, while `plan` does not resume and, with a free slot, can
report the hold (§ Claim grace). Two levers exist, and neither is a clean resume:

| Lever | Effect |
| --- | --- |
| Delete the record | The next pass reads `missing` and admits. The next export run rebuilds records from the consoles that it reads within its per-run budget (`MAX_CONSOLE_READS`, 16, live workers first) among the instances the provider still lists, about the last hour of ended workers, and stamps them with its own time. A surplus of ended workers waits for later runs while the provider still lists them. The hold can return for a full window. |
| Stop the export timer | The record ages past 600 seconds and the hold opens. Worker observation stops too. This is the one blunt lever. |

## Launch decision and capacity fallback

`plan` reports every configured candidate in order, each with the zone, subnet,
template version, eligibility and the Spot quote used for it when one was read,
plus the `selected` candidate. A candidate is `skipped` with a stable reason
(`spot_price_unavailable`, `spot_price_stale`, `spot_price_wrong_scope`,
`spot_price_above_cap`, `template_placement_mismatch` or
`template_bootstrap_missing`); when none is eligible the decision is `refused`
with those reasons and `no_eligible_candidate`. A definite provider refusal of a
price read skips only that candidate: it carries `spot_price_unavailable` and the
provider's answer as `refusal`. When no candidate is eligible, the result carries
the first of these answers as its own `refusal`. An unclear answer (expired
credentials, throttling, a timeout) refuses the whole plan with
`spot_price_unavailable`, because a launch could lose its response in the same
way. A configured template version that
cannot be read or is unusable refuses the plan with `template_unusable` and
`template_error` rather than dropping that candidate.

A futile launch hold (§ Futile launch hold) is decided before the first template
read. A held decision therefore carries no candidates, no `selected` candidate
and no budget.

`apply` admits a batch of at most `controller.max_instances` workers, sized by
the waiting demand that no recent launch covers, free slots and affordable
workers (§ Fleet size and fan-out). Each worker in the batch is its own admission, with its own frozen
request, ledger operation, client token and reservation; the batch stops as soon
as one worker is not accepted. Within one worker, if the provider definitely
rejects the selected pool for insufficient capacity
(`InsufficientInstanceCapacity`), that rejection proves no instance was created,
so that admission advances to the next eligible pool in order — at most once per
pool — and a success ends the walk. Every attempt sends `MinCount = MaxCount = 1`,
so no fallback and no batch can produce a second instance for one worker. Before
each worker and each advance the controller re-reads the clock: the pool's Spot
quote must still be within `price_max_age_seconds` and the pass deadline must
not have passed. A pool whose evidence expired is recorded as `skipped`
(`spot_price_stale`), not frozen or sent, and the next remaining pool is
considered. The result reports a `launches` array with one entry per admitted
worker (`operation`, `instance_id`, `zone`, `instance_type`, `reservation`,
`decision`, `attempts`). Each entry's `zone` and `instance_type` are the pool
that actually accepted that worker, so a capacity fallback is not reported under
the original choice, and its `attempts` carries that worker's own ordered
outcomes (`capacity_rejected`, `accepted`, `rejected`, `uncertain` or
`skipped`). The
top-level `operation`, `instance_id`, `expires_at` and `reservation` are the
first launch's values, so a one-worker deployment reads the shape it did before;
the top-level `attempts` is the ordered outcome list of the first launch, or of
the step that stopped the batch. `selected` remains the batch's first choice, so
the accepted attempt is the placement that actually launched.

No other failure falls through: a non-capacity definite rejection keeps today's
`launch_failed` behaviour, and an uncertain response keeps the operation
outstanding. If every pool is rejected for capacity the operation is
`failed` — its slot is free again — the queue stays unserved, and the result
carries the stable `capacity_exhausted` reason plus the final provider refusal.
If the remaining pools' price evidence expires during the attempt, the
operation is also `failed` with its slot free and the stable `spot_price_stale`
reason, and no new admission or reservation is created. Nothing is reported as
launched.

## Durable state and ownership

One SQLite ledger records operation identity, frozen request, request hash,
client token, expiry, reservation, the instance id, the verified AWS scope
(Region and account) and the deployment carried by the frozen request's
`ci-burst:deployment` tag. A process-wide file lock
admits exactly one writer; a second writer refuses before any cloud mutation.
The supported topology is one deployment, one controller host and one ledger
copy. Tags are ownership metadata, not a distributed lock.

The lifecycle is `intent -> starting -> running -> terminating -> terminal`,
with `uncertain` for a lost launch response and `failed` for a definite first
refusal. Intent is committed before the launch request. A lost response is
resolved by discovering instances tagged with the operation id, never by
allocating a replacement operation. While an intent has no confirmed instance,
the next apply resumes that **same** frozen request and client token; EC2
idempotency makes the retry safe. A rejected **retry** keeps the operation
uncertain, because rejecting the retry does not prove the original request
created nothing. Only a definite rejection of the first attempt may release that
worker's slot, and ambiguous provider errors stay uncertain.

The frozen intent names the candidate currently being attempted. A definite
capacity rejection is the one case that may replace it: the same operation
advances to the next ordered candidate, replacing the frozen request, its hash
and its own client token while keeping the operation id, admission window and
reservation. A changed placement needs its own idempotency token because one
token cannot describe two requests. A resumed intent is retried exactly as
frozen and never falls through, because a rejected retry cannot prove the
earlier request created nothing.

Four bounds refuse rather than launch: an unresolved intent older than the
24-hour client-token validity, an intent whose configured lifetime has already
elapsed, an intent whose recorded admitted lifetime differs from the
configured `aws.max_lifetime_seconds`, or that records none because the row
predates ledger schema 5 (#138), and an intent written more than 900 seconds
ago (#222). Each intent stores the lifetime it was admitted under, so the
mismatch refusal does not infer it from `expires_at` and `created_at`. All four keep the unresolved
ownership and block admission while they remain unresolved: a later reconciliation that finds the instance settles the row, and otherwise an operator closes it with `close-intent`. When more than one launch intent is unresolved,
`apply` retries them in creation order and stops at the first intent whose age
exceeds the client-token window or the 900-second bound, whose lifetime elapsed or differs, or whose
retry is not accepted. Intents after the deciding one are not sent and retain their existing
ledger state for the next apply.

The fourth bound exists because the expiry tag and the worker's own lifetime
start at different times. The tag is frozen when the intent is admitted, and
the same client token must carry the same request, so a resume cannot
recompute it. The worker arms its lifetime when it boots. A late send
therefore leaves a tag that ends before the worker's own deadline, and
`reap --apply` could terminate the worker while a job still runs (#222). The
bound caps the intent's age: the time from the write of its row (`created_at`)
to the moment that `apply` checks it. The bound leaves room for a resume
in a later pass after an uncertain send (one timer interval plus a full pass
deadline, under six minutes). An intent exactly 900 seconds old is still
sent; only a greater age is refused, with `unresolved_intent_lifetime_short`.

The bound is not a hard cap on the lifetime that a late tag takes from the
worker. `apply` computes the expiry once, when it admits a batch of launches,
and every row of the batch freezes that value, but each row is written later,
after the requests of the workers before it. The tag therefore ends before the
worker's own deadline by the sum of three times: the intent's age at the resume
check (at most 900 seconds), the time from the batch's expiry basis to the
row's write, and the time from that check until the worker boots, which
includes the send itself. Only the first of them is bounded by this check, so
the loss can exceed 900 seconds.

An intent with no confirmed instance that is older than 900 seconds stops
admission while it remains unresolved. A controller outage longer than fifteen
minutes can leave an intent that old, but no outage is needed: an uncertain send
leaves the intent unresolved, and while the controller keeps running, each later
pass that ends uncertain again leaves it unresolved, so its age keeps growing
until it passes 900 seconds. Reconciliation runs before the resume on every pass,
so a later `apply` that finds the intent's instance in the provider settles the
row and admits again on demand. Otherwise
[close the intent](#close-an-unresolved-launch).
`apply` refuses every pass on its own; keep cleanup running and do not edit or
delete the row.

Every attempted intent produces one `resumes` record in creation order. A
record's `expires_at` and `reservation` always come from the durable operation,
whatever the outcome; `instance_id` is `null` until a launch is confirmed, and
`refusal` appears only for an uncertain retry:

| `decision` | `reasons` | `instance_id` | `refusal` | `expires_at` / `reservation` | `attempts` |
| --- | --- | --- | --- | --- | --- |
| `resumed` | `[]` | confirmed instance | absent | from the operation | `[]` |
| `uncertain` | `[]` | `null` | provider refusal | from the operation | `[]` |
| `refused` | `["unresolved_intent_expired"]` | `null` | absent | from the operation | `[]` |
| `refused` | `["unresolved_intent_lifetime_elapsed"]` | `null` | absent | from the operation | `[]` |
| `refused` | `["unresolved_intent_lifetime_mismatch"]` | `null` | absent | from the operation | `[]` |
| `refused` | `["unresolved_intent_lifetime_short"]` | `null` | absent | from the operation | `[]` |

Every record also carries `operation`. The top level carries the deciding
intent's `operation`, `decision`, `expires_at` and `reservation`; its
`instance_id` appears only when that intent was confirmed, its `reasons` only for
the four refusals above, and its `refusal` only for an uncertain retry. The top
level carries no `attempts` field, and a resume sends one frozen request, so a
record's `attempts` is always empty.

The EC2 client is built without the SDK's transparent retries, so one recorded
provider call is one HTTP attempt; the controller's own resume is the only
retry of a launch. Admission, quote freshness and the lifetime are evaluated
against the clock **after** the synchronous Spot-price read, so a slow provider
call cannot commit an already-expired intent or extend stale price evidence.

Termination is confirmed only by the provider reporting `terminated` (or by the
instance record disappearing after the provider's visibility window).
`shutting-down`, `stopping` and `stopped` keep the operation outstanding and its
slot occupied. Expiry cleanup terminates only an instance that is both
present in the current owned inventory and carries a valid, expired expiry tag;
a ledger id alone is not permission to terminate.

If a confirmed instance disappears from a by-id read, the operation stays
outstanding until EC2's retained-visibility window has elapsed; a recent
`InvalidInstanceID.NotFound` is not treated as immediate proof of termination.

The scope is part of ownership. `apply` resolves the account with
`sts:GetCallerIdentity` over the **same SDK session** that reads and launches
EC2, so identity and inventory cannot resolve different credentials; it refuses
with `SCOPE_CHANGED` while any outstanding operation belongs to another Region,
another account or another deployment; an inventory from a different scope can
never establish that such an operation terminated. The deployment is read from
the frozen request's `ci-burst:deployment` tag, so changing `deployment` in the
configuration while any operation is nonterminal is an explicit refusal, not a
resume: the frozen request, its hash, its token and its tags stay untouched, the
operation keeps its recorded state, and the discrepancy payload names the
recorded `deployment` without printing the frozen payload or a secret. A row
with no readable deployment tag is unbound, because the controller never writes
one. `plan` performs the same Region and deployment checks without an AWS call.
Resolve or clean up the outstanding operation in its original scope before
changing the credential route or the deployment name.

Terminal and failed rows are history and settled cost, not a scope claim. A
ledger may serve a new deployment once every row is terminal or failed
(drain-and-retain): the new deployment's operations append their own rows while
the old rows keep their state, request, hash and reservation. Do not delete a
ledger or its rows to change the name.
An unclassified provider or response-parsing exception is uncertain, never a
definite failure, because it can occur after the service accepted a request.

The owned inventory is read across every `DescribeInstances` page. An inventory
that cannot be completed, an instance whose operation is not in the ledger, a
terminal operation that still owns a live resource, and two live instances for
one operation all block new admission. Lingering `terminated` records are not
ownership claims and do not block.

Observation opens the ledger read-only. It never creates, initializes or
migrates the file; an existing but uninitialized, unsupported or corrupt ledger
makes `plan` refuse instead of computing free slots from zero consumption. The
ledger uses a rollback journal so a read-only observation creates no
`-wal`/`-shm` side files. The state path is converted to an escaped file URI
before it is opened read-only, so a filename containing URI metacharacters
cannot select another file.

Every launch carries `ci-burst:managed`, `ci-burst:deployment`,
`ci-burst:operation` and `ci-burst:expires-at` tags. Discovery and cleanup
select only that scope; an instance with missing, foreign or contradictory
ownership is reported, never terminated. A **live** owned instance whose
`ci-burst:operation` tag names no ledger operation blocks new launches: it may
be spending money nothing accounts for, and an operator has to look. A
**terminated** instance in that same position — a real operation id the ledger
never recorded — is reported under `slot.ignored_discrepancies` and blocks
nothing: EC2 keeps listing a terminated instance for about an hour, and
refusing launches until then would disable the burst after every legitimate
termination the ledger did not record. An instance whose operation tag is
missing or `pending` is a different case and still blocks, terminated or not,
because nothing says which operation owned it.

### Close an unresolved launch

`close-intent` closes one operation in state `intent` or `uncertain` when the
provider shows that its launch left nothing. Take the identifier from
`state.operations` in `status`, run the command without `--apply` first, and stop
the `apply` schedule or repeat the command if it reports `WRITER_LOCKED`:

```sh
python -m ci_burst close-intent --config deployment.toml --operation ID
python -m ci_burst close-intent --config deployment.toml --operation ID --apply
```

The decision is `would_close`, `closed` or `refused`. A refusal changes nothing
and names one reason:

| Reason | Meaning and next step |
| --- | --- |
| `operation_not_found` | The ledger holds no such operation. |
| `operation_not_unresolved` | The operation is closed already or has an instance; `apply` settles that one. |
| `SCOPE_CHANGED` | Its Region, account or deployment is not the configured one. Use the configuration it was launched under. |
| `close_too_early` | Wait until `closable_at`: 15 minutes after the operation's `expires_at`, about 75 minutes after admission. No send can start after `expires_at`, and by `closable_at` the last one has ended and is visible. |
| `spot_request_open` | An open one-time Spot request in `open_spot_requests` may belong to this launch and could still start an instance. Find out what created it and cancel it if it is this launch's. After you cancel it, or when it disappears, wait a few minutes before you run the command again: it can have started an instance that the inventory does not show yet. |
| `instance_found` | An instance in `instances` carries the launch's client token or operation tag, in any state. The next `apply` adopts or settles it. |

The command reads the open Spot requests first and then the instances, by client
token and by ownership tags. A failed or incomplete read is an error with exit
code `2` and closes nothing. The Spot request read needs
`ec2:DescribeSpotInstanceRequests`, which no other command uses. A scaling
identity whose attached policy predates that grant gets `AWS_REFUSED`: attach the
current [scaling policy](../deploy/iam/scaling-policy.json).

A closed operation is `terminal` with the detail `closed_no_instance`. It is
charged for a full worker lifetime, because a worker can have run and left the
provider's records unseen. The row stays: an instance that carries its tag later
stops launches with `TERMINAL_OPERATION_STILL_OWNS_INSTANCE`, and `reap --apply`
terminates it, because its expiry tag has passed.

## Identities

Use two routes, both machine identities; never copy a human login cache and
never place credentials on a worker.

- **Scaling identity**: read instance, template, Spot-price and Spot-request data;
  launch up to the configured fleet size, only as tagged Spot instances from the
  template's image; create the ownership tags; request termination.
  [deployment.md](deployment.md#3-create-the-two-control-plane-identities) owns the
  example policy and its limits; an operator applies it.
  It needs no IAM administration, image creation, VPC construction or secret
  access.
- **Cleanup identity**: describe and terminate owned instances only. It must
  work without Forgejo, without the scaling database and without launch
  permission.

Scope resource permissions to the deployment's tags where the provider
supports it, and review the policy before a pilot. The controller never
creates IAM resources, networks, images or bootstrap-secret infrastructure.

## Scheduler, cleanup and rollback

Run `apply` from an external scheduler. Schedule `reap --apply` separately,
outside the scaler's process and host failure boundary, and test it while the
scaler is stopped. A `reap` command in the repository is not evidence that this
path is deployed.

Three different times bound one admission pass:

- `controller.pass_deadline_seconds` (30..290, default 240) is the
  controller's own budget for one `apply` pass. It is a cooperative deadline
  checked between phases and before each provider read; the AWS client adds a
  connect (10 s) and read (30 s) transport timeout, which bounds a transport
  step and not a whole response. When the pass budget is reached, the
  remaining phases are deferred and the pass reports `refused` with
  `pass_deadline_exceeded` and `phases_deferred`; it does not send an expired
  intent or a stale quote. A batch ends between two launches, never inside one,
  and reports `launched` when it launched a worker. A call already in flight can
  return after the budget; the next check reports the overrun.
- `TimeoutStartSec=300` on the shipped apply unit is the outer systemd bound.
  It is longer than the whole accepted pass-deadline range (`30..290`), not
  only the default, so even the longest configured budget leaves headroom for
  the controller's JSON result before systemd kills the unit. With the shipped
  defaults the order is `240 < 300 < max_lifetime_seconds (3600)`. A
  deployment that needs a longer pass must raise this unit timeout;
  `pass_deadline_seconds` is not offered above `290`.
- `aws.max_lifetime_seconds` is the worker instance's own lifetime, not the
  pass duration. `apply` admits only when it is `3600`, the value that the
  worker bootstrap arms for its shutdown and its job bound, so the expiry tag
  and the cost reservation of a new worker use the bootstrap's duration (#138).
  Another value makes the controller refuse `apply` with
  `WORKER_LIFETIME_MISMATCH` before it takes the writer lock or opens the
  ledger; `reap`, `status`, `export` and `plan` keep working, so set
  the value to `3600` and admission resumes. An unresolved intent whose
  recorded admitted lifetime is another value, or that records none because it
  predates ledger schema 5, is not sent again: `apply` refuses it with
  `unresolved_intent_lifetime_mismatch` and keeps admission blocked until an
  operator resolves it, like the other unresolved-intent refusals below. The
  duration is not the start time: an unresolved intent written more than 900
  seconds before `apply` resumes it is refused the same way, with
  `unresolved_intent_lifetime_short` (#222).

`reap`, `status` and `export` keep their existing behaviour and do not take the
pass deadline. `reap --apply` runs from its own unit and timer on the cleanup
host, so expiry cleanup survives an `apply` pass that defers or a scaler that
is stopped.

Rollback order:

1. stop admission (disable the `apply` schedule) — immediate;
2. keep expiry cleanup running;
3. inspect `status` and the ledger;
4. terminate only proven owned resources and confirm their terminal state;
5. revert source through a reviewed change; do not rewrite published history.

Stopping cleanup is not part of rollback.

## Status semantics

`status` reports what is known and what is not. An EC2 `running` instance is not
a registered runner, a ready runner or a successful job. When the provider is
unavailable or cleanup cannot be confirmed, status reports the unresolved
operation and failure; it never reports clean completion, a successful job or
zero residual cost. It also reports the configured `controller.max_instances`,
the anchored window's `allowance`, `spend`, `committed`, `remaining` and
`launches`, the number of `busy_instances`, and the `hourly_ceiling` at that
limit (`(max_spot_price + incidental_per_hour) × max_instances`).

## Cleanup result

`reap --apply` is the independent expiry path. It reads the owned inventory once
with the cleanup identity and terminates only an instance that is both present
in that inventory and carries a valid, non-empty, non-`pending`
`ci-burst:operation` tag and a valid, expired `ci-burst:expires-at` tag. It needs
no Forgejo token, no ledger and no launch permission, so it keeps working while
admission or the scaler host is down.

The decision names the outcome of that run:

| decision | exit | meaning |
|---|---|---|
| `planned` | 0 | dry run; nothing was requested |
| `termination_requested` | 0 | applied pass with no refusal that sent a request; a request is not confirmed removal |
| `nothing_to_terminate` | 0 | applied pass with no refusal and no expired instance to request |
| `cleanup_degraded` | 1 | applied pass that refused at least one owned resource |
| `cleanup_failed` | 1 | the provider refused the termination call |
| `refused` / error document | 2 | the inventory could not be read; nothing was mutated |

A refused resource does not stop the proven expired targets from being
terminated in the same run: the run is degraded, not aborted. Malformed
ownership or expiry never authorizes termination.

Every `reap` document carries a top-level `cleanup` object built from that same
single inventory read. No additional provider call, export, ledger or Forgejo
read produces it:

| field | meaning |
|---|---|
| `inventory_verified` | `true` when the owned-instance read completed |
| `attempted_at`, `completed_at` | Unix epoch seconds on the cleanup host, before the read and after the termination attempt |
| `observed` | owned instances the read returned |
| `skipped` | records already `shutting-down` or `terminated` |
| `terminating` / `terminated` | the split of `skipped` by provider state |
| `expired` | well-formed expired candidates in this read |
| `requested` | identifiers actually sent to `terminate` (zero on a dry run) |
| `refused` | malformed ownership or expiry records |
| `denied` | requests whose termination was refused or could not be confirmed; every `ProviderRefusal`, including an uncertain transport outcome, counts here |
| `unresolved` | refused, expired and still-terminating records: not confirmed gone |

`requested` is not `terminated`. The `confirmation` sentence is emitted only
when identifiers were sent, and a later read is the only evidence of removal.
`cleanup_failed` and `unresolved` remain the conservative signals: `denied`
alone does not distinguish a provider rejection from an unconfirmed outcome.

A `cleanup` block with `inventory_verified: true` and zero counts proves only
that one complete inventory read returned no owned records for this deployment.
It is not a zero AWS bill, and it is not proof that an earlier request reached
the provider or reached a terminal state. An **absent or stale** document proves
nothing at all: journald rotation, a down cleanup host and a timer that was never
installed produce the same absence. Read that absence as unobserved, never as an
empty inventory.

## Supported limits

One repository, one Region and one ordered list of placement pools: the
availability-zone candidate list (the single-zone key is the one-candidate form),
optionally multiplied by an ordered instance-type list of at most four same-shape
types, up to `controller.max_instances` (1..12) owned instances, one writer and
one ledger. Ordered fallback is supported only for a definite insufficient
capacity rejection, within one admission and at most once per configured pool. Not
supported: concurrent controllers, multiple ledgers, warm pools, On-Demand
fallback, automatic zone or Region discovery and substitution, provider
selection, job retries, workflow rewrites, image construction and secret
distribution.

Observation has its own bound. Its per-run console-read budget is independent of
`controller.max_instances`: a supported drain above the ceiling is reported, not
refused, and only more than 16 unfinished non-terminal candidates refuse a run.
