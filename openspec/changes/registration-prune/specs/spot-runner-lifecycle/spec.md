# Spec Delta

## ADDED Requirements

### Requirement: Offline registrations of ended workers are pruned by identity and age
The registration prune MUST identify a registration by its id and uuid, not by its name, and MUST age it from the first time it saw that id with that uuid. It MUST delete only a registration that is ephemeral, offline, named `burst-...` and aged at least the worker lifetime plus the configured margin, and only when a second read by id shows the same uuid and still meets those conditions. It MUST delete at most the configured cap per run and MUST NOT send a delete request without `--apply`.

#### Scenario: A reused name does not inherit an age
- **WHEN** a registration with a new id appears under the name that an older registration held
- **THEN** its age starts at its own first sight, not at the older registration's
- **AND** the prune does not delete it until that age reaches the lifetime plus the margin

#### Scenario: An old offline registration is deleted after the second read
- **WHEN** `--apply` runs and an ephemeral, offline `burst-...` registration is aged at least the lifetime plus the margin
- **THEN** the prune reads it again by id
- **AND** it deletes the registration when the uuid is unchanged and skips it when the uuid differs

#### Scenario: A dry run deletes nothing
- **WHEN** the prune runs without `--apply`
- **THEN** it reports the registrations it would delete
- **AND** it sends no delete request

### Requirement: A failure about one registration does not stop the prune
A refused second read or delete of one registration MUST NOT stop the deletion of the other chosen registrations. The prune MUST stop early only for a refusal that every request would meet: a missing or invalid token, HTTP 401 or 403, or an unreachable server. A run with a refused read or delete MUST report it and exit non-zero.

#### Scenario: One registration always refuses its deletion
- **WHEN** `--apply` runs and the server answers the delete of the oldest candidate with HTTP 500
- **THEN** the prune deletes the other chosen candidates
- **AND** it reports the refused registration and exits non-zero
