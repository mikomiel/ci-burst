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
credential, or mutate any provider resource. It MUST read at most 20 consoles in one run, or five for each
four unfinished live candidates when that is more, and a fixed number of bytes per console,
and keep the end of a longer one.

#### Scenario: Owned instances are observed
- **WHEN** the deployment owns instances and the command runs
- **THEN** each owned instance contributes at most one console read
- **AND** a finished record contributes none
- **AND** no queue request is made and no resource is created, modified or terminated

#### Scenario: The bound is exceeded
- **WHEN** 40 unfinished non-terminal owned instances are candidates in one run
- **THEN** the run selects each of them for a read
- **AND** the time bound of the first reads still applies

#### Scenario: An instance ages out
- **WHEN** the provider no longer knows one of the owned instance identifiers
- **THEN** that instance is skipped without failing the run

#### Scenario: A console is longer than the byte bound
- **WHEN** the text of a console exceeds the bound
- **THEN** the command reads its last bytes, where the markers of a worker's end are

### Requirement: A refused read costs only its own worker

The run MUST read each console by itself, start no first read after a fixed time bound and publish the reads that answered. It MUST refuse and write nothing when no first read answers. A record MUST hold in `console` what the last read of its worker gave: `read` for text, `empty` for none, `failed` for a refused or unanswered read. A failed read MUST NOT create a record or remove an earlier observation. An absent marker MUST NOT be taken as proof that nothing happened.

#### Scenario: One first read is refused
- **WHEN** the provider refuses one first read of a run and answers another
- **THEN** the run publishes the answered read and reports `console_read_failed` and `console_read_deferred`
- **AND** a record that the refused worker already has holds `failed` and keeps its markers

#### Scenario: First reads are slow
- **WHEN** the time bound of the first reads ends before every first read has started
- **THEN** the run publishes the answered reads and reports `console_read_deferred`

#### Scenario: No first read answers
- **WHEN** the provider refuses every first read of a run
- **THEN** the command refuses with the provider's reason
- **AND** it writes no event, record or metrics file

#### Scenario: An answer without text
- **WHEN** the provider answers a read with no console text
- **THEN** the record holds `empty`

### Requirement: Closed marker vocabulary
The command MUST recognise only a closed vocabulary of console markers and fixed failure kinds. The process marker MUST NOT be read as a Forgejo job verdict. No console text MAY be published, so truncation MUST NOT be used as redaction.

#### Scenario: The vocabulary is closed
- **WHEN** the command reads a console
- **THEN** it recognises only: a step name from the shipped first-boot script's fixed set; the `bootstrap one-job <outcome> rc=<n>` marker with outcome `completed`, `failed` or `timeout`; the `bootstrap exiting rc=<n>` status, which now reports the one-job process's real status; the `bootstrap spot-interruption action=<action> host=<hostname> runner=<uuid|unknown>` marker; and fixed failure kinds
- **AND** in the interruption marker, `action` is in a closed set, `host` matches the shipped hostname pattern and `runner` matches the registration identifier's pattern or the shipped `unknown` fallback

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

#### Scenario: A Spot interruption marker
- **WHEN** a console contains `bootstrap spot-interruption action=<action> host=<hostname> runner=<uuid|unknown>` with every value one the bootstrap can emit
- **THEN** the instance records one `spot-interruption` event carrying that action, hostname and registration id
- **AND** the line's other text is not published

#### Scenario: An unshipped interruption value
- **WHEN** a console line names an action outside the closed set, a hostname that does not match the shipped pattern, or a registration id that is neither the identifier's shape nor `unknown`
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

The command MUST persist what it has already emitted, MUST prune those per-instance records after a fixed retention, and MUST treat the record as derived observation. The record MUST NOT influence admission, launch or termination, except through the one read-only brake that the bounded-operation capability defines, which only withholds launches. These obligations hold for a set of export files that has one writer (requirement "One writer per set of export files").

#### Scenario: The record is saved before the textfile
- **WHEN** a run writes its outputs
- **THEN** the command MUST save the record before it replaces the metrics textfile
- **AND** the textfile carries no total that the record lacks

