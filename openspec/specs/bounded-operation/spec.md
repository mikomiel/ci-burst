# bounded-operation Specification

## Purpose
Make capacity changes explicit, bounded and observable, with conservative
admission, independent expiry cleanup and no implicit permission to spend.

## Requirements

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

### Requirement: Observation is the default
Execution without an explicit apply operation MUST remain read-only toward Forgejo, AWS and the controller's durable launch/reservation state. AWS mutation APIs with a provider dry-run flag MUST NOT substitute for this isolation.

#### Scenario: Default or explicit planning mode
- **WHEN** the operator requests a plan without applying it
- **THEN** no instance is created, tagged or terminated
- **AND** no Forgejo job or registration is changed
- **AND** no launch intent or budget reservation is committed

#### Scenario: Provider dry-run would need mutation permission
- **WHEN** the program is in observation mode
- **THEN** it does not call RunInstances or TerminateInstances even with an AWS dry-run parameter

### Requirement: Positive live admission
A live launch MUST require explicit apply, fresh qualified demand, reconciled ownership, writable durable state, a free supported slot, valid lifetime settings, at least one eligible configured placement candidate with a fresh usable price, and a sufficient configured reservation allowance. Missing or contradictory inputs MUST deny the launch.

#### Scenario: Complete live prerequisites
- **WHEN** every live-admission condition holds for the same decision snapshot
- **THEN** the controller can commit one bounded launch intent before requesting the instance

#### Scenario: Unknown or over-limit price
- **WHEN** a candidate's price is missing, stale, in the wrong scope or above its configured cap
- **THEN** that candidate is not eligible
- **AND** zero or an unrelated historical price is not substituted
- **AND** the launch is refused only when no configured candidate is eligible

### Requirement: Plan reports ordered placement candidates
A plan whose placement evaluation completes MUST report every configured placement pool in order — its instance type, availability-zone candidate, subnet and launch-template version — with the Spot price used for it, or an explicit null when no price was read, and MUST identify the selected pool when one is selected. A pool above the configured price ceiling MUST be skipped rather than treated as a fatal error while another pool remains eligible.

#### Scenario: The provider refuses a quote read
- **WHEN** the provider definitely refuses a Spot price request during placement
- **THEN** that pool is skipped with the reason `spot_price_unavailable` and the provider's refusal, and the other pools are evaluated
- **AND** the plan is refused with that refusal only when no pool is eligible

#### Scenario: A quote read has an uncertain outcome
- **WHEN** a Spot price request ends without a definite provider answer, such as an expired credential, throttling or a timeout
- **THEN** placement is not evaluated, the plan reports the refusal with the reason `spot_price_unavailable` and lists no candidates
- **AND** `apply` commits no intent, even when another pool has an eligible quote

#### Scenario: One candidate exceeds the price ceiling
- **WHEN** a configured pool has a fresh quote above the configured maximum price
- **THEN** that pool is reported as skipped with a stable reason
- **AND** the first eligible pool in order is reported as selected

#### Scenario: A later type is eligible while the first is not
- **WHEN** every pool of the first configured type is skipped and a pool of a later type is eligible
- **THEN** the plan reports the selected pool with its type and zone
- **AND** the launch uses that pool without changing the configured order

#### Scenario: No candidate is eligible
- **WHEN** no configured pool has a usable price or placement prerequisite
- **THEN** the plan is refused
- **AND** every pool's skip reason is reported

### Requirement: Honest cost scope
The controller and its documentation MUST identify what tracked cost and the
forward commitment estimate, and which charges they do not bound. They MUST NOT
present an estimate, instance-count limit, lifetime setting or billing alert as a
guaranteed cap on the AWS bill.

#### Scenario: Operator inspects a plan
- **WHEN** a plan reports tracked cost or a commitment
- **THEN** it identifies the price scope and the configured assumptions
- **AND** it names residual charges and cleanup-failure exposure
- **AND** it does not describe the estimate as the provider bill

### Requirement: Expiry is independent of queue demand
Every owned instance MUST have a validated maximum-lifetime deadline. Expiry cleanup MUST remain possible without Forgejo access or a readable scaling ledger. Unattended deployment acceptance MUST require a separately scheduled cleanup path outside the scaling process's failure boundary.

#### Scenario: Scaler stops while an instance runs
- **WHEN** an owned instance passes its valid expiry and the scaler is unavailable
- **THEN** the independently scheduled cleanup path can select and terminate that instance using its exact ownership scope

#### Scenario: Cleanup-only mode is planned
- **WHEN** cleanup-only mode runs without explicit apply
- **THEN** it reports the expired owned resources without terminating them
- **AND** it does not query the Forgejo queue or launch replacement capacity

### Requirement: Supported writer topology is explicit
The initial release MUST support one controller deployment with one durable local ledger and one write-capable scaling process. It MUST refuse a concurrent writer on that ledger. It MUST NOT claim distributed exclusion for different hosts or independent copies of state.

#### Scenario: Second writer uses the same ledger
- **WHEN** another scaling process holds the deployment's write lock
- **THEN** the second process exits without making a cloud mutation

#### Scenario: Operator considers multiple controllers
- **WHEN** controllers would use different ledgers for the same deployment identity
- **THEN** the documented supported topology excludes that configuration
- **AND** resource tags are not described as a distributed lock

