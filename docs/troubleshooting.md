# Troubleshooting

Part of the [operator contract](operations.md).

Run this first. It reads what `plan` reads, changes nothing and prints each
reason with its next step:

```sh
ci-burst explain --config deployment.toml
```

On a container host, run it as described in
[Run one command manually](container.md#run-one-command-manually).

| Symptom | Go to |
| --- | --- |
| Nothing launches | [When nothing launches](#when-nothing-launches) |
| An operation stays in state `intent` or `uncertain` | [Close an unresolved launch](#close-an-unresolved-launch) |
| `recent_launches_futile` | [Futile launch hold](#futile-launch-hold) |
| `owned_state_discrepancy` | [Durable state and ownership](state.md#durable-state-and-ownership) |
| `FORGEJO_CONTRACT_UNQUALIFIED` | [Qualifying live support](contracts.md#qualifying-live-support) |
| `cleanup_degraded` or `cleanup_failed` | [Cleanup result](#cleanup-result) |
| A job waits although a worker was launched | [Worker evidence](observation.md#worker-evidence) |
| Offline runner registrations accumulate | [Prune runner registrations](observation.md#prune-runner-registrations) |
| The export metrics are stale | [The metrics textfile](observation.md#the-metrics-textfile) |
| Tracked spend differs from the provider bill | [Reconciling with the provider bill](costs.md#reconciling-with-the-provider-bill) |
| You must stop the controller or roll back | [Scheduler, cleanup and rollback](scheduling.md#scheduler-cleanup-and-rollback) |

## When nothing launches

1. Run `explain`. Follow the `next:` line of each `reason:`, then the last one.
2. If it reports `would_launch`, check that the `apply` unit runs and read its
   journal. `apply` also needs `forgejo.qualification = "live-verified"` and the
   supported worker lifetime.
3. Run `status` for the operations, the budget and the cloud inventory. It does
   not print the last decision; the journal does.

## Status semantics

`status` reports what is known and what is not. An EC2 `running` instance is not
a registered runner, a ready runner or a successful job. When the provider is
unavailable or cleanup cannot be confirmed, status reports the unresolved
operation and failure; it never reports clean completion, a successful job or
zero residual cost. It also reports the configured `controller.max_instances`,
the anchored window's `allowance`, `spend`, `committed`, `remaining` and
`launches`, the number of `busy_instances`, and the `hourly_ceiling` at that
limit (`(max_spot_price + incidental_per_hour) × max_instances`).

When status cannot open the ledger file or does not support its schema, it sets
`state.invalid`. It then reports `null` for `budget.spend`, `budget.committed`, `budget.remaining`,
`budget.launches`, `budget.busy_instances`, `slot.busy` and `slot.instances`,
because this usage is unknown. `slot.operations` is then empty, and
`slot.discrepancies` does not prove that an instance is unrecorded. When no ledger file exists, these values are zero
or `false`, except `budget.remaining`, which equals the allowance.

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

## Close an unresolved launch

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

## Futile launch hold

A persistent worker fault, such as a registration parameter the worker cannot
read or an image that lacks a command the bootstrap needs, makes every worker end
before it registers. The slot frees, the job still waits, and the claim grace no
longer covers it, so each pass would launch again. The hold thins that loop.

`apply` and `plan` read the record that `export` writes, at
`<ledger directory>/export/observed.json`. They never write it. Only `export` writes
it: a hand edit, or a record that lost some of its fields, is outside what the
brake promises, and it can hold launches until the window passes or count a
worker twice. The read makes no
provider or queue call. It looks up only the operations of the workers that ended
in the window, in the ledger that the pass has open (see below). A failed ledger
read stops the pass; it does not count as missing evidence. They open the file without blocking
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
pass looks them up by identifier at the decision, in the ledger that it has open.
`apply` holds the writer lock and changes no row between its reconciliation and
that lookup. A row counts
when its frozen request does not name another deployment and it holds the
configured Region and, in `apply`, the account that the pass resolved. The deployment is the
one that the scope check reads, the `ci-burst:deployment` tag of the frozen
request. A row with no readable tag is unbound, as in that check, and it counts; the
controller never writes such a row.
`export` writes the operation tag of any owned instance that the provider lists,
and reconciliation ignores a terminated instance that no ledger operation names.
The hold ignores it as well. When the ledger names an
instance for the operation, the record must be filed under that instance. When
the ledger names none, the operation alone is enough. A record that fails this
check is not counted, and it takes no place among the newest three. A ledger that
is empty, or absent for `plan`, leaves no evidence, and the hold stays open.

A rename does not carry the hold over. The procedure to change the deployment
name leaves the old rows in the ledger as history ([Durable state and
ownership](state.md#durable-state-and-ownership);
[Change the deployment name](deployment.md#change-the-deployment-name)),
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
created. The command exits 2, as it does for any refusal. `paused`, `pause_unreadable`, `slot_busy`,
`no_runnable_demand`, `queue_wait_not_reached`, `awaiting_claim` and an owned-state discrepancy keep
precedence.

Every decision that reaches the hold reports `launch_evidence` with the evidence
`state` and the `considered` and `futile` counts. The counts are `0` unless the
state is `fresh`. The states, in the order they are tested:

| State | Meaning |
| --- | --- |
| `missing` | no file at the path |
| `unreadable` | the file cannot be opened or read, is not a regular file (a FIFO, a directory) or is a link, or the reader failed in a way it did not foresee. A failed ledger read is not this state: it stops the pass |
| `stale` | the modification time is more than 600 seconds old, or after the controller clock. The reader reads the clock after it has taken the file's status from the open descriptor, so a heartbeat that `export` refreshes while the pass reads is not after the clock; the age, the record dates and the window all use that one reading |
| `malformed` | larger than 16 MiB, not UTF-8 JSON (a `NaN`, `Infinity` or `-Infinity` constant counts as not JSON), a JSON object that names a member twice at any level (a decoder keeps only the last value, and `export` never writes one; `export` refuses a constant and a repeat in the same way when it loads its own record, [Worker evidence](observation.md#worker-evidence)), another record version, or one record with a bad field the hold reads (a `seen` after the controller clock is one), an instance key that `export` rejects, or a registration marker (`job_process`, `spot_interruption`) of a shape that `export` does not write. The hold drops the whole file. When `export` loads its own record, it repairs or drops one bad record, and not the file ([Worker evidence](observation.md#worker-evidence)) |
| `fresh` | the hold is evaluated |

Only `fresh` evidence can hold. Every other state admits as if the hold did not
exist, and every other admission check still applies to a launch the hold lets
through. `export` stays optional: where it is absent, stopped or failing, the
record turns `missing` or `stale` and admission behaves as before. The record's
modification time is the heartbeat of the command's own work, and only a run
that completed its writes refreshes it
([The metrics textfile](observation.md#the-metrics-textfile) owns the order). A
refused run, or a run that fails before that step, lets it age. Until the time
that the record keeps is 600 seconds old, a hold can rest on the evidence that
the failed run read. The heartbeat does not cover publication: a failure in the
shipped unit's `ExecStartPost` leaves the record fresh, so a hold still rests on
it, while the collector's copy of the textfile is not replaced. `export`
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
- A damaged record whose only registration marker is lost, with its published
  marker, is no evidence and takes no place among the newest three. Three other futile workers can hold,
  because lost evidence cannot be recovered. When its worker had not ended, the
  run reads the console again, and the first case above applies to it: a
  registration line that has scrolled out of the console reads as futile.
- A ledger operation that names no instance counts every record that carries its
  tag. The controller launches one instance for each operation, so two such
  records need a tag that the controller did not write.
- `export` reads a [bounded number of consoles](observation.md#bounds) per run, so heavy turnover defers some
  records to later runs.
- Only the shipped first-boot script prints the markers. Workers of another
  script are no evidence, and the hold never trips for them.
- A marker that is cut, or that starts in the middle of another writer's line, is
  lost ([marker rule](observation.md#worker-evidence)).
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
report the hold ([Claim grace](admission.md#claim-grace)). Two levers exist, and neither is a clean resume:

| Lever | Effect |
| --- | --- |
| Delete the record | The next pass reads `missing` and admits. The next export run rebuilds records from the consoles that it reads within its per-run budget ([bounds](observation.md#bounds), live workers first) among the instances the provider still lists, about the last hour of ended workers, and stamps them with its own time. A surplus of ended workers waits for later runs while the provider still lists them. The hold can return for a full window. |
| Stop the export timer | The record ages past 600 seconds and the hold opens. Worker observation stops too. This is the one blunt lever. |
