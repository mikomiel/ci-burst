# Observation

Part of the [operator contract](operations.md).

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

`export` refuses (`OUTPUT_REFUSED`, exit 2) before it reads the ledger or the
provider or writes a file if one of these conditions holds:

- `--metrics-file`, `--events-file` or `--state-file` names a directory, the
  configuration file, the ledger, its `-wal`, `-shm`, `-journal` or `.lock`
  file, or the configuration history beside the state file.
- Two output options name the same file. The message names both options.
  Choose separate paths and retry. Check the defaults above if you omit an option.
- The configuration history beside the state file is a hard link to the
  configuration file, a file of the ledger or a file of a notification channel.

The first two checks follow symbolic and hard links. Distinct files beside the ledger
are allowed.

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
one, or finds a link, a FIFO or a directory there, exits 1 before it writes or
replaces any file.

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

A marker counts only at the start of a console line, or directly after the
cloud-init prefix. Only a line feed ends a line. The same text later in a line is
ignored, so a marker that starts in the middle of another writer's line is lost.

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
an exit marker, or until the provider no longer lists it. Tell an idle
worker from a finished one by this step and the missing `job-process` event,
never by `rc=0` alone.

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

[runner-setup.md § Worker bootstrap](runner-setup.md#worker-bootstrap) owns how
the notice is read. A notice during registration is not observed. The watcher
keeps trying to signal the runner for up to two minutes.

A run without new events does not write or replace the file, so its inode and
its bytes stay as they are. A run with new events appends only its lines to the
same file and leaves the earlier bytes unchanged, so a collector that reads the
file by path sees one growing file. The file is replaced whole only when the new
lines would pass the size bound; the replacement keeps the newest whole lines up
to half the bound, which is also how a new file is created. An interrupted append
can leave an incomplete last line: the next run that appends drops that tail
before its own lines and reports the `event_tail_dropped` note. A run without new
events leaves such a tail as it is.

Delivery is at least once. `id` is derived from the instance and the marker, so
a repeat after a crash between publishing an event and saving the dedupe record
carries the same identity and a consumer can drop it. `export` publishes the
events, then saves the dedupe record before it replaces the textfile. A run that
cannot write the textfile keeps the record that it saved, so the next run does
not emit those events again. The dedupe record keeps what was
already emitted and is pruned after seven days; deleting it loses the history and
the cumulative counters. It can change a decision in one way only: `apply` and
`plan` read the record as a brake after repeated futile launches ([Futile launch
hold](troubleshooting.md#futile-launch-hold)).

### The metrics textfile

Every series carries the deployment label. `ci_burst_worker_launches_total`,
`ci_burst_worker_registered_total` and `ci_burst_worker_unregistered_total` are
cumulative counters kept separately from the expiring per-instance records, so
they do not fall when an instance ages out of the provider's record window or
when a record is pruned. Only a lost, damaged or unreadable dedupe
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
`ledger_omitted` note in the JSON result — when it cannot be read. The result
then also carries `fleet_omitted` and `apply_pass_omitted`.
`ci_burst_export_last_run_timestamp_seconds` is what a consumer uses to detect a
stopped exporter, and a consumer sees a new value only after the textfile reaches
the collector. `export` saves the dedupe record under the modification time that
the record had, then replaces the textfile at `--metrics-file`, and last, after the
event file (when the run has events to add) and the textfile,
advances the record's modification time, which is the heartbeat that `apply`
reads ([Futile launch hold](troubleshooting.md#futile-launch-hold)). So a textfile
never carries a total that the record lacks. A run that cannot save the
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
replaces it, and no later run lowers a total that it has read. A run that read its record and then
stops after it replaced the textfile, or cannot replace it, leaves the record
level with the textfile or ahead of it, under the modification time that it read,
and a later run writes totals that are not lower, even when an instance has left
the provider's inventory in between. A run that could not read its record
restarts the counters, as for a deleted record (see above), and saves the new
record under the epoch.

### Bounds

| Bound | Value |
| --- | --- |
| console reads per run | 20, or five for each four unfinished live workers when that is more, over the records that can still carry new evidence |
| non-terminal owned instances | above `controller.max_instances`: reported with `above_configured_limit` |
| time for first reads | no first read starts 120 seconds or more after the first one |
| bytes read per console | the last 64 KiB |
| error kinds per instance | 3 |
| published console text | none |
| event file | appended in place; replaced above 4 MiB and cut to 2 MiB |
| dedupe record | pruned after 7 days |

The table above bounds one export run. `controller.pass_deadline_seconds` bounds
one `apply` pass
([Scheduler, cleanup and rollback](scheduling.md#scheduler-cleanup-and-rollback)).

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
a repeated read, whatever its state now. First reads go first: live workers, whose consoles
still grow, then terminated ones, each in provider order. A run with more than 20 first
reads makes them in a new random order, so a run that ends at the time limit does not
leave out the same workers each time. A `stopped` worker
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

A run with more candidates than its read budget defers the surplus terminal
history with the note `console_read_deferred`, and a later run picks it up while
it is still visible.
A deferred run is partial observation: the note is the
signal, and the run must not be read as complete evidence.

Each console is read by its own call, so one refused read costs only that worker:
the run publishes the others and notes `console_read_failed` and
`console_read_deferred`. No first read starts 120 seconds or more after the first
one, so stalled reads do not use up the start timeout of the unit. The read of the
[router](#router) comes first and is part of these 120 seconds. The workers
left wait for a later run (`console_read_deferred`). When no first read answers, the run refuses and writes
nothing, so the record ages and a provider outage is not reported as a quiet
fleet. Each worker's record holds in `console` what its last read gave: `read`
(text), `empty` (no text) or `failed` (refused, or a repeated read that did not
answer in time). A worker that no read ever answered has no record.

The read budget follows the unfinished live workers, not the configured fleet
size. It selects each of them and some ended workers, and the 120 seconds of the
first reads bound the run. A deployment running more non-terminal owned workers
than its configured
`controller.max_instances` is a supported drain: the run reports
`above_configured_limit` and still writes both artefacts. `shutting-down`,
`stopping` and `stopped` still occupy a slot, so the count matches the
controller's.

An instance without the ownership tags — a hand-launched canary — is invisible
here on purpose; read its console directly with the provider CLI instead. The one
exception is the state, not the console, of the configured [router](#router).
When the provider lists no owned instance, the run continues and notes
`no_owned_instances`.

What the command reads from the provider, the ledger and its record is validated
before it is published. An ownership tag that is not one this deployment generated
is omitted; a record or an instance key that no longer matches the schema is
dropped (`state_rebuilt` in the result), but a damaged registration value does not
drop its record (below); a record with no usable retention timestamp is dropped
rather than kept forever; a ledger state outside the ledger's own vocabulary is
counted as `invalid` (`ledger_state_unknown`). None of those is a failure: derived
evidence that cannot be validated is discarded, not published.

The event file is the command's own output, and its earlier lines are not checked
again. A run carries those lines forward as they are, appends its new lines to
the same file and replaces the file whole only above the size bound, where the
oldest lines are dropped whole. An interrupted append can leave one partial last
line; the next run that appends drops it and notes `event_tail_dropped`. Do not
edit the file by hand.

The same rule covers the decoding of the record. `export` refuses a record file
that holds `NaN`, `Infinity` or `-Infinity`, or in which a JSON object names a
member twice, at any level. It writes neither. It drops such a file whole and
notes `state_rebuilt`, so the emitted history and the cumulative counters start
again, as when the record is deleted, and the run reads again the consoles that
it selects within its read budget. The launch hold reads the same file with the
same two refusals ([Futile launch hold](troubleshooting.md#futile-launch-hold)), so `export` carries no record over from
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
The hold refuses such a file ([Futile launch hold](troubleshooting.md#futile-launch-hold)). `export` keeps the record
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
marker again. The residual cases of the
[Futile launch hold](troubleshooting.md#futile-launch-hold) give the limit.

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

## Fleet snapshot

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

Forgejo returns the list in pages, and the read follows them to the end. A page
that is refused, or a list that takes longer than `forgejo.timeout_seconds`,
refuses the whole read. Forgejo sorts the list by the last contact of each runner,
so a runner can move between two pages during the read. It counts once, and the
pages are read again while the list is shorter than the total that Forgejo reports.
A runner that registers or ends during the read can still change the count by one.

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

The controller writes the counts to the ledger (`fleet_observations`,
one row per successful pass, pruned after seven days) and keeps the previous
pass when the read fails. It reads the snapshot only after the admission
decision is fixed, and after the launch when the pass launches; it skips the
read when the remaining pass budget is below the configured Forgejo timeout.
Either case reports `fleet.available: false` and never changes the decision. `status` prints the
newest row. `export` emits `ci_burst_fleet_active_registrations`,
`ci_burst_fleet_running_attempts` and `ci_burst_fleet_idle_registrations` as
gauges, plus `ci_burst_fleet_observation_timestamp_seconds`; a snapshot older
than fifteen minutes is not published as current (`fleet_stale` in the result)
and only its timestamp remains, so an alert can fire on staleness itself. When
the ledger holds no snapshot, or the read of it fails, `export` notes
`fleet_omitted` and publishes no fleet series.

## Last apply pass

Each `apply` pass that reaches its end writes one record to the ledger: the time,
the decision, the first reason and the unmet demand of the pass. The record
replaces the one before it. `export` publishes it as three gauges:

| Series | Value |
| --- | --- |
| `ci_burst_apply_last_pass_timestamp_seconds` | Unix time at which the pass ended |
| `ci_burst_apply_last_decision{decision,reason}` | always 1 |
| `ci_burst_apply_unmet_demand` | waiting jobs that the pass wanted to cover and did not |

The labels come from fixed lists. `decision` is `wait`, `refused`, `launched`,
`resumed`, `launch_failed`, `uncertain` or `cleanup_failed`. `reason` is the first
reason code of the pass, or the code of its refusal when it lists no reason, or
`none`. The table in `ci_burst/explain.py` gives the meaning of each code. A value
outside these lists is `other`.

The unmet demand is the demand of the pass less its recent launches and less the
workers that it launched, and never below zero. A job that the queue wait still
holds back is not part of the demand. The series is absent when the pass made no
admission decision, for example after a refused queue read or an expiry cleanup.

A pass that stops with an error before its end writes no record, for example when
the configuration is not qualified, the ledger is locked or the inventory read
fails. The timestamp then gets old, also while the apply timer is stopped and
`export` still runs, so alert on its age. `plan`, `explain`, `status` and `reap`
write no record. When the write fails, the pass keeps its decision and exit code,
reports `pass_record_refusal`, and the earlier record stays.

All three series are absent until a pass is recorded. `export` then notes
`apply_pass_omitted`, as it does when it cannot read the record. The other series
stay. The JSON result gives the record as `apply_pass`. The first record adds one
table to the ledger and does not change the schema version, so an earlier release
still opens the file.

## Operator pause

`export` also publishes the operator pause
([Pause and resume](container.md#pause-and-resume)):

| Series | Value |
| --- | --- |
| `ci_burst_pause_active` | 1 while a pause is in force, also when its state cannot be read; else 0 |
| `ci_burst_pause_until_timestamp_seconds{reason}` | Unix time at which the pause ends |

The second series exists only for a readable pause in force. Its `reason` label is
the text of the operator, so it must hold no secret. The series can be late by one
run of `export`.

## Router

When the configuration names [the router](configuration.md#router-instance-id), each
`export` run asks the provider once for its state. The export identity already has the
permission for this, `ec2:DescribeInstances`.

| `ci_burst_router_running` | Meaning |
| --- | --- |
| 1 | the provider reports the state `running` |
| 0 | the provider reports any other state, or does not know the instance id |
| no series | the state is not known, or the feature is off |

There is no series when the read fails or its answer cannot be trusted. The run then
notes `router_state_omitted`, keeps every other series and does not fail. There is also
no series, and no note, when the key is not set.

The value 1 does not prove that a worker has a path out: the forwarding or the tunnel
can fail on a running instance. The instance id is not in the series, the events or
the panel.

## Spot prices of watched types

With [`aws.watch_instance_types`](configuration.md#watch-a-type), each `export` run reads
the Spot prices of the listed and watched types in one `ec2:DescribeSpotPriceHistory`
request (more pages only when the answer is long).

| Series | Meaning |
| --- | --- |
| `ci_burst_spot_price_micros{instance_type,availability_zone,use}` | the price of one hour, in micros; `use` is `listed` or `watched` |
| `ci_burst_cheaper_type_available{instance_type}` | 1 when the watched type is cheaper by `aws.watch_saving_percent`, else 0 |

For example, with an invented price:

```text
ci_burst_spot_price_micros{deployment="example",instance_type="m6g.xlarge",availability_zone="eu-central-1a",use="watched"} 19000
ci_burst_cheaper_type_available{deployment="example",instance_type="m6g.xlarge"} 1
```

A type or zone without a current price has no series, never 0. The second series also
needs a price of every listed type. The read comes after the console reads and uses only
the time that they left. When the read fails, the run notes `spot_prices_omitted`, keeps every
other series and does not fail. Without a watch list there is no request and no series.

## Sample alerts

Each condition is one PromQL expression. It assumes that Prometheus, on a host
that is not the cleanup host, scrapes the textfile from the scaler host and the
`node_` series from the cleanup host. Those two series belong to the Prometheus
node exporter, not to ci-burst. Its
[systemd collector](https://github.com/prometheus/node_exporter/blob/master/collector/systemd_linux.go)
is off by default; start the exporter with `--collector.systemd`. The thresholds
fit the timers in `deploy/`. With several deployments or cleanup hosts, add a
label matcher for each to the conditions that use `absent`.

| Alert | Condition | Hold | First step |
| --- | --- | --- | --- |
| Export stopped | `absent(ci_burst_export_last_run_timestamp_seconds) or time() - ci_burst_export_last_run_timestamp_seconds > 600` | 5m | `systemctl status ci-burst-export.service`; then [the metrics textfile](#the-metrics-textfile) |
| No finished apply pass | `absent(ci_burst_apply_last_pass_timestamp_seconds) or time() - ci_burst_apply_last_pass_timestamp_seconds > 900` | 5m | `journalctl -u ci-burst-apply.service -n 50` on the scaler host |
| Jobs wait and no worker comes | `(ci_burst_apply_unmet_demand > 0 or (ci_burst_apply_last_decision unless ignoring(decision, reason) ci_burst_apply_unmet_demand)) unless on(deployment) ci_burst_pause_until_timestamp_seconds` | 15m | Read the `reason` label of `ci_burst_apply_last_decision` (`slot_busy` means a full fleet); then `ci-burst explain` and [When nothing launches](troubleshooting.md#when-nothing-launches) |
| Fleet snapshot is old | `absent(ci_burst_fleet_observation_timestamp_seconds) or time() - ci_burst_fleet_observation_timestamp_seconds > 900` | 5m | `ci-burst status`; then [Fleet snapshot](#fleet-snapshot) |
| Router is down | `ci_burst_router_running == 0` | 10m | Start the instance, or [replace the router](router.md#8-replacing-or-removing-the-router); after a replacement, check `aws.router_instance_id` |
| A watched type is cheaper | `ci_burst_cheaper_type_available == 1` | 1h | Information only: check [the conditions for that type](configuration.md#watch-a-type) before you list it |
| Worker did not register | `increase(ci_burst_worker_unregistered_total[1h]) > 0` | 0m | [Worker evidence](#worker-evidence) |
| Launch outcome is unknown | `ci_burst_ledger_operations{state="uncertain"} > 0 or ci_burst_ledger_operations{state="intent"} > 0` | 15m | `ci-burst status`; then [Close an unresolved launch](troubleshooting.md#close-an-unresolved-launch) |
| Cleanup did not run | `absent(node_systemd_timer_last_trigger_seconds{name="ci-burst-reap.timer"}) or time() - node_systemd_timer_last_trigger_seconds{name="ci-burst-reap.timer"} > 900` | 5m | `systemctl list-timers 'ci-burst-*'` on the cleanup host; then [the install steps](container.md#scheduled-operation-with-systemd) |
| Cleanup keeps failing | `max_over_time(node_systemd_unit_state{name="ci-burst-reap.service",state="failed"}[15m]) == 1` | 30m | `journalctl -u ci-burst-reap.service -n 50` on the cleanup host; then [Cleanup result](troubleshooting.md#cleanup-result) |

The second part of "Jobs wait and no worker comes" covers passes that made no
admission decision, for example because the queue read was refused or the cleanup
failed. The last part silences both during a readable pause. An unreadable pause
state has no such series, so the alert still fires for it.
"Router is down" does not fire when the series is missing, because a missing series
says that the state is not known and not that the router is down. Look for
`router_state_omitted` in the result of `ci-burst-export.service`. Where the key is set,
you can alert on this too, with `absent(ci_burst_router_running)` and the same hold.
"Cleanup did not run" also fires for a timer that was never enabled and for a
cleanup host that is down: the series is then absent, zero or old. Without that
exporter, run a scheduled `systemctl show` check that reports to another host,
and alert there when the reports stop. Do not page on a failed
`ci-burst-apply.service` alone: exit code 2 also covers normal limits, such as
an exhausted allowance.

## Prune runner registrations

Forgejo 17.0.1 removes an ephemeral registration only after its runner ran a job,
so a worker that ends without one leaves an `offline` registration for ever.
`prune-registrations` deletes those. It is its own job, timer and write token, so
`apply` never holds a token that can delete a runner. It is off until the table
exists; [deployment.md](deployment.md#6-install-the-units) installs it.

```toml
[registration_cleanup]
token_file = "/etc/ci-burst/forgejo-registrations.token"  # exactly one of token_file or token_env
# token_env = "CI_BURST_REGISTRATION_TOKEN"
cap = 20                                   # 1 to 100 deletions per run
margin_seconds = 600                       # 300 to 3600, added to the worker lifetime
```

The prune's token source must differ from the queue's: the loader refuses the
same resolved token file path, and `--apply` refuses when both configured sources
yield the same non-empty token value. `token_file` is resolved against the
configuration file directory and follows the secure file rules in
[configuration.md](configuration.md#configuration) ([container.md](container.md#forgejo-token)
shows the mounted form).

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
a state file that resolves to the ledger, and `--apply` while the two configured
token sources resolve to the same token value. A missing or unreadable state file starts every
clock again, which only delays a deletion. `state_reset` is `true` only for an
unreadable one. A link, a file that
is not regular and a file above 16 MiB count as unreadable.

When the job is off, delete a registration by hand in the repository's Actions
runner settings, or with `DELETE /api/v1/repos/{owner}/{repo}/actions/runners/{id}`,
only after its worker ended.