#### Scenario: The modification time is the brake's freshness signal
- **WHEN** a save of a run has replaced the record and then the metrics textfile, even when nothing changed
- **THEN** the command MUST then advance the record's modification time, because that time is the brake's freshness signal
- **AND** each save writes the record under the time it starts from: for the first save the time of the record that the run read, or the epoch when it read none, and for a later save the time that the previous save advanced to, so a save that stops before it advances the time leaves that starting time
- **AND** that time marks the command's own saves, which repeated reads can follow within the same run, and does not mark the publication of the metrics textfile into the collector's directory, which the unit that runs the command does afterwards

#### Scenario: The record's format changes
- **WHEN** a change alters the record's version or a field that the brake reads
- **THEN** it MUST ship with the matching change to the brake's reader

#### Scenario: The same console is read twice
- **WHEN** the command runs twice over the same console content
- **THEN** the second run emits no new event for that content

#### Scenario: A run with nothing new still rewrites the record
- **WHEN** a successful run observes no new marker and no new instance
- **THEN** the record is rewritten and its modification time advances
- **AND** the run emits no new event

#### Scenario: A refused run leaves the record alone
- **WHEN** a run refuses because no first read answers
- **THEN** the record is not rewritten
- **AND** its modification time ages, so the brake sees it as `stale` after 600 seconds

#### Scenario: A run that cannot write its textfile keeps the record that it saved
- **WHEN** a run's first save wrote the record and then cannot replace the metrics textfile, so the command exits 1
- **THEN** the record stays as the run saved it, under the modification time of the record that the run read, or under the epoch when it read none
- **AND** the modification time ages, so the brake sees it as `stale` after 600 seconds
- **AND** the run published its events before it saved the record, so the next run does not emit them again

#### Scenario: A run that cannot write the record does not replace the textfile
- **WHEN** the first save of a run cannot replace the record, so the command exits 1
- **THEN** the command has not replaced the metrics textfile, so no collector reads a total that the record lacks, whether it reads the `--metrics-file` that the command writes itself or the copy that the shipped unit publishes
- **AND** the record keeps its modification time and ages, so the brake sees it as `stale` after 600 seconds
- **AND** the shipped unit does not publish the textfile into the collector's directory, because that step follows only a successful command, so the collector's last-run timestamp does not advance either

#### Scenario: A run that stops after it replaced the textfile cannot lower a counter
- **WHEN** a run replaces the metrics textfile and then cannot advance the record's modification time, or stops before it does
- **THEN** the record already holds the totals of that textfile, under the time that save started from, so it ages from that time and the brake sees it as `stale` once 600 seconds have passed since then
- **AND** a later run writes totals that are not lower, even when a worker has left the provider's inventory in between

#### Scenario: A run that read its record and cannot write its textfile cannot lower a counter
- **WHEN** a run read the record, its first save wrote it, and then the run cannot replace the metrics textfile, or an interrupt ends the run before that save replaced the textfile
- **THEN** the textfile is the previous one, and the record holds the totals of that run under the modification time that the run read, so the brake sees it as `stale` after 600 seconds
- **AND** a later run writes totals that are not lower, so no counter falls

#### Scenario: A later save fails after a completed save
- **WHEN** a run completed its first save and an error then stops a later save of its repeated reads
- **THEN** the command reports success with the note `console_retry_failed`
- **AND** the record's modification time is the one that the last advance that ran set

#### Scenario: A record that cannot be read restarts the counters
- **WHEN** a record exists and the run cannot read it: a read fails, even for a moment, or the path holds a link or a FIFO
- **THEN** the command treats it as a record that does not decode: it notes `state_rebuilt`, starts from an empty record and saves a regular file in its place
- **AND** the emitted history and the cumulative counters start again, as when the record is deleted, so the textfile of an earlier run can hold higher totals until a run replaces it
- **AND** the run saves the new record under the epoch, so a run that then cannot write its textfile leaves no fresh heartbeat
- **AND** the record carries neither the records nor the modification time of a link's target

#### Scenario: An event file that cannot be read fails the run
- **WHEN** the first save of a run finds an event file that it cannot read, or a link or a FIFO at the event path, or a directory that appeared there after the run started, whether or not the run has new events
- **THEN** the command exits 1 before it replaces the event file, the record or the textfile
- **AND** it opens the path without blocking, so a FIFO with no writer cannot stop it
- **AND** only a missing event file is an empty stream

#### Scenario: A later save cannot read the event file
- **WHEN** a run completed its first save and a later save finds an event file that it cannot read, or a link, a FIFO or a directory at the event path
- **THEN** that save replaces none of the event file, the record and the textfile
- **AND** the command reports success with the note `console_retry_failed`