### Requirement: Credentials remain in their intended boundary
Credential values MUST come from the operator's configured environment/file or the AWS SDK credential chain. Provisioning credentials MUST NOT reach a worker. Bootstrap credentials MUST remain the operator-owned image/template responsibility, not controller-generated user data or command arguments.

#### Scenario: Private deployment uses machine authentication
- **WHEN** an unattended controller is prepared for a live pilot
- **THEN** it uses an approved machine-identity route
- **AND** copying a human login cache is not a supported deployment step

#### Scenario: Logs or errors contain sensitive provider data
- **WHEN** a response includes an authorization value, token, secret configuration or user data
- **THEN** status and logs omit or redact that value
- **AND** raw response/configuration/environment dumps are not emitted

### Requirement: Status describes evidence rather than aspiration
The program MUST report stable decision/refusal reasons, operation identity and unresolved resources. It MUST distinguish an EC2 running state from a ready runner and from successful job completion. An unresolved resource or unreadable provider MUST NOT produce a clean-completion claim.

#### Scenario: Instance runs but worker readiness is unproven
- **WHEN** AWS reports the instance running without qualified runner-readiness evidence
- **THEN** status reports the known instance state and the readiness gap separately

#### Scenario: Resources cannot be confirmed gone
- **WHEN** cleanup or provider readback is unavailable
- **THEN** status identifies the unresolved operation and failure
- **AND** it does not report successful cleanup, successful CI or zero residual cost

### Requirement: Provider reads and the pass are bounded
Every AWS client MUST carry bounded connect and read timeouts without changing retry counts. `owned_instances`, `instances`, `spot_quote` and `console_output` MUST accept an optional deadline and MUST refuse before the next page or identifier once it is reached. One `apply` MUST bound its pass by `controller.pass_deadline_seconds` (30..290, default 240), an accepted range below the shipped unit's `TimeoutStartSec=300`. A read called without a deadline MUST behave as before.

#### Scenario: Inventory pagination reaches the deadline
- **WHEN** the clock reaches the pass deadline between two `DescribeInstances` pages
- **THEN** the read stops before requesting the next page
- **AND** it raises the local deadline refusal and makes no further call

#### Scenario: A read has no deadline
- **WHEN** a read is called without a deadline
- **THEN** it consumes every page and identifier exactly as before

#### Scenario: A deployment needs a longer pass
- **WHEN** a deployment needs a pass longer than `290` seconds
- **THEN** it raises the unit's `TimeoutStartSec` instead of setting a larger `pass_deadline_seconds`
- **AND** a larger value is refused as invalid configuration

### Requirement: A slow provider produces a bounded incomplete pass
When the pass deadline is reached before `launch` starts, `apply` MUST return `decision="refused"` with `reasons=["pass_deadline_exceeded"]` and a `phases_deferred` list naming the phases that did not complete, including when the read that crossed it returned no usable quote. It MUST NOT send an expired intent or a quote the deadline interrupted, and it MUST NOT terminate an instance it did not select. A phase that has already started MUST complete, except as specified for a batch.

#### Scenario: A slow quote read exhausts the pass
- **WHEN** a Spot quote read advances the clock past the pass deadline
- **THEN** `apply` refuses with `pass_deadline_exceeded`
- **AND** no `RunInstances` or `TerminateInstances` call is made
- **AND** `phases_deferred` names the phases that did not complete

#### Scenario: A final admission read exhausts the pass
- **WHEN** the last admission read returns after the pass deadline with no quote, an above-cap quote or a provider refusal
- **THEN** `apply` reports `pass_deadline_exceeded` and defers `admission` and `launch` instead of returning the ordinary refusal
- **AND** no `RunInstances` or `TerminateInstances` call is made

#### Scenario: A refusal is decided before the deadline
- **WHEN** the last admission read returns before the pass deadline with no usable quote
- **THEN** `apply` returns the ordinary refusal
- **AND** the result has no `pass_deadline_exceeded` reason and no `phases_deferred`

#### Scenario: The deadline reaches before expiry cleanup
- **WHEN** the pass deadline is reached before `expire` starts
- **THEN** no owned instance is terminated
- **AND** the pass reports `expire` and the later phases as deferred

### Requirement: The pass deadline ends a batch between launches
`apply` MUST check the pass deadline before it commits each worker of a batch and before it sends each capacity fallback. After the deadline it MUST NOT commit or send another launch, and it MUST release the operation of a worker whose requests were all rejected for capacity. The result MUST carry `pass_deadline_exceeded` and defer `launch`. Workers already launched MUST stay.

#### Scenario: The deadline passes during a batch
- **WHEN** the deadline passes while an accepted worker's request is in flight and more workers are admitted
- **THEN** `apply` reports `launched` with the reason `pass_deadline_exceeded`
- **AND** the ledger holds one operation for each worker already launched and no other

#### Scenario: The deadline passes during a capacity rejection
- **WHEN** a pool rejects a worker for capacity after the deadline and another pool remains
- **THEN** no further request is sent and the operation is `failed` without a reservation
- **AND** `apply` reports `launched` when an earlier worker launched, otherwise `refused`

### Requirement: Mutations do not take the pass deadline
The deadline MUST NOT be passed into `_send`, `RunInstances` or `TerminateInstances`. A frozen intent and its client token MUST be committed before the send, so a cancellation after a possibly accepted launch keeps the existing uncertain reconciliation path and resumes with the same token.

