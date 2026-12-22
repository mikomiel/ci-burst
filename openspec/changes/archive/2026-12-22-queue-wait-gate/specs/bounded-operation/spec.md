# Spec Delta

## MODIFIED Requirements

### Requirement: A decision reports the launch evidence it read
Every decision that reaches the gate MUST report `launch_evidence` with the evidence `state`, the `considered` count and the `futile` count, and the counts MUST be 0 unless the state is `fresh`. A decision that ends before the gate MUST NOT carry it. A result that ends before admission computes a decision, such as a deadline deferral, is not required to carry it. `status` builds no admission decision and is not required to report the gate.

#### Scenario: A launch decision reports its evidence
- **WHEN** no record exists and a launch is ready
- **THEN** `launch_evidence` is `{"state": "missing", "considered": 0, "futile": 0}`
- **AND** the launch proceeds as it would without the gate

#### Scenario: A hold reports the counts
- **WHEN** three futile workers hold admission
- **THEN** `launch_evidence` is `{"state": "fresh", "considered": 3, "futile": 3}`

#### Scenario: A decision that ends before the gate carries none
- **WHEN** the decision is `slot_busy`, `no_runnable_demand`, `queue_wait_not_reached`, `awaiting_claim` or `owned_state_discrepancy`
- **THEN** it carries no `launch_evidence`

#### Scenario: Planning reports the same hold as apply
- **WHEN** `plan` reads the same unchanged record as an `apply`, the ledger matches the provider inventory, every row of the ledger holds the account that the `apply` resolves, and the `apply` has no unresolved intent to retry
- **THEN** the plan reports the same `launch_evidence`, reason and `launch_count` that the `apply` would use
- **AND** no launch intent, reservation or instance is created

#### Scenario: Planning cannot read the record
- **WHEN** `plan` runs where the record is missing or unreadable although an `apply` can read it
- **THEN** the plan reports the state it found in `launch_evidence`
- **AND** the plan plans as if the gate were open

## ADDED Requirements

### Requirement: A waiting job counts as demand only after the configured queue wait
`controller.min_queue_wait_seconds` MUST be an integer 0..3600, default 0 (off). Above 0, `apply` MUST record the first sight of each `<job_id>:<attempt>` in `queue-seen.json` beside the ledger, `plan` MUST NOT write it, and demand MUST count only jobs seen at least that long ago; `queue_wait_held` MUST count the rest. With a free slot and only held jobs, the decision MUST be `wait` with `queue_wait_not_reached`. A failed write MUST refuse the pass with `QUEUE_SEEN_UNWRITABLE`.

#### Scenario: The wait is off
- **WHEN** `controller.min_queue_wait_seconds` is 0 or absent and jobs are waiting
- **THEN** the decision, its `demand` and its `launch_count` are those of a controller without the setting
- **AND** `queue-seen.json` is neither read nor written and no `queue_wait_seconds`, `queue_wait_held` or `queue_seen_reset` field is reported

#### Scenario: A job younger than the wait is held
- **WHEN** the setting is 300, a slot is free and every waiting job was first seen less than 300 seconds ago
- **THEN** the decision is `wait` with the reason `queue_wait_not_reached`, a `demand` of 0, a `queue_wait_seconds` of 300 and a `queue_wait_held` equal to the number of waiting jobs
- **AND** no launch intent, reservation or instance is created

#### Scenario: A job seen for the whole wait launches
- **WHEN** the setting is 300, the recorded first sight of a waiting job is at least 300 seconds old, and the slots and the allowance permit a worker
- **THEN** `demand` counts that job, `queue_wait_held` does not, and the controller launches as it would without the setting
