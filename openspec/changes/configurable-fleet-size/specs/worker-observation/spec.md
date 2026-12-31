## RENAMED Requirements

- FROM: `### Requirement: Observation refuses only when owned instances exceed the limit`
- TO: `### Requirement: A fleet above the configured limit is reported`

## MODIFIED Requirements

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

### Requirement: Export refuses an output that names the configuration history
`export` MUST refuse with `OUTPUT_REFUSED` and exit code 2 when an output option names the configuration history beside the state file, including by a symbolic or hard link. It MUST name the option and refuse before it writes a file. It MUST also refuse when that history is a hard link to the configuration, a file of the ledger or a file of a notification channel.

#### Scenario: An option names the configuration history
- **WHEN** `--metrics-file`, `--events-file` or `--state-file` names the configuration history beside the state file or a link to it
- **THEN** the command refuses before it writes a file and the history keeps its bytes

#### Scenario: The history is a hard link to an input
- **WHEN** the configuration history is a hard link to the configuration file or the ledger
- **THEN** the command refuses before it writes a file and the input keeps its bytes