#### Scenario: A launch may have been accepted when the pass is cancelled
- **WHEN** the process stops after `RunInstances` may have been accepted and before a response was recorded
- **THEN** the operation remains non-terminal with its frozen request and token
- **AND** the next pass resumes that request instead of allocating a replacement

### Requirement: The independent reaper is outside the pass deadline
`reap`, `status` and `export` MUST keep their existing behaviour and MUST NOT take `controller.pass_deadline_seconds`. Expiry cleanup MUST remain schedulable on its own host and timer when the scaler's pass is deferred, refuses or is stopped.

#### Scenario: The reaper runs while the scaler pass is deferred
- **WHEN** an `apply` pass ends with `pass_deadline_exceeded`
- **THEN** an independently scheduled `reap --apply` can still select and terminate an expired owned instance
- **AND** the reaper is not bounded by the scaler's pass deadline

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

### Requirement: Admission stops after repeated futile launches
The controller MUST refuse a launch with the reason `recent_launches_futile` when at least three workers are considered and every considered worker is futile. It MUST evaluate this gate after every earlier admission reason and before it reads the launch template. The count of three and the window of 3600 seconds MUST be fixed values, not configuration. A hold MUST end without an operator action.

#### Scenario: Three futile workers hold admission
- **WHEN** demand is waiting, a slot is free, no recent launch covers the demand, and the three newest classified workers that are not older than 3600 seconds are all futile
- **THEN** the decision is `refused` with the single reason `recent_launches_futile` and a `launch_count` of 0
- **AND** no launch intent, reservation or instance is created
- **AND** no launch template or price is read and no budget is computed

#### Scenario: Fewer than three classified workers
- **WHEN** only two classified workers are not older than 3600 seconds and both are futile
- **THEN** the gate is open
- **AND** admission continues with the template, price and allowance checks as before

#### Scenario: A registered worker is among the newest three
- **WHEN** the three newest classified workers are two futile workers and one registered worker
- **THEN** the gate is open
- **AND** the evidence reports `considered` 3 and `futile` 2

#### Scenario: A registered worker is older than the newest three
- **WHEN** the three newest classified workers are futile and the next older classified worker registered
- **THEN** the gate holds

#### Scenario: A worker exactly at the window edge
- **WHEN** the oldest of three futile workers is exactly 3600 seconds old
- **THEN** that worker is inside the window
- **AND** the gate holds

#### Scenario: A worker leaves the window
- **WHEN** the oldest of three futile workers is more than 3600 seconds old
- **THEN** that worker is outside the window and only two workers are considered
- **AND** the gate is open

#### Scenario: Earlier reasons keep precedence
- **WHEN** the gate would hold and the ledger and the provider disagree about owned resources, no slot is free, no job is waiting, or recent launches already cover every waiting job
- **THEN** the decision reports that earlier reason as it did before
- **AND** it does not report `recent_launches_futile`

#### Scenario: A hold precedes the later reasons
- **WHEN** the gate holds and the launch template is unusable, a price is unavailable or the allowance is exhausted
- **THEN** the only reason is `recent_launches_futile`
- **AND** the decision carries no placement candidates and no budget

#### Scenario: A hold ends when its evidence ages out
- **WHEN** a hold is in force and the oldest of the three considered workers becomes older than 3600 seconds
- **THEN** the next pass is not held and admits within the slot limit and the allowance
- **AND** no operator action was taken

### Requirement: Only ended workers with an operation are classified
The controller MUST classify a worker only from a record that shows the instance has ended, meaning a provider state of `terminated` or `stopped`, and that carries an operation identifier of the shape this deployment generates. The ledger MUST hold that operation, under the same instance when it names one, in a row that names no other deployment, Region or (in `apply`) account. Any other record is no evidence and MUST NOT be counted.

#### Scenario: The instance has not ended
- **WHEN** a record shows the provider state `pending`, `running`, `shutting-down` or `stopping`, whatever else it shows
- **THEN** the record is no evidence
- **AND** a registered worker that still runs does not clear a hold

#### Scenario: The record names no operation of this deployment
- **WHEN** a record has no operation identifier, or one that does not match the shape this deployment generates
- **THEN** the record is no evidence

#### Scenario: A provider state outside the known list
- **WHEN** a record's provider state is null, or text that names none of the six provider states
- **THEN** that record has not ended and is no evidence
- **AND** the rest of the file is still usable

#### Scenario: The ledger holds none of the operations
- **WHEN** three ended records show the exit marker and no registration evidence, each carries an operation identifier of the right shape, and the ledger holds none of those operations
- **THEN** the records are no evidence and the gate is open
- **AND** the evidence reports `considered` 0 and `futile` 0

#### Scenario: The ledger holds the operations
- **WHEN** the same three records are read and the ledger holds their operations
- **THEN** the gate holds

#### Scenario: The ledger names another instance
- **WHEN** the ledger holds the operation of a record and names an instance other than the one the record is filed under
- **THEN** that record is no evidence

#### Scenario: The ledger names no instance
- **WHEN** the ledger holds the operation of a record and names no instance for it
- **THEN** the record is evidence under any instance identifier

#### Scenario: The ledger row belongs to another deployment
- **WHEN** three ended records show the exit marker and no registration evidence, and the ledger holds their operations in rows whose frozen request names another deployment
- **THEN** the records are no evidence and the gate is open
- **AND** the evidence reports `considered` 0 and `futile` 0

