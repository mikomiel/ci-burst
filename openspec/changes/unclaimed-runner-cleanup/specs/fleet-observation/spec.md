# Spec Delta

## ADDED Requirements

### Requirement: Registration reads keep identity
The registration read MUST keep each registration's identifier and name beside its status and ephemeral flag. The identifier MUST be a positive integer and the name a non-empty string. A registration whose identifier is missing or invalid MUST NOT be a cleanup candidate. The counts MUST stay as before.

#### Scenario: Identity is kept
- **WHEN** the registration list holds an ephemeral offline registration with an identifier and a name
- **THEN** the read returns its identifier and name
- **AND** the offline count is unchanged

#### Scenario: Identifier is invalid
- **WHEN** a registration has a missing, zero, negative, fractional or non-integer identifier
- **THEN** the counts still include it
- **AND** it is never a cleanup candidate

#### Scenario: Re-reads are not snapshot reads
- **WHEN** registration cleanup re-reads one registration before a delete
- **THEN** that read does not count against the one snapshot read per pass
- **AND** the cap bounds the re-reads

#### Scenario: Refusals are unchanged
- **WHEN** the list holds an unknown status or a malformed row
- **THEN** the read is refused with the same stable reasons as before
- **AND** no cleanup candidate is taken from that read

### Requirement: Cleanup does not create an association
Registration cleanup MUST NOT state or imply that a registration belongs to a job attempt. It MUST tie a registration only to an ended worker through a name that the controller recorded, and the snapshot counts MUST NOT use that tie.

#### Scenario: Cleanup runs beside the snapshot
- **WHEN** a pass reports both the snapshot and the cleanup
- **THEN** the snapshot counts are those of the read and do not subtract deleted registrations
- **AND** the idle estimate is not described as proof that a worker was idle
