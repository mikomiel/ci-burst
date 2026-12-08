# Spec Delta

## MODIFIED Requirements

### Requirement: Observation is the default
Execution without an explicit apply operation MUST remain read-only toward Forgejo, AWS and the controller's durable launch/reservation state. An explicit `apply` MAY make one bounded Forgejo mutation: deleting the registration of an ended worker under "Registration cleanup is opt-in and bounded". AWS mutation APIs with a provider dry-run flag MUST NOT substitute for this isolation.

#### Scenario: Default or explicit planning mode
- **WHEN** the operator requests a plan without applying it
- **THEN** no instance is created, tagged or terminated
- **AND** no Forgejo job or registration is changed
- **AND** no launch intent or budget reservation is committed
- **AND** the plan may report the registrations that an apply would delete

#### Scenario: Provider dry-run would need mutation permission
- **WHEN** the program is in observation mode
- **THEN** it does not call RunInstances or TerminateInstances even with an AWS dry-run parameter

#### Scenario: Apply makes no other Forgejo mutation
- **WHEN** an apply pass runs with the cleanup enabled
- **THEN** the only Forgejo write is the delete of one registration by identifier
- **AND** no job, queue entry, label or repository setting is changed

## ADDED Requirements

### Requirement: Registration cleanup is opt-in and bounded
Registration cleanup MUST run only when a second Forgejo credential is configured. Each pass MUST delete at most the configured cap of registrations. The cap defaults to 20, and configuration MUST refuse a value above 100. The apply result MUST report the deleted, skipped and failed counts. A skipped or failed delete MUST NOT refuse the pass, change its decision or exit code, or block admission.

#### Scenario: No cleanup credential is configured
- **WHEN** the cleanup token variable is not configured
- **THEN** the cleanup step does not run and makes no request
- **AND** the pass behaves as it did before this requirement

#### Scenario: Cap above the bound
- **WHEN** the configured cap is above 100
- **THEN** configuration is refused at load

#### Scenario: More candidates than the cap
- **WHEN** more registrations match than the cap allows
- **THEN** the pass attempts at most the cap, in ascending identifier order
- **AND** the rest wait for a later pass
- **AND** the result reports the skipped count with the reason `cap_reached`

#### Scenario: A delete fails
- **WHEN** a delete returns an error status or a transport error
- **THEN** the pass counts it as failed and does not retry it in the same pass
- **AND** the decision, the launch and the exit code are unchanged

#### Scenario: The pass budget is short
- **WHEN** the remaining pass budget is below the configured Forgejo timeout
- **THEN** the step is skipped without a request
- **AND** the result reports it as deferred

#### Scenario: The pass launched
- **WHEN** `apply` sent a launch request in the pass, whether or not it succeeded
- **THEN** the step sends no request
- **AND** the result reports that it was skipped after the launch

#### Scenario: Counts are visible
- **WHEN** a pass runs the cleanup
- **THEN** the result carries `deleted`, `skipped` and `failed` and a count per reason for the skips and failures
- **AND** neither carries a token or a response body

### Requirement: The cleanup credential is separate
The cleanup token MUST come from its own environment variable. Configuration MUST refuse a cleanup variable that equals `forgejo.token_env` or the image `token_env`. The delete request MUST use that token alone. It MUST NOT be used for a queue read or the snapshot list read; only the re-read of one registration before its delete MAY use it. No delete request MUST use another token.

#### Scenario: Equal variable names
- **WHEN** the cleanup token variable equals `forgejo.token_env`
- **THEN** configuration is refused at load
- **AND** the detail names the key and says that the cleanup never uses the token of the queue read

#### Scenario: Token value never recorded
- **WHEN** a pass, a plan or an error reports on the cleanup
- **THEN** the token value appears in no result, log, ledger row, argument list or fixture
