# worker-observation Specification

## Purpose
Define bounded, secret-safe evidence about what the workers this deployment
owns reported on their own instance consoles, expressed as deduplicated events
and one Prometheus textfile, so a launch that never reaches the queue is
visible as an event rather than as a stalled queue.

## Requirements

### Requirement: Provider-only bounded observation

The command MUST read evidence only from the provider console of instances that carry this
deployment's ownership tags. It MUST NOT call the queue interface, hold a queue
credential, or mutate any provider resource. It MUST bound one run at a small fixed number
of console reads and a fixed number of bytes per console.

#### Scenario: Owned instances are observed
- **WHEN** the deployment owns instances and the command runs
- **THEN** each owned instance contributes at most one console read
- **AND** a finished record contributes none
- **AND** no queue request is made and no resource is created, modified or terminated

#### Scenario: The bound is exceeded
- **WHEN** more unfinished non-terminal owned instances than `MAX_CONSOLE_READS` (16) are candidates in one run
- **THEN** the command refuses with `console_read_cap_exceeded` and exit code 2
- **AND** it writes no event and no metrics file

#### Scenario: An instance ages out
- **WHEN** the provider no longer knows one of the owned instance identifiers
- **THEN** that instance is skipped without failing the run

### Requirement: Closed marker vocabulary
The command MUST recognise only a closed vocabulary: a step name from the shipped first-boot script's fixed set; the `bootstrap one-job <outcome> rc=<n>` marker with outcome `completed`, `failed` or `timeout`; the `bootstrap exiting rc=<n>` status, which now reports the one-job process's real status; and fixed failure kinds. The process marker MUST NOT be read as a Forgejo job verdict, and no console text MAY be published, so truncation MUST NOT be used as redaction.

#### Scenario: A worker registers
- **WHEN** a console contains the registration step marker
- **THEN** the instance records a registration event naming that step
- **AND** no console text is emitted

#### Scenario: A worker's one-job process ends
- **WHEN** a console contains one `bootstrap one-job completed|failed|timeout rc=<n>` marker
- **THEN** the instance records one `job-process` event naming that outcome and status
- **AND** no job verdict or console text is published

#### Scenario: An unshipped step name or unrelated text
- **WHEN** a console line names a step outside the fixed set, or matches no marker
- **THEN** it is ignored and never reaches the event stream

#### Scenario: An unshipped process outcome
- **WHEN** a console line names a one-job outcome outside `completed`, `failed` and `timeout`, or pairs an outcome with a status the bootstrap cannot emit
- **THEN** it is ignored and never reaches the event stream

### Requirement: Failure classification publishes a kind only

A failure line MUST be classified into one allowlisted kind, and the kind is
the whole contribution: the line, its fields and any truncated copy MUST NOT be
published.

#### Scenario: A worker fails before registering
- **WHEN** a console contains a failure line that matches one allowlisted kind
- **THEN** the instance records one failure event naming that kind
- **AND** the matched line is not published

### Requirement: At-least-once event delivery with a stable identity

Each observation MUST carry an identity derived from the instance and the
marker. A crash between publishing an event and persisting the dedupe record
MAY repeat that observation on the next run; it MUST NOT publish a different
identity for it.

#### Scenario: The record is lost between publication and persistence
- **WHEN** an event was published and the persisted record does not contain it
- **THEN** the next run may publish the same observation again
- **AND** both publications carry the same identity

#### Scenario: The record is lost or corrupt
- **WHEN** the persisted observation record cannot be read or is structurally invalid
- **THEN** the command replaces it, notes the rebuild in its result, and continues

### Requirement: Rebuildable dedupe state

The command MUST persist what it has already emitted, MUST prune those
per-instance records after a fixed retention, and MUST treat the record as
derived observation that never influences admission, launch or termination.

#### Scenario: The same console is read twice
- **WHEN** the command runs twice over the same console content
- **THEN** the second run emits no new event for that content

### Requirement: Stable metrics textfile

The command MUST write one Prometheus textfile atomically, MUST expose counters
that do not fall when an instance terminates or when a per-instance record
expires, and MUST expose a per-run timestamp that a consumer can use to detect a
stopped exporter. Cumulative counters MUST be persisted separately from the
expiring per-instance records.

#### Scenario: A successful run
- **WHEN** the command completes
- **THEN** the textfile names the deployment on every series
- **AND** the run timestamp reflects that run
- **AND** launches and registrations are counters