#### Scenario: The unit cannot publish the textfile
- **WHEN** a run completes and writes the record, and the shipped unit then cannot publish the textfile into the collector's directory
- **THEN** the record's modification time has advanced, so the brake sees the record as `fresh`
- **AND** a hold still rests on the record, because the evidence in it was read
- **AND** the collector's copy of the textfile is not replaced, so its last-run timestamp does not advance

#### Scenario: The record is deleted
- **WHEN** the record is deleted
- **THEN** the controller reports the evidence state `missing` and admits as it would without the brake
- **AND** the next run rebuilds records from the consoles that it reads within its per-run read budget (live workers first) among the owned instances that the provider still lists, stamped with that run's time
- **AND** a console that it defers past that budget (`console_read_deferred`) waits for a later run while the provider still lists the instance
- **AND** the emitted history and the cumulative counters are lost as before

#### Scenario: A record that names a member twice is dropped whole
- **WHEN** the record holds a JSON object that names a member twice, at any level, or one of the constants `NaN`, `Infinity` and `-Infinity`
- **THEN** the command treats the file as one that does not decode: it drops it whole, notes `state_rebuilt` and starts from an empty record
- **AND** the emitted history and the cumulative counters start again, as when the record is deleted
- **AND** the brake's reader refuses the same files, so the command never keeps such a record and rewrites it with a fresh modification time

#### Scenario: A repeated instance key does not turn a registered worker into a hold
- **WHEN** the record names one instance key twice, a registered record first and a futile record last, beside two other futile records, and the command runs over those three finished workers, which fit within its per-run read budget
- **THEN** the command drops the file whole and reads the consoles of the three workers again
- **AND** when the console that it reads still shows the registration evidence, the worker is recorded as registered and the controller's reader finds no hold in the record that the run writes

#### Scenario: A record whose registration evidence is damaged is kept
- **WHEN** the record of an instance lacks `registered`, `steps`, `emitted`, `job_process` or `spot_interruption`, as a record that an older version wrote does, or holds a `job_process` or `spot_interruption` of a shape that the command does not write, a `steps` or `emitted` list with an element that is not text, or a `registered` flag that is not true or false
- **THEN** the command keeps the record with its valid values, its emitted markers and its counted flags, whether or not the provider still lists the instance
- **AND** it reads a `registered` flag that is not true or false as before this change: a value that Python counts as true is true
- **AND** no counter counts the launch, or what a counted flag already counts, again, and the run does not emit again a marker that it emitted before

#### Scenario: A published marker shows the registration
- **WHEN** the field that held registration evidence lost its value, and the record's `emitted` names the published marker of it (the registration step, a later step, a one-job process outcome or a Spot interruption notice)
- **THEN** the command and the brake's reader take that marker as registration evidence
- **AND** a record whose registration step was published is registered, and no counter counts that registration again

#### Scenario: A damaged record that shows no registration loses its exit marker
- **WHEN** a damaged record holds an exit marker and shows no registration evidence after the command kept its valid values
- **THEN** the command clears its exit marker and notes `state_rebuilt`
- **AND** the brake's reader finds no evidence in that record, because a worker that has ended is not read again and the record with its exit marker would be a futile launch that nobody observed

#### Scenario: A damaged record that still shows registration stays registered
- **WHEN** a damaged record still shows registration evidence: a `registered` flag, the registration step, a step that the shipped first-boot script prints only after registration, a one-job process outcome, a Spot interruption notice or a published marker of one of these
- **THEN** the command keeps its exit marker, and the brake's reader classifies the ended worker as registered
- **AND** three older futile workers do not hold

#### Scenario: A damaged record of a worker that had not ended is read again
- **WHEN** a damaged record shows a worker that has not ended, and the provider lists the instance
- **THEN** the run reads its console again within its per-run read budget, and the console can fill the damaged keys and supply the exit marker
- **AND** the run does not emit again an exit marker that it emitted before
- **AND** a worker whose console shows the exit marker, and that shows no registration evidence, counts as futile when it has ended, on what the console shows now

#### Scenario: A damaged record that the run does not read is no evidence
- **WHEN** more damaged records of workers that had not ended, and that the provider now lists as terminated, remain than the per-run read budget allows
- **THEN** the run reads at most that budget of consoles and notes `console_read_deferred`
- **AND** it keeps the other records, and they are no evidence

