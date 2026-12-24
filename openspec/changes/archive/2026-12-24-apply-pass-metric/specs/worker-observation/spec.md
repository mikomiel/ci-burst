## ADDED Requirements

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