#### Scenario: A record expires
- **WHEN** a per-instance record passes the retention window
- **THEN** the record is pruned
- **AND** the cumulative counters keep the contribution it made

#### Scenario: The write fails
- **WHEN** the textfile cannot be replaced
- **THEN** the previous textfile is unchanged and the command exits 1

### Requirement: Every input is validated before it is republished

The command republishes four inputs: the instance list and its ownership tags,
the persisted observation record, the existing event file and the ledger. Each
MUST be accepted only when it matches its documented schema, and an invalid
value MUST be dropped or bucketed rather than copied into an output.

#### Scenario: A foreign ownership tag
- **WHEN** an owned instance carries an operation tag this deployment did not generate
- **THEN** the tag is omitted from events and from the rewritten record

#### Scenario: A malformed persisted identity or metadata value
- **WHEN** the record holds an identity, instance key, zone, state or exit code outside the closed vocabulary
- **THEN** that value is dropped, the record is rebuilt, and the run continues

#### Scenario: A historical event line no longer matches the schema
- **WHEN** the existing event file holds a line that does not validate against its own kind's schema, or one that belongs to another deployment
- **THEN** the line is dropped when the file is rewritten and the result notes the drop

#### Scenario: A record cannot be aged
- **WHEN** a persisted record has no usable retention timestamp
- **THEN** the record is dropped and the result notes the rebuild

#### Scenario: A ledger row carries an unknown state
- **WHEN** a ledger operation state is outside the ledger's lifecycle vocabulary
- **THEN** the row is counted under a fixed `invalid` state and the result notes it

### Requirement: Degraded sources do not fail the run

Evidence about workers MUST not depend on the ledger. When the ledger is absent
or unreadable the budget series MUST be omitted and the omission reported, and
the console evidence MUST still be produced.

#### Scenario: The ledger is unavailable
- **WHEN** the ledger cannot be opened read-only
- **THEN** the run still writes events and the remaining metrics
- **AND** the result records that ledger series were omitted

### Requirement: A record finishes only after observed termination

The read budget MUST be spent only on unfinished records. A record is finished only when
it holds an exit marker and a read observed the worker `terminated` or `stopped`. An exit
marker alone MUST NOT finish a record, because the bootstrap can finish while the instance
and its console carry on. A final state alone MUST NOT finish a record, because the provider
can publish the console minutes after the end. Each unfinished listed worker is a candidate
on every run.

#### Scenario: Console exit marker is not termination
- **WHEN** a console read shows an exit marker while the provider still reports the instance live
- **THEN** that record is not finished
- **AND** the instance remains a candidate on the next run

#### Scenario: The console is published after the end
- **WHEN** a read of a `terminated` worker returns an empty console and a later run reads the full console
- **THEN** the later run publishes each marker once and counts the worker as registered
- **AND** the worker is never counted as unregistered
- **AND** the record is finished

#### Scenario: A damaged record of an ended worker is not read again
- **WHEN** the loader clears the exit code of an ended worker's record whose exit marker was published
- **THEN** the published exit marker counts as one the record holds
- **AND** the record is finished, no run reads its console again, and it stays no evidence

#### Scenario: The end of a worker is dated once
- **WHEN** a read first observes a worker `terminated` or `stopped`, and later runs read it again
- **THEN** the record's `ended` holds the time of that first read and only `seen` moves
- **AND** a record written without `ended` takes its `seen` as `ended` when it is loaded

#### Scenario: A repeated read finds nothing new
- **WHEN** an ended worker without an exit marker is read again and the console is still empty
- **THEN** the run publishes no event for it and only the read time of its record changes

### Requirement: An unregistered worker is counted only on final evidence

A worker that shows no registration MUST be counted as unregistered only when its record
holds an exit marker, or when a read observed it `terminated` or `stopped`, the provider no
longer lists it and its last read is more than one hour old. One inventory without the
worker is not sufficient, because the provider inventory is eventually consistent. A run
that refuses MUST NOT count a worker. A record MUST add at most one to each counter.

#### Scenario: An exit marker without a registration
- **WHEN** a console shows an exit marker and no registration step
- **THEN** the worker is counted as unregistered in that run

#### Scenario: The console never appears
- **WHEN** a read observed a worker `terminated` without a registration, the provider no longer lists it, and its last read is more than one hour old
- **THEN** the worker is counted as unregistered once