#### Scenario: Lost evidence is not recovered
- **WHEN** the damaged value of an ended worker was its only registration marker, the record holds no published marker of it, and three other workers are futile
- **THEN** the record is no evidence, and the three other workers can hold

#### Scenario: A record dated after the clock is kept
- **WHEN** the command loads a record whose `seen` is after the clock
- **THEN** it keeps the record, its registration and its emitted markers
- **AND** the brake reads the file as `malformed`, so the gate is open, until the clock reaches that date or a console read dates the record again
- **AND** it drops the record's exit marker, so a worker that registers before that date is not outranked by a futile record with a wrong date

#### Scenario: A value that the command keeps with its evidence is no damage
- **WHEN** a record holds a Spot notice whose registration identifier the command normalises, or a `steps` list with a name outside the vocabulary
- **THEN** the command keeps the record with the evidence that it carries and with its exit marker

#### Scenario: A bad provider state, operation or exit code leaves the record in place
- **WHEN** a record holds a `state`, `operation` or `exit_code` that the command cannot keep
- **THEN** the command keeps the record with that value replaced by null
- **AND** the brake's reader reads a null `state` or `operation` as no evidence for that record
- **AND** it reads a null `exit_code` as no futile evidence, while registration evidence in the same record still classifies the worker as registered

#### Scenario: The brake can read what the command writes
- **WHEN** the command writes a record for a worker that ended after printing the exit marker and no registration evidence
- **THEN** the controller's reader classifies that worker as futile
- **AND** it classifies a worker that registered as registered

#### Scenario: The brake accepts every marker the command writes
- **WHEN** the command writes a record with a one-job process outcome or a Spot interruption notice, including a notice whose registration id is null
- **THEN** the controller's reader accepts the file
- **AND** it classifies the worker as registered

### Requirement: Stable metrics textfile

The command MUST write one Prometheus textfile atomically, MUST expose counters that do not fall when an instance terminates or when a per-instance record expires, and MUST expose a per-run timestamp that a consumer can use to detect a stopped exporter. Cumulative counters MUST be persisted separately from the expiring per-instance records. When the ledger is readable, the textfile MUST also expose cost gauges.

#### Scenario: The ledger is readable
- **WHEN** the ledger can be read
- **THEN** the textfile MUST expose tracked spend, forward commitment, allowance and remaining allowance as gauges in micro-units of currency

#### Scenario: A successful run
- **WHEN** the command completes
- **THEN** the textfile names the deployment on every series
- **AND** the run timestamp reflects that run
- **AND** launches and registrations are counters
- **AND** spend, commitment, allowance and remaining allowance are gauges

#### Scenario: A record expires
- **WHEN** a per-instance record passes the retention window
- **THEN** the record is pruned
- **AND** the cumulative counters keep the contribution it made

#### Scenario: The ledger is absent or unreadable
- **WHEN** the ledger cannot be read
- **THEN** the cost gauges are omitted and the run reports that the ledger was omitted
- **AND** the worker counters and the run timestamp are still published

#### Scenario: The write fails
- **WHEN** the textfile cannot be replaced
- **THEN** the previous textfile is unchanged and the command exits 1

### Requirement: The last apply pass is recorded
The controller MUST keep in the ledger one record of the last `apply` pass that reached its end: the time, the decision, the first reason code or else the refusal code, and the unmet demand. The unmet demand is the demand of the pass less its recent launches and the workers that it launched, never below zero. The record MUST NOT change the ledger schema version.

#### Scenario: A pass that leaves jobs waiting
- **WHEN** a pass launches fewer workers than the waiting jobs that no recent launch covers
- **THEN** the record holds the difference as the unmet demand

#### Scenario: A pass without an admission decision
- **WHEN** a pass ends without an admission decision, for example after a refused queue read
- **THEN** the record holds no unmet demand

#### Scenario: A pass that stops with an error
- **WHEN** a pass stops with an error before its end
- **THEN** the earlier record stays with its earlier time

#### Scenario: A preview
- **WHEN** a command observes without applying
- **THEN** the record does not change

#### Scenario: The record cannot be written
- **WHEN** the write of the record fails
- **THEN** the pass keeps its decision and exit code, reports the failed write and leaves the earlier record with its earlier time

