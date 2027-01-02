## MODIFIED Requirements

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