#### Scenario: A row that names no deployment still counts
- **WHEN** the ledger holds the operation of a record in a row whose frozen request names no readable deployment
- **THEN** the record is evidence, as it is for a row that names this deployment

#### Scenario: A row whose request does not decode does not stop a pass
- **WHEN** the ledger holds a terminal row with a settled cost whose frozen request does not decode, because the text is not JSON or its nesting passes the decoder's limit, and no record exists
- **THEN** `plan` and `apply` read that row as one that names no readable deployment, and decide as they do without it
- **AND** neither command exits with an unexpected error

#### Scenario: A rename does not carry the hold over
- **WHEN** a drained ledger and the record of its workers are kept through a change of the deployment name, and the three newest workers of the old name ended without registering
- **THEN** `plan` and `apply` do not hold admission under the new name for those workers, and the remaining gates decide as they do for any new deployment
- **AND** the old rows stay in the ledger

#### Scenario: The same ledger and record hold under the old name
- **WHEN** the ledger and the record of the previous scenario are read again with the old deployment name
- **THEN** the gate holds

#### Scenario: A move to another Region or account does not carry the hold over
- **WHEN** a drained ledger and the record of its workers are kept through a move to another Region or account under the same deployment name, and the three newest workers of the old scope ended without registering
- **THEN** `apply` does not hold admission in the new scope for those workers, the remaining gates decide as they do for any new deployment, and the same ledger and record still hold in the old one
- **AND** `plan` compares the Region only, so it can still report the hold after a move to another account

#### Scenario: A worker that the ledger does not hold takes no place among the newest three
- **WHEN** the three newest ended workers are not in the ledger, and the three next older workers are futile and in the ledger
- **THEN** the older three are the considered workers
- **AND** the gate holds

#### Scenario: Planning and applying count the same workers
- **WHEN** `plan` and `apply` read the same record against the same ledger, and every row of the ledger holds the account that `apply` resolves
- **THEN** both report the same `considered` and `futile` counts

### Requirement: An ended worker is registered or futile by its markers
A classified worker MUST be registered when its record shows registration evidence: the registration step, a step that the shipped first-boot script prints only after registration, a one-job process outcome or a Spot interruption notice. It MUST be futile when its record shows the exit marker (the `bootstrap exiting rc=<n>` status) and no registration evidence.

#### Scenario: A worker ends before it registers
- **WHEN** a record shows the provider state `terminated`, the exit marker and no registration evidence
- **THEN** the worker is futile

#### Scenario: A worker registered and ended
- **WHEN** a record shows the provider state `terminated` and the registration step
- **THEN** the worker is registered
- **AND** this holds whether or not the record shows the exit marker

#### Scenario: The registration line was lost
- **WHEN** a record shows the provider state `terminated`, the exit marker, no registration step and a one-job process outcome
- **THEN** the worker is registered
- **AND** it is not futile

#### Scenario: The console does not reach the end
- **WHEN** a record shows the provider state `terminated`, no exit marker and no registration evidence
- **THEN** the record is no evidence
- **AND** it neither counts toward the gate nor clears a hold

### Requirement: The considered workers are the newest within a fixed window
The controller MUST order classified workers by the record's end time, `ended`, or `seen` for a record without it, and MUST NOT use another clock. A worker is inside the window when the controller clock minus its end time is at most 3600 seconds. The considered workers MUST be the three inside the window with the newest end time, and every other one whose end time equals the third's.

#### Scenario: The age is measured from the end
- **WHEN** a record has a `first_seen` 7200 seconds before the controller clock and an `ended` 100 seconds before it
- **THEN** the age of that worker is 100 seconds

#### Scenario: A stopped worker is later read in another state
- **WHEN** a registered worker that a read observed `stopped` is read `shutting-down` by a later run
- **THEN** its record keeps the state `stopped` and its `ended`, and it is still classified as registered

#### Scenario: A later read of an ended worker is no newer launch
- **WHEN** `export` reads an older registered worker again for a late console while three newer futile workers hold
- **THEN** its `seen` moves and its `ended` does not
- **AND** the hold stays

#### Scenario: A tie at the third place
- **WHEN** four classified workers share one end time, three are futile and one registered
- **THEN** all four are considered
- **AND** the gate is open

#### Scenario: Every classified worker has aged out
- **WHEN** every classified worker is older than 3600 seconds
- **THEN** no worker is considered
- **AND** the gate is open

### Requirement: The launch evidence is an optional brake
The controller MUST treat a missing, unreadable, stale or malformed record as no evidence, and no evidence MUST NOT deny a launch. The record is not an input to live admission. It MUST NOT replace or relax any prerequisite of positive live admission, and every prerequisite still applies to a launch that the gate lets through. The gate MUST only withhold launches.

#### Scenario: The record is missing
- **WHEN** no file exists at the record path
- **THEN** the evidence state is `missing`
- **AND** the gate is open and admission continues as it would without the gate

#### Scenario: An open gate leaves every prerequisite in force
- **WHEN** the gate is open and the template is unusable, a price is unavailable or the allowance is exhausted
- **THEN** the launch is refused for that reason as it was before
- **AND** otherwise the decision differs from one made without the gate only by `launch_evidence`

#### Scenario: Evidence returns
- **WHEN** `export` next writes a valid record after the state was `stale` or `missing`
- **THEN** the next pass reports `fresh` and evaluates the gate normally