#### Scenario: A ledger from before the record
- **WHEN** a pass writes its record to a ledger that has no table for it
- **THEN** the table is added in the same transaction, without a change to the schema version or to the existing rows

### Requirement: The last apply pass is published
The command MUST publish the time and the unmet demand of the recorded pass and, as labels of one series, its decision and reason. Each label MUST come from a fixed list of codes, and any other value MUST be published as `other`. A value that the record does not hold MUST have no series.

#### Scenario: A refused pass
- **WHEN** an `apply` pass ends as refused
- **THEN** the textfile of the next run gives its time, `refused` and its first reason

#### Scenario: A code outside the lists
- **WHEN** the record holds a decision or a reason that no list names
- **THEN** the textfile gives `other` for that label and not the stored text

#### Scenario: A ledger without a record
- **WHEN** the ledger holds no record, or the record cannot be read
- **THEN** the textfile has none of these series and keeps the other series

### Requirement: Every input is validated before it is republished

The command MUST accept the instance list and its ownership tags, the persisted
observation record and the ledger only where each matches its documented schema,
and MUST drop or bucket an invalid value rather than copy it into an output. The
event file is the command's own output: a run without new events MUST NOT write
or replace it, a run with new events MUST append only its lines to the same file,
and a run MUST replace the file whole only when it would pass the size bound.

#### Scenario: A foreign ownership tag
- **WHEN** an owned instance carries an operation tag this deployment did not generate
- **THEN** the tag is omitted from events and from the rewritten record

#### Scenario: A malformed persisted identity or metadata value
- **WHEN** the record holds an identity, instance key, zone, state or exit code outside the closed vocabulary
- **THEN** that value is dropped, the record is rebuilt, and the run continues

#### Scenario: A run without new events
- **WHEN** a run adds no event and the event file exists
- **THEN** the file keeps its bytes, its inode and its modification time

#### Scenario: Earlier event lines are carried forward
- **WHEN** the event file holds lines from earlier runs and a run adds new lines under the size bound
- **THEN** the same file holds the earlier lines byte for byte before the new lines
- **AND** it keeps its inode

#### Scenario: The event file passes its bound
- **WHEN** the file plus the new lines would pass the size bound
- **THEN** a run replaces the file whole with the newest whole lines up to half the bound

#### Scenario: An interrupted append
- **WHEN** the event file ends with an incomplete last line
- **THEN** the next run that appends drops that tail before its new lines and notes `event_tail_dropped`
- **AND** a run without new events leaves the file as it is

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
- **WHEN** the provider omits an ended worker from one inventory within one hour of its last read, lists it again, and its console then shows the registration
- **THEN** the worker is counted as registered and not as unregistered

#### Scenario: A worker disappears before a final state was read
- **WHEN** the provider no longer lists a worker whose record holds no exit marker and whose last read observed no final state
- **THEN** the worker is not counted as unregistered

#### Scenario: A record that was already counted shows a registration
- **WHEN** a record that an earlier run counted as unregistered shows a registration
- **THEN** the worker is counted as registered as well, because a counter cannot go down

### Requirement: Turnover defers surplus candidates rather than refusing

A finished record MUST NOT be read again, and live workers MUST be read before
termination history. The read budget of a run MUST hold every first read of a
non-terminal worker. Surplus candidates the run will not read MUST be deferred and reported, and
read on a later run when the budget allows.

#### Scenario: Surplus terminal history is deferred
- **WHEN** terminal owned instances push the candidate count above the per-run read budget
- **THEN** the run reports `console_read_deferred` and does not refuse

#### Scenario: Turnover exceeds the per-run read budget
- **WHEN** the provider still lists terminal owned instances and the run has more
  candidates than the per-run read budget
- **THEN** the run reads up to the budget and reports the deferral
- **AND** it publishes the events and metrics for the records it read
- **AND** the deferred records are candidates on a later run

### Requirement: Termination history is read in a fair order

A first read is a candidate that no read observed in a final state; any other is a
repeated read. The run MUST select first reads first: non-terminated, then terminated
ones, each in provider order; it MUST mix more than 20 at random. It MUST publish them before
repeated reads, which MUST use only the budget left, oldest read first, and stop near the
run's time limit; a refused one MUST NOT stop the others. A repeated read only adds
evidence.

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

#### Scenario: A run runs out of time
- **WHEN** more than 20 first reads are selected and the time bound leaves some of them out
- **THEN** each run reads them in a new order, so no worker is left out on every run