#### Scenario: An ended worker is missing from one inventory
- **WHEN** the provider omits an ended worker from one inventory, lists it again, and its console then shows the registration
- **THEN** the worker is counted as registered and not as unregistered

#### Scenario: A worker disappears before a final state was read
- **WHEN** the provider no longer lists a worker whose record holds no exit marker and whose last read observed no final state
- **THEN** the worker is not counted as unregistered

#### Scenario: A record that was already counted shows a registration
- **WHEN** a record that an earlier run counted as unregistered shows a registration
- **THEN** the worker is counted as registered as well, because a counter cannot go down

### Requirement: Turnover defers surplus candidates rather than refusing

A finished record MUST NOT be read again, and live workers MUST be read before
termination history. Surplus candidates the run will not read MUST be deferred and
reported, and read on a later run when the budget allows. The deferral
applies while the unfinished non-terminal candidates fit within the per-run read budget;
above it the command MUST refuse under the refusal requirement, because live evidence
cannot be covered in one run.

#### Scenario: Surplus terminal history is deferred
- **WHEN** the unfinished non-terminal candidates fit within the per-run read budget and terminal owned instances push the candidate count above it
- **THEN** the run reports `console_read_deferred` and does not refuse

#### Scenario: Turnover exceeds the per-run read budget
- **WHEN** the provider still lists terminal owned instances and the run has more
  candidates than the per-run read budget, while its unfinished non-terminal
  candidates fit within that budget
- **THEN** the run reads up to the budget and reports the deferral
- **AND** it publishes the events and metrics for the records it read
- **AND** the deferred records are candidates on a later run

### Requirement: Termination history is read in a fair order

A first read is a candidate that no read observed in a final state; a repeated read is
any other candidate, whatever its state now. The run MUST read first reads before
repeated reads: non-terminated ones, then terminated ones, each in provider order, and
MUST publish them before any repeated read. Repeated reads MUST use only the budget
first reads leave, oldest read first, and MUST stop near the run's time limit; a refused
one MUST NOT stop the others. A repeated read only adds evidence.

#### Scenario: More ended workers than the remaining budget
- **WHEN** repeated reads exceed the budget that the first reads leave, over several runs
- **THEN** each run reads those with the oldest last read
- **AND** while no new ended worker is listed, no ended worker is deferred on every run

#### Scenario: A repeated read never defers a first read
- **WHEN** repeated reads would fill the budget, or a worker read `stopped` is now `shutting-down`
- **THEN** the run makes every first read that the budget allows without repeated reads, in the same order

#### Scenario: A repeated read fails
- **WHEN** the provider refuses a repeated read after the first reads succeeded
- **THEN** the run dates that record as read, makes the later repeated reads, and reports `console_retry_failed` and `console_read_deferred`

#### Scenario: The run is stopped during repeated reads
- **WHEN** the unit stops the run while it makes repeated reads
- **THEN** the first reads and the repeated reads made before the one in progress are already published

#### Scenario: Repeated reads run out of time
- **WHEN** the run has used its time for repeated reads, measured on a monotonic clock
- **THEN** the run starts no further repeated read, keeps every read made, and reports `console_read_deferred`

#### Scenario: A stopped worker was read
- **WHEN** a worker that an earlier read observed `stopped` has no exit marker and live workers are candidates
- **THEN** the live workers are read first

### Requirement: Observation refuses only when owned instances exceed the limit

The read budget is independent of the admission ceiling. More non-terminal owned
instances than `controller.max_instances` MUST be reported with
`above_configured_limit`, not refused: a supported drain still writes events and
metrics. A deferred run MUST report the deferral and MUST NOT present itself as
complete. The command MUST refuse, writing no file, only when unfinished
non-terminal candidates exceed `MAX_CONSOLE_READS` (16), with
`console_read_cap_exceeded`.

#### Scenario: A supported drain is reported, not refused
- **WHEN** two non-terminal owned workers run with `controller.max_instances` set to 1
- **THEN** the decision is `reported` with two console reads and the `above_configured_limit` note
- **AND** the events file and the metrics file are both written

#### Scenario: Live workers exceed the read budget
- **WHEN** 17 unfinished non-terminal owned workers are candidates in one run
- **THEN** the command refuses with `console_read_cap_exceeded` and exit code 2
- **AND** it writes no event and no metrics file

#### Scenario: Turnover is not a bound violation
- **WHEN** the number of owned instances exceeds the configured limit but every one is reported `terminated`
- **THEN** the command does not refuse