### Requirement: The evidence is read from one file without side effects
The controller MUST read the evidence only from `observed.json` in the `export` directory beside the ledger. It MUST NOT write, repair or delete that file. It MUST NOT make a provider or queue call to read it or to count its workers. A failed ledger read MUST stop the pass. It MUST NOT block on the path and MUST read only a regular file that is not a link. The evidence state MUST be exactly one of `missing`, `unreadable`, `stale`, `malformed` or `fresh`, tested in that order.

#### Scenario: The record cannot be read
- **WHEN** the file exists and cannot be opened or read
- **THEN** the evidence state is `unreadable`
- **AND** the gate is open

#### Scenario: The path is not a regular file
- **WHEN** the path names a FIFO, a directory or another file that is not a regular file
- **THEN** the evidence state is `unreadable` and the read does not block, even for a FIFO that has no writer
- **AND** the gate is open, whatever the modification time of the path

#### Scenario: The path is a link
- **WHEN** the path is a link, whatever it points to
- **THEN** the evidence state is `unreadable`
- **AND** the gate is open

#### Scenario: The record is stale
- **WHEN** the file's modification time is more than 600 seconds before the controller clock
- **THEN** the evidence state is `stale`
- **AND** the gate is open, whatever the records say

#### Scenario: The record is exactly at the staleness bound
- **WHEN** the file's modification time is exactly 600 seconds before the controller clock
- **THEN** the evidence state is `fresh`

#### Scenario: The record is dated in the future
- **WHEN** the file's modification time is after the controller clock
- **THEN** the evidence state is `stale`
- **AND** the gate is open

#### Scenario: The heartbeat advances while the pass reads the record
- **WHEN** `export` advances the record's modification time after the pass starts the evidence read and before the reader takes the file's status
- **THEN** the reader reads the controller clock after it takes that status, so the modification time is not after the clock and a fresh record of three futile workers still holds
- **AND** the age, the date of each record and the window are judged against that one reading

#### Scenario: The file is malformed
- **WHEN** the file's modification time is fresh and the file is not UTF-8 JSON, is not an object, carries a `version` other than the one `export` writes, or has an `instances` value that is not an object
- **THEN** the evidence state is `malformed`
- **AND** the gate is open

#### Scenario: One record is invalid
- **WHEN** the file's modification time is fresh and one record has a field that the gate reads with the wrong type, a `seen` that is not a finite number or is after the controller clock, or an `ended` that is not null, not a finite number or is after the controller clock
- **THEN** the evidence state is `malformed` for the whole file
- **AND** no record from that file is used

#### Scenario: An instance key that `export` rejects
- **WHEN** the file's modification time is fresh and one key of `instances` is not an instance identifier of the shape that `export` accepts
- **THEN** the evidence state is `malformed` for the whole file
- **AND** three futile records filed under such keys do not hold admission

#### Scenario: A marker value that `export` cannot write
- **WHEN** the file's modification time is fresh and a record's `job_process` or `spot_interruption` is neither null nor the value that `export` stores, such as an empty list or a pair whose outcome and status disagree
- **THEN** the evidence state is `malformed` for the whole file
- **AND** the marker is not read as registration evidence

#### Scenario: The export unit writes to another path
- **WHEN** `export` runs with a state file other than the default path
- **THEN** the controller reports `missing` or `stale` for the default path
- **AND** it does not look for a record anywhere else

#### Scenario: The controller leaves the record alone
- **WHEN** `plan` or `apply` runs
- **THEN** the bytes and the modification time of the record are unchanged

#### Scenario: The gate counts against the ledger operations of this deployment
- **WHEN** `plan` or `apply` decides on a record that holds futile workers
- **THEN** the workers are counted against the operations of this deployment that the same pass looks up in its open ledger
- **AND** the gate makes no provider call and no queue call

#### Scenario: The ledger lookup fails
- **WHEN** the ledger cannot be read while the gate counts its workers
- **THEN** the pass fails and no launch request is sent

### Requirement: The evidence read is bounded and decided from the open file
The controller MUST take the type, the modification time and the size of the record from the open file and decide before it reads any content. It MUST read the open file itself, not through a buffered stream, and fetch at most 16 MiB plus one byte from it, and MUST treat a file above 16 MiB as `malformed`. It MUST refuse the JSON constants `NaN`, `Infinity` and `-Infinity`, and a JSON object that names a member twice, when it decodes the file, so a file that holds one is `malformed`.

#### Scenario: The file holds a nonstandard JSON constant
- **WHEN** the file's modification time is fresh and the file holds `NaN`, `Infinity` or `-Infinity`, in a field that the gate reads or in one that it does not
- **THEN** the evidence state is `malformed` for the whole file
- **AND** three futile records in the same file do not hold admission

#### Scenario: A JSON object names a member twice
- **WHEN** the file's modification time is fresh and a JSON object in the file names one member twice, at the top level, in `instances` or in a record, whatever the two values are
- **THEN** the evidence state is `malformed` for the whole file
- **AND** three futile records in the same file do not hold admission, even when the last value of the repeated member is valid

#### Scenario: An instance key repeats
- **WHEN** the file's modification time is fresh and `instances` holds one key twice, a registered record under the first and a futile record under the second
- **THEN** the evidence state is `malformed` for the whole file
- **AND** the futile record, which a decoder that keeps the last value would use alone, does not hold admission

#### Scenario: The file is larger than the size bound
- **WHEN** the file's modification time is fresh and the file is larger than 16 MiB
- **THEN** the evidence state is `malformed`
- **AND** the controller reads none of its content, and the gate is open

