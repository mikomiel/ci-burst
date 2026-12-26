# operator-pause Specification

## Purpose

Let an operator stop the start of new workers for a stated time and reason. Running workers
and cleanup continue, and a forgotten pause ends by itself.

## Requirements

### Requirement: The operator can pause and resume with a command
ci-burst MUST ship a host program with `pause --reason TEXT --until TIME` and `resume`. Both `pause` options MUST be required. `pause` MUST replace a pause that exists, and `resume` MUST succeed when there is none.

#### Scenario: Pause twice
- **WHEN** `pause` runs during a pause
- **THEN** the new reason and end replace the old ones, and the output names the old ones

#### Scenario: Resume without a pause
- **WHEN** `resume` runs and there is no pause file
- **THEN** it says that nothing is paused and exits 0

### Requirement: Pause input is checked and written whole
The reason MUST be 1 to 200 printable characters on one line. The time MUST carry `Z` or a numeric offset, MUST be in the future and MUST be at most 7 days ahead. A write MUST replace the whole file by a rename, with owner root and a mode that the controller can read. A refusal MUST change nothing.

#### Scenario: A time without a zone
- **WHEN** `--until` has no `Z` and no offset
- **THEN** the program refuses and writes nothing

#### Scenario: An end that is too far or past
- **WHEN** `--until` is more than 7 days ahead or not after now
- **THEN** the program refuses and writes nothing

### Requirement: A pause that would have no effect is refused
`pause` MUST refuse when the effective `ci-burst-apply` unit does not mount the pause directory read-only, or when the image that the unit runs does not declare support for the pause file.

#### Scenario: The unit is old
- **WHEN** the installed `apply` unit has no mount of the pause directory
- **THEN** `pause` refuses, names the unit and writes nothing

#### Scenario: The image is old
- **WHEN** the serving image does not declare support
- **THEN** `pause` refuses and writes nothing

### Requirement: Pause reports a pass in progress
After it wrote the state, `pause` MUST say whether an `apply` container is running, or that it cannot tell. It MUST NOT state that no worker runs, and MUST NOT stop a pass or a worker.

#### Scenario: A pass is in progress
- **WHEN** an `apply` container runs while the operator pauses
- **THEN** the output says that a request already sent can still start a worker

### Requirement: A pause stops every launch request
While a pause is in force, the controller MUST send no launch request: not for a new worker, not for an unresolved intent, not for a later worker of a batch and not for a capacity fallback. It MUST read the pause directly before each request. This takes precedence over the recovery of an unresolved intent.

#### Scenario: Jobs wait during a pause
- **WHEN** eligible jobs wait and a pause is in force
- **THEN** `apply` reports `wait` with `paused`, and writes no launch intent

#### Scenario: A pause starts during a batch
- **WHEN** a pause is written after the first worker of a batch was launched
- **THEN** no further request is sent, the first worker stays and the unsent operation holds no cost

#### Scenario: A pause starts before a capacity fallback
- **WHEN** a pause is written after a definite capacity rejection
- **THEN** no request goes to the next pool and the operation is released

#### Scenario: An unresolved intent
- **WHEN** an intent without an instance exists during a pause
- **THEN** `apply` does not send it, does not change its ledger row, and still expires workers

### Requirement: Other work continues during a pause
A pause MUST NOT stop reconciliation, expiry, `reap`, `prune-registrations` or `export`, and MUST NOT change the existing limits of an unresolved intent. An `apply` pass during a pause MUST record its outcome as a finished pass.

#### Scenario: A worker expires during a pause
- **WHEN** an owned worker passes its expiry during a pause
- **THEN** `apply` and `reap` can terminate it as without a pause

### Requirement: A pause ends by itself
The controller MUST treat a valid pause whose end is now or past as no pause, and MUST need no write for that. A pause file or directory that does not exist MUST count as not paused.

#### Scenario: The end time passes
- **WHEN** the end of the pause has passed
- **THEN** the next `apply` pass decides as without a pause

#### Scenario: An installation without the mount
- **WHEN** the pause directory does not exist
- **THEN** the controller behaves as without a pause

### Requirement: An unreadable pause state counts as paused
A pause state that exists and cannot be read or is not valid MUST count as a pause without an end, with the reason code `pause_unreadable`. The controller MUST NOT follow a link and MUST bound the read.

#### Scenario: A damaged file
- **WHEN** the file is not valid JSON, or its end is more than 7 days after its start
- **THEN** no launch request is sent and the result warns with `pause_unreadable`

#### Scenario: The operator repairs it
- **WHEN** `resume` or `pause` runs on a damaged file
- **THEN** the file is removed or replaced

### Requirement: The pause is outside the reach of the controller
The pause state MUST be a root-owned file outside the ledger directory. The shipped units MUST mount its directory read-only, and MUST NOT mount the file alone.

#### Scenario: A change is visible to the next run
- **WHEN** the program replaces the file by a rename
- **THEN** a container that mounts the directory reads the new file

### Requirement: The pause is visible
`plan`, `apply` and `explain` MUST show a pause in force with its reason and end, or that the state is unreadable. `explain` MUST NOT say that `apply` sends an unresolved launch again during a pause. The metrics MUST always say whether a pause is in force, and MUST publish the end and the reason of a readable one. The sample alert for waiting jobs MUST exclude a readable pause and MUST NOT exclude an unreadable one.

#### Scenario: Explain during a pause
- **WHEN** `explain` runs during a pause
- **THEN** it says that no launch happens, why and until when

#### Scenario: Metrics during an unreadable state
- **WHEN** the state is unreadable
- **THEN** the pause is published as in force without an end series
