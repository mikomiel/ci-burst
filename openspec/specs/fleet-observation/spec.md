# fleet-observation Specification

## Purpose
Record a bounded, honest snapshot of ephemeral worker registrations against
running attempts without claiming a worker-to-job association.

## Requirements

### Requirement: Bounded registration snapshot
The controller MUST read the repository registration list at most once per apply pass that reaches a decision, with the queue's owner-scoped credential, and MUST validate its qualified contract before publishing a count. It MUST collect the snapshot only after the decision is fixed — after the launch when the pass launches — and MUST skip it when the remaining pass budget is below the Forgejo timeout. A refused or skipped read MUST be reported as unavailable and MUST NOT change the decision.

#### Scenario: Snapshot read succeeds
- **WHEN** the registration list matches the qualified contract
- **THEN** the result reports the ephemeral registration counts, the running attempt count and the idle estimate
- **AND** the result identifies the registration contract used

#### Scenario: Snapshot read fails
- **WHEN** authentication, transport, parsing or the response shape fails
- **THEN** the result reports an unavailable snapshot with the refusal
- **AND** the launch decision is unchanged

#### Scenario: The pass budget cannot cover the read
- **WHEN** the remaining pass budget is below the configured Forgejo timeout
- **THEN** the snapshot is reported as unavailable without an HTTP request
- **AND** a launch already decided by the pass still proceeds

### Requirement: Registration statuses
The controller MUST accept the registration statuses `active`, `idle` and `offline` and no other value. A registration whose status is `active` or `idle` is connected and MUST be counted once, as an active registration. A registration whose status is `offline` MUST be counted once, as an offline registration.

#### Scenario: Idle registration is connected
- **WHEN** the registration list holds an ephemeral registration with the status `idle`
- **THEN** the read is not refused
- **AND** the registration is counted as an active registration and not as an offline registration

### Requirement: Registration without labels
The controller MUST accept a registration whose `labels` value is `null` and MUST count it by its status, as any other registration. Forgejo reports `null` for a runner that registered and did not send its labels yet. The controller MUST refuse the whole read with `FORGEJO_RUNNERS_UNEXPECTED_SHAPE` when `labels` is absent or is any other value that is not an array of non-empty strings.

#### Scenario: Runner ended before it sent its labels
- **WHEN** the registration list holds an `offline` ephemeral registration whose `labels` value is `null`
- **THEN** the read is not refused
- **AND** the registration is counted as an offline registration

#### Scenario: Labels are absent
- **WHEN** a registration has no `labels` key
- **THEN** the read is refused with `FORGEJO_RUNNERS_UNEXPECTED_SHAPE` and the snapshot is reported as unavailable

### Requirement: Registration list that cannot be decoded
The controller MUST refuse a registration list that it cannot decode as JSON with `FORGEJO_RUNNERS_INVALID_JSON`.

#### Scenario: Response that cannot be decoded
- **WHEN** the registration list holds an integer that is too long for the JSON decoder, or nests deeper than the decoder follows
- **THEN** the read is refused with `FORGEJO_RUNNERS_INVALID_JSON` and the snapshot is reported as unavailable
- **AND** the pass keeps its result

### Requirement: Unknown registration status is refused
In a decoded registration list, the controller MUST refuse the whole read with `FORGEJO_RUNNERS_UNKNOWN_STATUS` when a registration status is any other value, is not a string, or is absent. The refusal detail MUST name the position of the registration and MUST NOT carry any part of the value.

#### Scenario: Unknown status
- **WHEN** a registration has the status `busy`
- **THEN** the read is refused with `FORGEJO_RUNNERS_UNKNOWN_STATUS` and the snapshot is reported as unavailable
- **AND** the refusal detail names the position of the registration and carries no part of the value

### Requirement: Counts are not an association
The snapshot MUST NOT state or imply that a registration belongs to a job attempt, and MUST NOT present the idle estimate as proof that a worker is idle. Running attempts MUST be counted from the queue response only, and only when their complete label set is supported by the configured worker.

#### Scenario: More attempts than registrations
- **WHEN** the queue reports more running attempts than the registration list reports active ephemeral registrations
- **THEN** the result records the non-atomic difference as a note
- **AND** the idle estimate is not reported as negative

#### Scenario: Persistent runner shares the labels
- **WHEN** a non-ephemeral runner is registered with labels the queue also uses
- **THEN** it is excluded from the ephemeral registration counts
- **AND** the result does not attribute its jobs to this deployment

### Requirement: Latest snapshot is durable
The controller MUST persist one snapshot per successful pass in the ledger, keyed by observation time, and MUST prune rows older than seven days. Reading a ledger schema that predates the fleet table MUST report no snapshot rather than fail.

#### Scenario: Status reads the newest snapshot
- **WHEN** the ledger holds one or more snapshots
- **THEN** the status output reports the newest one
- **AND** the persisted counts are the ones that pass reported

#### Scenario: Older schema is read-only
- **WHEN** a version-3 ledger is opened read-only
- **THEN** the newest snapshot is absent
- **AND** the status output still reports the rest of the evidence

### Requirement: Metrics publish freshness
The exporter MUST publish the snapshot timestamp and the count gauges from the ledger without a Forgejo credential. It MUST NOT publish the count gauges for a snapshot older than fifteen minutes, and MUST report that staleness in its result.

#### Scenario: Fresh snapshot
- **WHEN** the newest snapshot is within fifteen minutes
- **THEN** the exporter publishes the active, running and idle gauges and the observation timestamp
- **AND** the result does not report the snapshot as omitted or stale

#### Scenario: Stale or absent snapshot
- **WHEN** the newest snapshot is older than fifteen minutes, absent, or the ledger cannot be read
- **THEN** only the timestamp is published when a row exists
- **AND** the result reports the snapshot as stale or omitted

### Requirement: Upgrade preserves operations
A writable run MUST upgrade a version-1, version-2 or version-3 ledger to the current schema in one transaction after one size-checked copy, MUST create the fleet table without changing existing operations, and MUST refuse before the first schema write when the copy cannot be verified.

#### Scenario: Upgrade from an earlier schema
- **WHEN** a writable run opens a version-1, -2 or -3 ledger
- **THEN** it copies the file, creates the fleet table and reaches the current schema, which includes it
- **AND** every existing operation keeps its state and stored cost

#### Scenario: Copy fails
- **WHEN** the backup copy cannot be written or its size differs
- **THEN** the run refuses before any schema write
- **AND** the file remains readable by the release that wrote it

### Requirement: Complete registration list
A read of the registration list MUST follow the pages of the server to the end and MUST count each registration id once. It MUST refuse the whole read when a page is refused, or when the list is not complete within the configured Forgejo timeout. `prune-registrations` MUST use the same read.

#### Scenario: The list has several pages
- **WHEN** 65 registrations are listed in pages of 30
- **THEN** the read returns 65 registrations

#### Scenario: A runner moves to the next page during the read
- **WHEN** two pages hold the same registration id
- **THEN** it counts once

#### Scenario: A page holds only known registrations
- **WHEN** every id on a page was on an earlier page and the list is shorter than the server's total
- **THEN** the read continues

#### Scenario: A later page is refused
- **WHEN** the server refuses the second page
- **THEN** the read is refused and no count is published