### Requirement: A fleet above the configured limit is reported

The read budget MUST NOT depend on `controller.max_instances`. More non-terminal owned
instances than the configured value MUST be reported with `above_configured_limit`, not
refused. A deferred run MUST report the deferral and MUST NOT present itself as
complete. The size of the fleet MUST NOT make the command refuse.

#### Scenario: A full fleet leaves reads for ended workers
- **WHEN** 16 live workers are candidates and four ended workers were never read
- **THEN** one run reads every live worker and the four ended workers

#### Scenario: A supported drain is reported, not refused
- **WHEN** two non-terminal owned workers run with `controller.max_instances` set to 1
- **THEN** the decision is `reported` with two console reads and the `above_configured_limit` note
- **AND** the events file and the metrics file are both written

#### Scenario: Live workers exceed the read budget
- **WHEN** 40 unfinished non-terminal owned workers run with `controller.max_instances` set to 1
- **THEN** the decision is `reported` with 40 console reads and the `above_configured_limit` note

#### Scenario: Turnover is not a bound violation
- **WHEN** the number of owned instances exceeds the configured limit but every one is reported `terminated`
- **THEN** the command does not refuse

### Requirement: One writer per set of export files

A deployment MUST give each set of export files (the record, its configuration history, the event file, the metrics textfile and the collector file) one writer: the shipped unit `ci-burst-export.service`, which systemd runs one at a time. An operator who runs `export` outside the unit MUST pass their own `--state-file`, `--events-file` and `--metrics-file` and MUST NOT write the unit's collector file. The command does not check this: its first two paths default to the unit's files.

#### Scenario: The history follows the state file
- **WHEN** a run passes its own `--state-file`
- **THEN** it keeps the configuration history in the directory of that file
- **AND** it shares that history with every other state file in that directory

#### Scenario: A manual export of the unit's files
- **WHEN** an operator wants an export of the unit's set of export files
- **THEN** they run `systemctl start ci-burst-export.service`, and systemd does not start a second instance while one runs

#### Scenario: A record changed by anything other than the command is outside the operator contract
- **WHEN** an operator or another tool edits the record, or a record loses some of its fields
- **THEN** the change is outside the operator contract, and the command and the brake make no promise about it beyond the checks that this specification already requires

### Requirement: Interruption evidence identifies the worker
The `spot-interruption` event MUST identify the instance, the worker hostname and the runner registration id when the worker knows it, and MUST carry the fixed `reason` value `spot_interruption` for a consumer to filter on. A value the worker cannot establish MUST be published as the shipped `unknown` fallback rather than inferred.

#### Scenario: A worker observes the interruption notice
- **WHEN** the bootstrap reads the two-minute interruption notice and attempts to end its one job
- **THEN** the event stream carries one `spot-interruption` event for that instance with its reason, action, hostname and registration id
- **AND** no free console text is published

#### Scenario: The registration id was not captured
- **WHEN** the worker cannot capture its registration id (for example a missing or malformed registration file)
- **THEN** the console marker carries `unknown` and the event carries `null` for the registration id
- **AND** the instance, hostname, action and reason are still published

#### Scenario: The notice cannot be read
- **WHEN** the token, the notice read or the marker fails
- **THEN** no `spot-interruption` event is written for that worker
- **AND** the instance's other markers and the worker's lifetime bounds are unchanged

### Requirement: Interruption evidence is not a job verdict
The `spot-interruption` event MUST NOT state or imply a Forgejo job result, a job verdict or a retry decision, and MUST NOT carry a Forgejo task or job identity, which a worker cannot know. Because every value in the event stream comes from a console that no party is trusted to write, a consumer MUST treat the event as one input among the job's own evidence.

#### Scenario: A consumer reads the marker
- **WHEN** a consumer evaluates a lost job
- **THEN** the marker is one input beside the job's own evidence, never a substitute for it
- **AND** no success, failure or retry field is added to the event

### Requirement: A claim timeout is a fixed step marker
The command MUST recognise `STEP claim-timeout` as one more name in the closed step vocabulary and MUST publish it as a `step` event naming that step, with no console text. It MUST NOT read the marker as a job result, a registration failure or the end of the instance, and a record MUST still finish only after observed termination. A step name outside the closed vocabulary MUST remain ignored.

