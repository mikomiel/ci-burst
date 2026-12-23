## ADDED Requirements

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
A record MUST hold only the time, `controller.max_instances`, `controller.min_queue_wait_seconds`, `budget.allowance`, `aws.max_spot_price`, `aws.launch_template_version`, `aws.instance_types` and one digest of all other settings. A zone candidate's own template version MUST be part of that digest.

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

## MODIFIED Requirements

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
