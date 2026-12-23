## ADDED Requirements

### Requirement: Explanation of the plan decision
`explain` MUST evaluate what `plan` evaluates, MUST NOT mutate anything that `plan` does not, and MUST state the decision, and for each reason code in the result its meaning and next step. A code with no recorded meaning MUST still be printed.

#### Scenario: A refused evaluation
- **WHEN** the evaluation refuses, also before it returns a plan result
- **THEN** the output names the reason code with a next step
- **AND** the command exits `2`

#### Scenario: A code with no recorded meaning
- **WHEN** the result carries a code that the table does not hold
- **THEN** the output still names that code

## MODIFIED Requirements

### Requirement: Cleanup outcome and evidence

An applied cleanup pass that refused any owned resource MUST report
`cleanup_degraded` and exit nonzero. Otherwise it MUST report
`termination_requested` when it sent a request and `nothing_to_terminate` when it
had none to send. `cleanup_failed` stays the provider refusal. Malformed
ownership MUST NEVER authorize termination. A request MUST NOT count as a
confirmed removal. The result MUST carry one `cleanup` object from the same read.

#### Scenario: Every candidate is refused

- **WHEN** an applied cleanup pass refuses every owned candidate and sends no
  termination request
- **THEN** the decision is `cleanup_degraded`
- **AND** the command exits nonzero
- **AND** `termination_requested` is empty and no confirmation is emitted
- **AND** the provider receives no terminate call

#### Scenario: Proven and refused resources share one inventory

- **WHEN** one owned instance has a valid expired expiry tag and another has a
  malformed tag
- **THEN** only the proven instance is terminated
- **AND** the result reports `cleanup_degraded`
- **AND** both the expired and the refused outcome are retained

#### Scenario: Inventory is verified empty

- **WHEN** the complete owned-instance read returns no records
- **THEN** the decision is `nothing_to_terminate` with an empty request list
- **AND** the cleanup block reports `inventory_verified: true` and zero counts
- **AND** the run does not claim a confirmed removal

#### Scenario: Cleanup evidence is complete

- **WHEN** an applied pass reports its `cleanup` object
- **THEN** it holds verification, clocks and the observed, skipped, terminated,
  terminating, expired, requested, refused, denied and unresolved counts

#### Scenario: Malformed ownership or expiry

- **WHEN** an owned instance has a missing, empty, `pending` or malformed
  ownership or expiry tag
- **THEN** it is reported as refused
- **AND** no termination is requested for it

#### Scenario: Heartbeat is absent or stale

- **WHEN** no cleanup document exists for the interval, or the newest one is old
- **THEN** the cleanup path is unobserved
- **AND** that absence is not evidence of an empty inventory, a zero bill or a
  completed cleanup

#### Scenario: Delayed terminal readback

- **WHEN** a run requests termination and later inventory reads report
  `shutting-down` and then `terminated`
- **THEN** the requesting run reports a request, not a confirmed removal
- **AND** only the read that observes `terminated` reports a terminal count

#### Scenario: No confirmed removal without a provider terminal state

- **WHEN** the provider has not reported a terminal state for a requested or
  refused instance
- **THEN** the cleanup evidence keeps it unresolved
- **AND** a requested or denied termination is not counted as removed