#### Scenario: A worker's claim window ends
- **WHEN** a console contains the `STEP claim-timeout` marker
- **THEN** the instance records one `step` event naming `claim-timeout`
- **AND** no console text is emitted

#### Scenario: A registered worker times out
- **WHEN** a console contains both the registration step marker and the `STEP claim-timeout` marker
- **THEN** the worker is counted as registered once
- **AND** it is not counted as unregistered

#### Scenario: The marker is not termination
- **WHEN** a console contains the `STEP claim-timeout` marker while the provider still reports the instance live
- **THEN** that record is not finished
- **AND** the instance remains a candidate on the next run

#### Scenario: A lookalike step name
- **WHEN** a console line names a step that is not in the closed vocabulary, for example `claim-timeouts`
- **THEN** it is ignored and never reaches the event stream

### Requirement: Configuration history
`export` MUST append a record to `config-history.ndjson`, in the directory of its state file, only when the configuration that it loaded differs from the last record. It MUST do so while it holds its directory locks and before its first provider read. The file MUST be bounded and keep its newest whole records. The command MUST NOT read a file above that bound.

#### Scenario: Nothing changed
- **WHEN** the configuration equals the last record
- **THEN** the file is not written

#### Scenario: A setting changed
- **WHEN** a setting differs from the last record
- **THEN** one record is appended

#### Scenario: A line is incomplete
- **WHEN** the last line is half written or does not decode
- **THEN** the run appends a new record on its own line

### Requirement: Closed content of a history record
A record MUST hold only the time, `controller.max_instances`, `controller.min_queue_wait_seconds`, `budget.allowance`, `aws.max_spot_price`, `aws.launch_template_version`, `aws.instance_types`, `aws.prefer_cheaper_by_percent` when above `0`, `aws.watch_instance_types` and `aws.watch_saving_percent` when a watch list is set, and one digest of all other settings. A zone's own template version MUST be part of that digest.

#### Scenario: Another setting changed
- **WHEN** a setting that the record does not name changes
- **THEN** the appended record differs only in its time and digest
- **AND** it holds no address or repository name

#### Scenario: The top-level template version moves
- **WHEN** `aws.launch_template_version` changes and zone candidates follow it
- **THEN** the digest does not change

### Requirement: An unusable history does not stop a run
The command MUST read the history without blocking and without following a link, and MUST replace it atomically. A failure MUST NOT stop the run.

#### Scenario: The history cannot be used
- **WHEN** the path holds a link, a FIFO, a directory or a file above the bound, or the read or the write fails
- **THEN** the run continues and reports the note `config_history_failed`
- **AND** a link target is neither read nor written

### Requirement: A run outside the unit keeps its history apart
An operator who runs `export` outside the unit MUST pass a `--state-file` in a directory of its own. All state files of one directory share one configuration history.

#### Scenario: A manual run with another configuration
- **WHEN** an operator runs `export` outside the unit
- **THEN** the state file is in a directory of its own
- **AND** the unit's history gets no record of that run

### Requirement: Export refuses an unsafe output path
`export` MUST refuse with `OUTPUT_REFUSED` and exit code 2 when an output option names a directory, the configuration file, the ledger, or the `-wal`, `-shm`, `-journal` or `.lock` file of the ledger. It MUST name the option, and MUST refuse before it reads the ledger or the provider or writes a file. It MUST also refuse with the same code and timing when two output options name the same file. In that case it MUST name both options. A symbolic or hard link counts as the file it leads to.

#### Scenario: An option names the ledger
- **WHEN** `--metrics-file`, `--events-file` or `--state-file` names the ledger or a link to it
- **THEN** the command refuses and the ledger keeps its bytes

#### Scenario: An option names another file beside the ledger
- **WHEN** the output paths are distinct and an output option names a file in the directory of the ledger that is not one of its files or the configuration history
- **THEN** the command accepts it

#### Scenario: Metrics would replace the record
- **WHEN** `--metrics-file` and `--state-file` name the same file
- **THEN** the command names both options and leaves the record unchanged

#### Scenario: The operator corrects the paths
- **WHEN** the operator retries with three distinct safe output paths
- **THEN** the command accepts the paths

### Requirement: Export refuses an output that names the configuration history
`export` MUST refuse with `OUTPUT_REFUSED` and exit code 2 when an output option names the configuration history beside the state file, including by a symbolic or hard link. It MUST name the option and refuse before it writes a file. It MUST also refuse when that history is a hard link to the configuration, a file of the ledger or a file of a notification channel.