#### Scenario: A stale file is not read whatever its size
- **WHEN** the file is larger than 16 MiB and its modification time is more than 600 seconds before the controller clock, or after it
- **THEN** the evidence state is `stale`
- **AND** the controller reads none of its content, and the gate is open

#### Scenario: The file is exactly at the size bound
- **WHEN** the file's modification time is fresh and the file is exactly 16 MiB
- **THEN** the controller reads it and the evidence state is the one its content gives

#### Scenario: The file grows past the size bound while it is read
- **WHEN** the file grows past 16 MiB after the controller took its size
- **THEN** the controller fetches at most 16 MiB plus one byte from the file, however far the file has grown
- **AND** the evidence state is `malformed` and the gate is open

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

### Requirement: Tracked cost from launch evidence

The controller MUST record the accepted request's Spot price, the admitted
incidental rate and buffer, and the provider's launch time, and MUST compute
tracked cost from them in exact integer micro-units. Cost MUST use a 60-second
minimum billed duration, counted once: the floored duration is the accrued
duration and the start of the remaining commitment. Cost MUST NOT exceed the
operation's stored lifetime.

#### Scenario: A worker is launched
- **WHEN** a request is accepted
- **THEN** the operation stores the accepted quote's price and the admitted incidental rate and buffer
- **AND** the first reconcile that observes the instance stores its provider launch time
- **AND** accrued cost grows with the seconds it has lived at that price

#### Scenario: A short-lived worker is settled
- **WHEN** an operation is billed for less than the one-minute minimum
- **THEN** its whole cost uses the one billed minute
- **AND** the same minute is not also charged as remaining life

#### Scenario: The price or the incidental rate was not recorded
- **WHEN** an operation has no recorded price
- **THEN** its cost uses the higher of the configured maximum and the frozen request `MaxPrice`
- **AND** a row without a recorded incidental rate uses the configured rate

### Requirement: Settlement

An operation that reaches a terminal state MUST be settled exactly once, and a
stored settled cost MUST NOT be rewritten by a later reconcile, retry or
configuration change. An instance that aged out unobserved MUST be settled at its
full stored lifetime at its recorded price, or at the frozen request
`MaxPrice` when none was recorded. A definite pre-launch failure MUST settle at
zero.

#### Scenario: A worker terminates
- **WHEN** a reconcile observes the instance `terminated`
- **THEN** the operation's final cost is settled once
- **AND** a later reconcile does not change the settled cost

#### Scenario: An instance ages out unobserved
- **WHEN** the provider no longer returns an instance after the retention window
- **THEN** the operation is settled at its full stored lifetime
- **AND** the settlement uses the frozen request `MaxPrice` when no price was recorded
- **AND** it is not treated as a zero-cost launch

#### Scenario: A launch is rejected before creation
- **WHEN** the provider definitely refuses the request
- **THEN** the operation settles at zero
- **AND** no instance cost is charged to the window

### Requirement: Forward cost commitment

The admission commitment MUST be tracked spend plus, for every non-terminal
operation, its worst-case remaining cost and its admitted buffer. Remaining
cost MUST be priced at no less than the accepted price and the frozen
`MaxPrice`, at the admitted incidental rate, over its durable lifetime. An
operation the upgrade marked as backfilled, or whose stored request does not
have its stored hash, MUST keep its stored reservation as a floor; any other
operation MUST NOT be floored.

#### Scenario: The allowance admits fewer workers than the free slots
- **WHEN** the window's commitment plus one worst-case worker exceeds the allowance
- **THEN** the batch is capped or refused with the budget reason
- **AND** the decision reports spend, commitment and remaining allowance

#### Scenario: The ceiling is lowered while a worker is alive
- **WHEN** the configured maximum price drops below an outstanding operation's accepted price
- **THEN** its remaining commitment stays at the accepted price or the frozen request ceiling
- **AND** a lowered configured incidental rate or buffer does not change it
- **AND** the lowered ceiling cannot make another worker look affordable on the shortfall

#### Scenario: The stored request of a live worker is damaged
- **WHEN** the stored request of an outstanding operation does not have its stored hash and the configured maximum price is lowered
- **THEN** the operation commits no less than its stored reservation
- **AND** the damage does not make another worker affordable

#### Scenario: A cost setting is edited while a worker is outstanding
- **WHEN** the configured maximum price, incidental rate, buffer or lifetime changes
- **THEN** an operation already admitted keeps the incidental rate, buffer and lifetime it was admitted under
- **AND** its forward commitment uses the highest of the configured maximum price, the frozen request ceiling and the accepted price, so a raised maximum raises it

#### Scenario: Restart with an outstanding operation
- **WHEN** the process restarts with a non-terminal operation
- **THEN** its accrued cost and remaining commitment are unchanged by the restart
- **AND** restart does not reset the admission allowance

### Requirement: Release of committed cost

Unspent commitment MUST be released as a non-terminal operation ages and MUST be
released when it settles. Money already spent MUST NOT be refunded, and a
completed operation MUST be charged to the window it started in.

#### Scenario: A worker settles
- **WHEN** an operation reaches a terminal state
- **THEN** its remaining commitment is released
- **AND** its settled cost stays charged to the window it started in

### Requirement: Upgrade from the reservation schema

