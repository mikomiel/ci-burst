## ADDED Requirements

### Requirement: A timed pass does not read settled history
`apply` MUST read only the ledger operations that are not settled, that the instance inventory names, that the budget window holds, or that the launch evidence counts. `export` MUST count the settled operations without reading their rows. Neither MUST delete a row.

#### Scenario: Many settled operations
- **WHEN** the ledger holds settled operations outside the budget window that no instance names
- **THEN** `apply` and `export` read none of their rows

#### Scenario: The instance of a settled operation still lives
- **WHEN** the inventory names a settled operation
- **THEN** `apply` reads that operation, reports the discrepancy and launches nothing

#### Scenario: An unknown state
- **WHEN** a row holds a state that the controller does not know
- **THEN** it occupies the slot

## MODIFIED Requirements

### Requirement: The evidence is read from one file without side effects
The controller MUST read the evidence only from `observed.json` in the `export` directory beside the ledger. It MUST NOT write, repair or delete that file. It MUST NOT make a provider or queue call to read it or to count its workers. A failed ledger read MUST stop the pass. It MUST NOT block on the path and MUST read only a regular file that is not a link. The evidence state MUST be exactly one of `missing`, `unreadable`, `stale`, `malformed` or `fresh`, tested in that order.

#### Scenario: The record cannot be read
- **WHEN** the file exists and cannot be opened or read
- **THEN** the evidence state is `unreadable`
- **AND** the gate is open

#### Scenario: The path is not a regular file
- **WHEN** the path names a FIFO, a directory or another file that is not a regular file
- **THEN** the evidence state is `unreadable` and the read does not block, even for a FIFO that has no writer
- **AND** the gate is open, whatever the modification time of the path

#### Scenario: The path is a link
- **WHEN** the path is a link, whatever it points to
- **THEN** the evidence state is `unreadable`
- **AND** the gate is open

#### Scenario: The record is stale
- **WHEN** the file's modification time is more than 600 seconds before the controller clock
- **THEN** the evidence state is `stale`
- **AND** the gate is open, whatever the records say

#### Scenario: The record is exactly at the staleness bound
- **WHEN** the file's modification time is exactly 600 seconds before the controller clock
- **THEN** the evidence state is `fresh`

#### Scenario: The record is dated in the future
- **WHEN** the file's modification time is after the controller clock
- **THEN** the evidence state is `stale`
- **AND** the gate is open

#### Scenario: The heartbeat advances while the pass reads the record
- **WHEN** `export` advances the record's modification time after the pass starts the evidence read and before the reader takes the file's status
- **THEN** the reader reads the controller clock after it takes that status, so the modification time is not after the clock and a fresh record of three futile workers still holds
- **AND** the age, the date of each record and the window are judged against that one reading

#### Scenario: The file is malformed
- **WHEN** the file's modification time is fresh and the file is not UTF-8 JSON, is not an object, carries a `version` other than the one `export` writes, or has an `instances` value that is not an object
- **THEN** the evidence state is `malformed`
- **AND** the gate is open

#### Scenario: One record is invalid
- **WHEN** the file's modification time is fresh and one record has a field that the gate reads with the wrong type, a `seen` that is not a finite number or is after the controller clock, or an `ended` that is not null, not a finite number or is after the controller clock
- **THEN** the evidence state is `malformed` for the whole file
- **AND** no record from that file is used

#### Scenario: An instance key that `export` rejects
- **WHEN** the file's modification time is fresh and one key of `instances` is not an instance identifier of the shape that `export` accepts
- **THEN** the evidence state is `malformed` for the whole file
- **AND** three futile records filed under such keys do not hold admission

#### Scenario: A marker value that `export` cannot write
- **WHEN** the file's modification time is fresh and a record's `job_process` or `spot_interruption` is neither null nor the value that `export` stores, such as an empty list or a pair whose outcome and status disagree
- **THEN** the evidence state is `malformed` for the whole file
- **AND** the marker is not read as registration evidence

#### Scenario: The export unit writes to another path
- **WHEN** `export` runs with a state file other than the default path
- **THEN** the controller reports `missing` or `stale` for the default path
- **AND** it does not look for a record anywhere else

#### Scenario: The controller leaves the record alone
- **WHEN** `plan` or `apply` runs
- **THEN** the bytes and the modification time of the record are unchanged

#### Scenario: The gate counts against the ledger operations of this deployment
- **WHEN** `plan` or `apply` decides on a record that holds futile workers
- **THEN** the workers are counted against the operations of this deployment that the same pass looks up in its open ledger
- **AND** the gate makes no provider call and no queue call

#### Scenario: The ledger lookup fails
- **WHEN** the ledger cannot be read while the gate counts its workers
- **THEN** the pass fails and no launch request is sent
