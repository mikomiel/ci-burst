## MODIFIED Requirements

### Requirement: Bounded fleet admission
The controller MUST admit at most the configured `controller.max_instances`
(a whole number of at least 1, default 1) concurrent owned workers. Each worker MUST have its own launch
intent, reservation, ledger operation and idempotency token, and one request MUST
create exactly one instance. A batch MUST NOT exceed the configured limit, the
remaining allowance or the waiting demand that no recent launch already covers.

#### Scenario: Demand exceeds the free slots
- **WHEN** eligible demand that no recent launch covers is larger than the
  configured limit minus the non-terminal owned operations
- **THEN** the controller launches only the free slots in one batch
- **AND** each launch commits its own operation and reservation
- **AND** the next tick can fill slots that have since become free

#### Scenario: Budget permits fewer launches than free slots
- **WHEN** the remaining allowance affords fewer per-launch reservations than the
  batch would otherwise contain
- **THEN** the batch is capped at the affordable count
- **AND** the decision reports the cap and the remaining launches are not
  committed

#### Scenario: Configured limit is lowered below the live count
- **WHEN** the configured limit is lower than the number of live owned workers
- **THEN** new admission waits and reports the over-limit condition
- **AND** no running worker is terminated to satisfy the limit
- **AND** workers terminate on their own configured lifetime

#### Scenario: A large fleet is configured
- **WHEN** `controller.max_instances` is above 16
- **THEN** the configuration is accepted and admission uses it
- **AND** the allowance, the demand and the pass deadline still bound each batch