The ledger MUST upgrade a version-1 or version-2 file in place, exactly once,
after a size-matched backup, refusing without mutation when that copy or the
parameters are unavailable. The upgrade MUST add the incidental rate, buffer
and backfill marker, keep settled costs and terminal inputs, and backfill
non-terminal rows while marking them. Read-only observation MUST accept every
earlier schema without writing; rollback MUST restore the backup.

#### Scenario: The first writable run after promotion
- **WHEN** a writable command opens a version-1 or version-2 file with the configured parameters
- **THEN** it copies the file, upgrades the schema and backfills terminal operations
- **AND** it records the configured incidental rate and buffer on non-terminal operations
- **AND** a row whose request records no price settles at the configured maximum
- **AND** the file reports the new version while the backup remains beside it

#### Scenario: The backup cannot be written
- **WHEN** the copy fails or its size differs
- **THEN** the command refuses before the first schema write
- **AND** the file stays at its original version

#### Scenario: Observation runs before the upgrade
- **WHEN** a read-only command opens a version-1 or version-2 file
- **THEN** it reports operations with cost defaults and conservative estimates
- **AND** it does not write to the file

#### Scenario: Rolling back after an upgrade
- **WHEN** the previous release must read the ledger again
- **THEN** the backup copy is restored in place of the upgraded file
- **AND** the restored file reports its original version

### Requirement: Burstable CPU-credit evidence
Plan evidence MUST report, for every candidate, whether its instance family is
burstable and the CPU-credit mode or an explicit unknown. Prerequisite evidence
MUST report the launch template's credit specification and the instance type's
burstability. Neither MUST present surplus CPU credits as bounded by the tracked
cost estimate, and the launch request MUST NOT set a credit specification. The
template's absent, recognized and unrecognized credit-specification states MUST
stay distinct.

#### Scenario: A burstable candidate is planned
- **WHEN** a candidate's family is burstable and the launch template sets no credit specification
- **THEN** the plan reports the family's default credit mode
- **AND** it reports the AWS family default as the mode's source
- **AND** it reports surplus CPU credits as unquantified
- **AND** it does not query the account-level default credit specification

#### Scenario: A non-burstable or unknown family is planned
- **WHEN** a candidate's family is known non-burstable and the template pins no mode
- **THEN** the plan reports the credit mode as not applicable
- **WHEN** the template pins a recognized mode for that family
- **THEN** the plan reports that mode with the template as its source
- **WHEN** the family is not in the supported table
- **THEN** the plan reports the credit mode as unknown rather than guessing

#### Scenario: The launch template sets a credit mode
- **WHEN** the template's `CreditSpecification` names `standard` or `unlimited`
- **THEN** the plan reports that mode with the template as its source
- **AND** the frozen launch request still carries no credit specification

#### Scenario: The launch template sets an unrecognized credit mode
- **WHEN** the template's `CreditSpecification` is present but names no recognized mode
- **THEN** the plan reports the mode as `null` with `template-unrecognized` as its source
- **AND** it does not report the family default as the mode
- **AND** it reports surplus CPU credits as unknown
- **AND** the prerequisite check reports the raw value and `credit_specification_invalid` drift

#### Scenario: The template's credit evidence cannot be read
- **WHEN** the prerequisite check cannot read the launch template
- **THEN** it reports the credit evidence as unavailable
- **AND** it does not report a pass

#### Scenario: The cost estimate is described
- **WHEN** a plan or the operations documentation describes tracked cost
- **THEN** surplus CPU credits are named as a separate residual charge
- **AND** the estimate is not described as a cap on the AWS bill

### Requirement: Present but unrepresentable credit evidence stays unknown

A launch template credit specification that is present but cannot be represented
as bounded evidence MUST stay present. A burstable candidate MUST report it as
unknown credit evidence rather than the family default, and the prerequisite
check MUST report drift rather than a pass.

#### Scenario: The launch template sets an unrepresentable credit mode
- **WHEN** the template's `CreditSpecification` is present but empty, non-printable, non-ASCII or longer than the bounded evidence allows
- **THEN** it stays present: it is unknown credit evidence, never an absent specification
- **AND** a burstable candidate's plan reports the mode as `null` with `template-unrecognized` as its source
- **AND** it does not report the family default as the mode
- **AND** it reports surplus CPU credits as unknown
- **AND** the prerequisite check reports `credit_specification_invalid` drift and does not report a pass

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

### Requirement: Recent launches cover waiting demand for a claim grace
An owned operation in the `starting` or `running` state that was created less than `controller.claim_grace_seconds` ago is a recent launch, and each recent launch MUST cover one waiting job. An operation in any other state MUST NOT cover a job. The controller MUST measure the age from the operation's recorded creation time. An operation that has reached the grace MUST NOT cover a job, so a job that is still waiting MAY get a new worker.

#### Scenario: A booting worker covers its job
- **WHEN** one job is waiting, one owned operation in the `starting` or `running` state was created less than the grace ago, and the slots permit at least one more worker
- **THEN** the decision is `wait` with the reason `awaiting_claim` and a `launch_count` of 0
- **AND** `recent_launches` is 1
- **AND** no launch intent, reservation or instance is created

#### Scenario: A terminating worker covers no job
- **WHEN** one job is waiting, the only owned operation created less than the grace ago is in the `terminating` state, and the slots and the allowance permit at least one more worker
- **THEN** `recent_launches` is 0
- **AND** the controller requests one worker within the slot limit and the allowance