#### Scenario: An option names the configuration history
- **WHEN** `--metrics-file`, `--events-file` or `--state-file` names the configuration history beside the state file or a link to it
- **THEN** the command refuses before it writes a file and the history keeps its bytes

#### Scenario: The history is a hard link to an input
- **WHEN** the configuration history is a hard link to the configuration file or the ledger
- **THEN** the command refuses before it writes a file and the input keeps its bytes

### Requirement: Console grant covers owned instances only
The shipped example scaler policy MUST allow `ec2:GetConsoleOutput` only on an instance whose `ci-burst:managed` tag is `true` and whose `ci-burst:deployment` tag equals the deployment name.

#### Scenario: An instance without the deployment's tags
- **WHEN** the scaler identity asks for the console of an instance that lacks either tag value
- **THEN** the shipped policy does not allow the read

### Requirement: A marker starts its console line
The command MUST accept a marker only at the start of a console line or directly after the cloud-init prefix. Only a line feed MUST end a line. Other text MAY stand before the timestamp of that prefix, unless it contains `|`. The command MUST classify a failure anywhere in a line.

#### Scenario: A marker after the cloud-init prefix
- **WHEN** a line is `[   10.7] cloud-init[400]: STEP register`
- **THEN** the command records the registration step

#### Scenario: Marker text later in a line
- **WHEN** a line has marker text after other text or after the frame `  | `
- **THEN** the command records no marker from that line

#### Scenario: Marker text after another control character
- **WHEN** a framed line has marker text after a carriage return or a Unicode line separator
- **THEN** the command records no marker from that line

#### Scenario: A failure in a framed line
- **WHEN** a line has the frame `  | ` and then a known failure text
- **THEN** the command records the failure kind

### Requirement: The state of the configured router is published
When the configuration names a router instance, `export` MUST read its state once per run and publish 1 for `running` and 0 for every other state or an id that the provider does not know. When the read fails or its answer is not valid, the command MUST publish no value, report `router_state_omitted` and keep the run and all other series. Without the setting, it MUST NOT make this read. The instance id MUST NOT be in a series, an event, the result or the report.

#### Scenario: The router runs
- **WHEN** the provider reports the state `running`
- **THEN** the textfile gives 1

#### Scenario: The router is stopped or gone
- **WHEN** the provider reports another state or does not know the id
- **THEN** the textfile gives 0

#### Scenario: The read fails
- **WHEN** the provider refuses the read, does not answer or gives an answer that is not valid
- **THEN** the textfile has no router series and keeps the other series
- **AND** the result notes `router_state_omitted`

#### Scenario: No router is configured
- **WHEN** the setting is absent
- **THEN** the command makes no router read and publishes no router series
- **AND** the configuration history gets no new record because of the new setting

#### Scenario: The router read is slow
- **WHEN** the router read uses all the time of the first console reads
- **THEN** the run publishes its result and leaves those consoles for a later run

### Requirement: Watched types are optional and no launch candidates
`aws.watch_instance_types` MUST list at most eight unique type names, none of `aws.instance_types`, and MUST need a non-empty `aws.instance_types`. `aws.watch_saving_percent` MUST be `1..99`, default `5`, and MUST need a watch list. A watched type MUST NOT be a candidate of a new launch.

#### Scenario: A listed type is watched
- **WHEN** a name is in both lists
- **THEN** the configuration is refused with `CONFIG_INVALID`

### Requirement: The price of a watched type is published
With a watch list, each `export` run MUST read the prices once and publish each listed and watched price per zone. It MUST publish `1` for a watched type whose lowest price is at most `100` minus the percentage of the lowest listed price, else `0`, and nothing unless every listed type has a price. A missing or stale price MUST give no sample. Without a watch list it MUST make no price request.

#### Scenario: Exactly the percentage cheaper
- **WHEN** the value is `5` and a watched type is exactly 5% cheaper
- **THEN** its series is `1`

#### Scenario: Less than the percentage cheaper
- **WHEN** the value is `5` and a watched type is 4% cheaper
- **THEN** its series is `0`

#### Scenario: The price read fails
- **WHEN** the provider refuses the price read
- **THEN** the run notes `spot_prices_omitted` and keeps every other series