#### Scenario: A recent worker never claims its job
- **WHEN** the worker of a recent launch fails during bootstrap or never registers, and its job is still waiting
- **THEN** the operation stops covering the job when it enters the state `terminating`, reaches a terminal state or reaches the grace, whichever comes first
- **AND** the next admission MAY then launch a replacement within the slot limit and the allowance

#### Scenario: The controller restarts inside the grace
- **WHEN** the process restarts while a recent launch is younger than the grace
- **THEN** the grace is measured from the creation time recorded in the ledger
- **AND** the restart neither extends the grace nor forgets the launch

### Requirement: Admission requests only the demand that no recent launch covers
Admission MUST request at most the lesser of the free slots and the waiting jobs minus the recent launches, never fewer than zero. Every operation that is not terminal or failed still occupies a slot, whether or not it covers a job.

#### Scenario: Demand exceeds the recent launches
- **WHEN** three jobs are waiting, two owned operations in the `starting` or `running` state are recent, and the slots and the allowance permit at least one more worker
- **THEN** the controller requests one worker
- **AND** the decision reports `recent_launches` 2 beside a demand of 3

#### Scenario: Waiting jobs are fewer than the recent launches
- **WHEN** one job is waiting, two owned operations in the `starting` or `running` state are recent, and the slots permit at least one more worker
- **THEN** the decision is `wait` with the reason `awaiting_claim` and a `launch_count` of 0
- **AND** `recent_launches` is 2
- **AND** the demand left uncovered is zero, not negative

#### Scenario: An existing reason keeps precedence
- **WHEN** the ledger and the provider disagree about owned resources, no slot is free, or no job is waiting
- **THEN** the decision reports `owned_state_discrepancy`, `slot_busy` or `no_runnable_demand` as it did before
- **AND** it does not report `awaiting_claim`
- **AND** a `slot_busy` or `no_runnable_demand` decision still reports `recent_launches`

### Requirement: The claim grace is bounded
`controller.claim_grace_seconds` MUST be an integer from 60 to 1800 and MUST default to 300, equal to the claim window of the published bootstrap. A value outside that range MUST be refused as invalid configuration. The grace MUST NOT change the slot limit, the allowance or the price checks.

#### Scenario: The grace is out of range
- **WHEN** `controller.claim_grace_seconds` is below 60, above 1800 or not an integer
- **THEN** the configuration is refused with `CONFIG_INVALID` and a detail that names `controller.claim_grace_seconds`
- **AND** no launch is planned or sent

#### Scenario: The grace is not configured
- **WHEN** the deployment configuration omits `controller.claim_grace_seconds`
- **THEN** the grace is 300 seconds
- **AND** that value equals the claim window of the published bootstrap

### Requirement: A decision reports the recent launches it counted
Every decision that admission computes, whether it launches, waits or refuses for an admission reason, MUST report `recent_launches`, the number of recent launches it counted. A result that ends before admission computes a decision, such as an owned-state discrepancy found by reconciliation, an invalid state, a changed scope, a refused observation or a deadline deferral, is not required to carry `recent_launches`. The grace MUST NOT change the read-only behaviour of `plan`.

#### Scenario: Planning reports the same coverage as apply
- **WHEN** the operator runs `plan` while a recent launch exists and the ledger matches the provider inventory
- **THEN** the plan reports the same `recent_launches`, `launch_count` and reason that an `apply` would use
- **AND** no launch intent, reservation or instance is created

### Requirement: Explanation of the plan decision
`explain` MUST evaluate what `plan` evaluates, MUST NOT mutate anything that `plan` does not, and MUST state the decision, and for each reason code in the result its meaning and next step. A code with no recorded meaning MUST still be printed.

#### Scenario: A refused evaluation
- **WHEN** the evaluation refuses, also before it returns a plan result
- **THEN** the output names the reason code with a next step
- **AND** the command exits `2`

#### Scenario: A code with no recorded meaning
- **WHEN** the result carries a code that the table does not hold
- **THEN** the output still names that code

### Requirement: A timed pass does not read settled history
`apply` MUST read only the ledger operations that are not settled, that the instance inventory names, that the budget window holds, or that the launch evidence counts. `export` MUST count the settled operations without reading their rows. Neither MUST delete a row.

#### Scenario: Many settled operations
- **WHEN** the ledger holds settled operations outside the budget window that no instance names
- **THEN** `apply` and `export` read none of their rows

#### Scenario: The instance of a settled operation still lives
- **WHEN** the inventory names a settled operation
- **THEN** `apply` reads that operation, reports the discrepancy and launches nothing

#### Scenario: An unknown state
- **WHEN** a row holds a state that the controller does not know
- **THEN** it occupies the slot

### Requirement: The queue wait record read is bounded
The controller MUST read `queue-seen.json` without blocking and without following a link. A link, a file that is not regular and a file above 16 MiB MUST count as an unreadable file. The record MUST decode as UTF-8 JSON without the constants `NaN`, `Infinity` or `-Infinity` and without repeated object members; any such content MUST count as an unreadable file.

#### Scenario: A FIFO at the path
- **WHEN** `plan` runs with the queue wait on and a FIFO is at the path
- **THEN** the read does not block and the result reports `queue_seen_reset`

#### Scenario: A repeated JSON member or a nonstandard constant
- **WHEN** `queue-seen.json` repeats a member at any level or holds `NaN`, `Infinity` or `-Infinity`
- **THEN** the record counts as unreadable and the result reports `queue_seen_reset`
