# spot-runner-lifecycle Specification

## Purpose
Control the lifecycle of a bounded fleet of owned AWS Spot runner instances
while preserving resource identity, crash recovery and Forgejo's ownership of
job results.

## Requirements

### Requirement: Explicitly pinned launch prerequisites

Live provisioning MUST use an operator-prepared launch template with an explicit numeric
version and literal immutable image ID. Region and deployment identity MUST be explicit. A
candidate MAY pin its own numeric template version. The controller MUST NOT create VPCs,
subnets, security groups, IAM roles, images or bootstrap-secret infrastructure.

#### Scenario: Approved immutable template
- **WHEN** the configured template version resolves to the approved image and worker contract
- **THEN** that exact configuration is recorded in launch intent
- **AND** the launch uses the configured Region and a configured pool without automatic substitution

#### Scenario: Candidate-specific template version
- **WHEN** a placement candidate pins its own numeric template version
- **THEN** the launch intent for that candidate records that exact version
- **AND** every candidate version used still satisfies the worker template contract

#### Scenario: Mutable or incomplete prerequisites
- **WHEN** the template uses a moving version alias, a dynamically resolved image or missing required worker settings
- **THEN** live provisioning is refused before a launch request

### Requirement: Bounded owned-instance fleet
The deployment MUST permit at most the configured `controller.max_instances`
(a whole number of at least 1, default 1) nonterminal owned instances or unresolved launch intents.
Pending, starting, running, terminating and uncertain workers MUST each consume
one slot, and any other value MUST be rejected. Each worker MUST have
its own admission, reservation and ledger operation, and the controller MUST NOT
terminate a running worker to enforce the limit.

#### Scenario: Instance is starting or termination is incomplete
- **WHEN** the deployment has filled every configured slot with nonterminal
  instances or unresolved launches
- **THEN** further demand does not create another instance

#### Scenario: Configured limit is lowered below the live count
- **WHEN** the configured limit is lower than the number of live owned workers
- **THEN** new admission waits and reports the over-limit condition
- **AND** no running worker is terminated to enforce the limit

#### Scenario: Capacity rejection falls through to the next candidate
- **WHEN** a definite capacity rejection advances the same admission to the next configured candidate
- **THEN** no additional instance, reservation or ledger operation is created
- **AND** the fallback uses `MinCount` and `MaxCount` of one

#### Scenario: Unrecorded owned resource exists
- **WHEN** remote discovery finds matching owned resources that cannot be reconciled with durable state
- **THEN** new launches are blocked
- **AND** the discrepancy is reported rather than treated as available capacity

### Requirement: Ordered capacity fallback within one admission

When the provider definitely rejects a launch for insufficient capacity, and only then,
the controller MAY attempt the next configured pool in order within the same admission. It
MUST NOT retry a pool, create a second instance, or fall through for any other failure. If
every pool is rejected the slot MUST stay free with a stable reason.

#### Scenario: First candidate lacks capacity
- **WHEN** the first selected pool is definitely rejected for insufficient instance capacity
- **THEN** the same admission attempts the next configured pool once, in order
- **AND** the worker's operation, reservation and slot are preserved

#### Scenario: Non-capacity or uncertain provider failure
- **WHEN** the launch fails for a reason other than insufficient capacity, or its outcome is uncertain
- **THEN** the controller does not attempt another pool
- **AND** the operation follows the existing failed or uncertain path

#### Scenario: Every candidate lacks capacity
- **WHEN** every configured pool is definitely rejected for insufficient capacity
- **THEN** the operation is failed and the slot is free
- **AND** the queue remains unserved with a stable reason code and no reported launch

#### Scenario: Price evidence expires before the next candidate is sent
- **WHEN** the next configured pool's Spot quote becomes older than the freshness limit while the previous attempt runs
- **THEN** that pool is not frozen or sent
- **AND** a later pool with fresh evidence may still be attempted
- **AND** if none remains, the operation is failed with a free slot and a stable stale-price reason, without a new admission or reservation

#### Scenario: A rotated worker is rejected for capacity
- **WHEN** a worker's rotation starts inside the preferred type and that pool is definitely rejected for insufficient capacity
- **THEN** the same worker tries the remaining zones of the preferred type before any later type
- **AND** the frozen request advances within the same operation and reservation

### Requirement: Durable idempotent launch intent
Before requesting a launch, the controller MUST durably record operation identity, frozen launch parameters, an idempotency token, ownership, expiry and the required reservation. Retries MUST reuse the same token and parameters and MUST NOT send a damaged intent or one older than 900 seconds. A definite capacity rejection MAY advance to the next ordered candidate as specified for fallback, replacing the frozen request and token together. A failed durable write MUST prevent the cloud request.

#### Scenario: Process stops before sending the request
- **WHEN** launch intent committed but the process stopped before calling AWS, and the intent passes the resume checks, including the 900-second age bound and the request hash
- **THEN** recovery resumes the same operation
- **AND** it does not allocate a replacement operation solely because the process restarted

#### Scenario: Intent is still unresolved long after it was committed
- **WHEN** the `resume` phase of `apply` reaches an intent that has no confirmed instance after reconciliation, is more than 900 seconds old, and passes the client-token window, elapsed-lifetime and lifetime-mismatch checks
- **THEN** `apply` refuses with `unresolved_intent_lifetime_short`
- **AND** no `RunInstances` request is sent
- **AND** the operation keeps its state, frozen request, client token and reservation
- **AND** no replacement launch is admitted while the intent remains unresolved
- **AND** a later `apply` whose reconciliation finds the intent's instance settles the row without an operator

#### Scenario: Stored request of an unresolved intent is damaged
- **WHEN** the `resume` phase of `apply` reaches an intent that passes every other resume check, and its stored request does not have its stored hash
- **THEN** `apply` refuses with `unresolved_intent_request_damaged`
- **AND** no `RunInstances` request is sent
- **AND** the operation keeps its state, slot, client token and reservation
- **AND** no replacement launch is admitted while the intent remains unresolved

#### Scenario: Durable state cannot commit
- **WHEN** the state transaction fails or another writer owns the deployment
- **THEN** no launch request is sent

### Requirement: Uncertain creation remains owned
A timeout or lost launch response MUST be treated as uncertain creation rather than proof that no instance exists. Recovery MUST discover by the operation's immutable identity and reconcile the result. Changing Region, placement, template or token to bypass uncertainty MUST be forbidden; the only permitted placement change is the configured ordered pool fallback after a definite capacity rejection, which keeps the same operation and reservation.

#### Scenario: AWS created an instance but the response was lost
- **WHEN** a retry follows an uncertain request
- **THEN** it uses the same frozen operation and discovers the existing instance
- **AND** at most that supported operation is resumed

#### Scenario: Discovery is unavailable
- **WHEN** AWS cannot establish whether the uncertain instance exists
- **THEN** the intent and reservation remain outstanding
- **AND** no replacement launch is admitted

#### Scenario: AWS rejects the first request with a code that proves no instance
- **WHEN** the first request ends with a client error that AWS documents as a rejection, such as a vCPU limit, a full subnet or an unsupported type
- **THEN** the operation is `failed` and its reservation is released

#### Scenario: AWS keeps the Spot request open
- **WHEN** the first request ends with `SpotMaxPriceTooLow`
- **THEN** the operation is `uncertain`, because the open request can still start an instance

### Requirement: Evidence-based close of an unresolved launch
An operator command MUST close an operation without a confirmed instance only when 15 minutes have passed since its expiry and complete provider reads show no open one-time Spot request created since it and no instance, in any state, with its client token or ownership tags. Otherwise it MUST refuse with a reason and change nothing. Without `--apply` it MUST NOT write. A close MUST hold the writer lock from before the reads, charge a full worker lifetime and keep the row.

#### Scenario: Nothing was launched
- **WHEN** the wait has passed and the complete reads show neither an instance nor an open Spot request
- **THEN** a run without `--apply` reports `would_close` and a run with it closes the operation
- **AND** the operation no longer stops admission

#### Scenario: The launch could still have an instance
- **WHEN** the wait has not passed, a read is incomplete, an open Spot request can belong to the launch or an instance in any state does
- **THEN** the operation keeps its state, token and reservation

#### Scenario: An instance appears after the close
- **WHEN** a later inventory shows an instance with the closed operation's tag
- **THEN** no launch is admitted and expiry cleanup selects the instance

### Requirement: Narrow resource ownership
Every launch MUST atomically tag its deployment, operation and expiry. Discovery and cleanup MUST select only that ownership scope. Resources with missing, contradictory or foreign ownership MUST NOT be terminated by the controller.

#### Scenario: Foreign instance is visible
- **WHEN** an instance does not match the configured deployment and operation ownership
- **THEN** cleanup does not terminate that instance

#### Scenario: Tags are malformed
- **WHEN** expiry or ownership metadata cannot be validated
- **THEN** cleanup reports a refusal for that resource
- **AND** it does not guess ownership or expiry

### Requirement: Operator-owned ephemeral bootstrap
The approved worker image/template MUST register a repository-scoped ephemeral Forgejo runner, execute at most one job using the supported one-job mode, and request instance termination when that job attempt ends or the claim window passes without a job. It MUST handle failure before job assignment as well as completed work. ci-burst MUST NOT distribute registration secrets or provisioning credentials to workers.

#### Scenario: One job completes
- **WHEN** the ephemeral runner finishes its assigned job
- **THEN** the worker exits and requests instance termination
- **AND** the controller does not treat the runner's registration as reusable

#### Scenario: No job arrives or bootstrap fails
- **WHEN** a worker never receives work or its bootstrap process fails
- **THEN** its maximum lifetime and independent expiry cleanup still apply
- **AND** ephemeral registration alone is not considered an expiry mechanism

#### Scenario: The claim window passes without a job
- **WHEN** every poll that has returned is empty, the claim deadline has passed and no poll is running
- **THEN** the worker runs no job and requests instance termination
- **AND** its maximum lifetime and independent expiry cleanup remain the outer bound

### Requirement: Termination requires remote confirmation
A successful termination request MUST NOT be treated as confirmed resource removal. Capacity and outstanding ownership MUST remain occupied until remote lifecycle evidence establishes termination. Template-defined disposable volumes MUST have delete-on-termination behavior; independent persistent resources are outside this launch contract.

#### Scenario: Termination was requested but the instance is still present
- **WHEN** AWS accepts termination and later reports a nonterminal state
- **THEN** the controller keeps the resource outstanding and retries reconciliation
- **AND** it does not admit a replacement into that occupied slot

#### Scenario: Cleanup is denied
- **WHEN** AWS refuses cleanup or dependent-resource disappearance is not established
- **THEN** the deployment reports an unresolved cleanup failure
- **AND** it does not report that no charged resources remain

### Requirement: Interruption does not authorize fallback or job success
The lifecycle MUST tolerate Spot loss without an interruption notice. It MUST NOT fall back to On-Demand or manufacture a CI result; the only permitted fallback is the configured ordered pool list, whose types MUST meet the type rule of "Every placement candidate pins its launch prerequisites". A later launch MUST require fresh runnable demand and normal admission checks.

#### Scenario: Abrupt Spot loss
- **WHEN** an owned instance disappears while work was running and no notice was received
- **THEN** recovery reconciles the instance's terminal state
- **AND** Forgejo retains the job result and retry decision

#### Scenario: Spot capacity is unavailable
- **WHEN** the approved Spot request cannot obtain capacity in the selected pool
- **THEN** the controller may try the next configured pool within the same admission
- **AND** it does not launch an On-Demand instance, an unconfigured placement or a second instance
- **AND** if every pool fails it reports the failure with a free slot rather than a success

### Requirement: Every placement candidate pins its launch prerequisites

Placement MUST come only from the configured ordered placement pools: the ordered
availability-zone candidate list, multiplied by the optional ordered instance-type list
when one is configured. Every configured type MUST have the same vCPU count as the launch
template's type and at least its memory, and MUST support the architecture of the template
image. With several template versions, this applies to each of them.

#### Scenario: Malformed instance-type list
- **WHEN** the configured type list is empty, repeats a type, names a malformed type, or exceeds the supported number of types
- **THEN** the configuration is refused with a stable reason
- **AND** no launch plan is built from a partial list

#### Scenario: Configured type has more memory
- **WHEN** a configured type has the vCPU count of the launch template's type, more memory and the architecture of the template image
- **THEN** the operator prerequisite check accepts it

#### Scenario: Configured type breaks the type rule
- **WHEN** a configured type has another vCPU count than the launch template's type, or less memory, or does not support the architecture of the template image
- **THEN** the operator prerequisite check reports drift before the list is enabled
- **AND** it names the value that is wrong

### Requirement: Placement order is type-major

Placement MUST be an ordered list of configured pools, each combining one configured
availability-zone candidate with one configured instance type. The order MUST be
type-major: every candidate of the first type, then every candidate of the next, and
the order MUST be treated as the priority. The types MUST keep their configured order,
except for the one move of "A clearly cheaper type goes first".

#### Scenario: The first type is exhausted in every zone
- **WHEN** every zone of the first type is definitely rejected for insufficient instance capacity
- **THEN** the same admission attempts the first configured candidate of the next type once, in order
- **AND** the worker's operation, reservation and slot are preserved

### Requirement: Batch spread stays inside the first eligible type

When an instance-type list is configured, a batch MUST spread its workers across the first
eligible type's zones and MUST NOT spread them across types: a later type MUST be reached
only by a definite capacity rejection, never by batch spread. When no list is configured,
each candidate's type is its own template version's type and the batch MAY rotate across
the whole eligible candidate list, preserving the original behaviour.

#### Scenario: Preferred-type evidence expires before a worker starts
- **WHEN** an instance-type list is configured and no pool of the preferred type has fresh price evidence for the next worker
- **THEN** that worker is not started on a later type
- **AND** the batch stops with the stable stale-price reason and the already launched workers stay in place

#### Scenario: No instance-type list is configured
- **WHEN** no instance-type list is configured and two candidates' template versions pin different types
- **THEN** a batch rotates across every eligible candidate as it did before the list existed
- **AND** a capacity rejection still walks the configured candidate order

#### Scenario: A batch larger than one zone count
- **WHEN** the admitted batch is larger than the number of eligible pools of the first configured type
- **THEN** the extra workers start on that type's zones again in rotation
- **AND** no worker starts on a later type without a definite capacity rejection

### Requirement: Absence is proven per identifier

The controller MUST establish absence one identifier at a time. When the
provider reports that any identifier in a by-ID set is unknown, the controller
MUST re-read each identifier on its own and MUST record absence only for an
identifier whose own read reports it unknown. A provider read failure MUST
refuse the reconcile without settling an operation, releasing a slot or
releasing a commitment.

#### Scenario: Mixed missing and live batch

- **WHEN** one by-ID batch read is rejected because one identifier is unknown and
  another identifier in the same batch is still running
- **THEN** only the identifiers proven absent are treated as absent
- **AND** the live operation stays nonterminal and keeps its slot

#### Scenario: Live identifier without ownership tags

- **WHEN** a by-ID read resolves a still-live instance whose ownership tags are
  missing
- **THEN** the operation is reconciled to its live state
- **AND** an ownership discrepancy is reported instead of a clean result

#### Scenario: Provider read failure

- **WHEN** reading one identifier fails for a reason other than the provider
  reporting it unknown
- **THEN** the reconcile refuses as uncertain
- **AND** no operation is settled and no slot or commitment is released

#### Scenario: Genuinely aged-out identifier

- **WHEN** a single identifier is proven absent and the retained-visibility
  window has elapsed
- **THEN** the operation keeps the existing conservative settlement and
  visibility policy
- **AND** its slot is released only by that policy

### Requirement: Frozen intent carries its deployment scope
Every nonterminal operation MUST be bound to the deployment in its frozen request's `ci-burst:deployment` tag. `apply` MUST refuse with `SCOPE_CHANGED` before resuming or expiring an operation whose recorded deployment is non-null and differs from the configured one, with no `RunInstances` call and no change to the request, hash, token or tags. `plan` MUST do the same without an AWS call. A row without a readable tag MUST be unbound. Terminal rows MUST NOT refuse a new deployment.

#### Scenario: Deployment name changes while an intent is outstanding
- **WHEN** a nonterminal operation's frozen request names deployment A and the configuration now names deployment B
- **THEN** `apply` refuses with `SCOPE_CHANGED` and `owned_state_discrepancy`
- **AND** no `RunInstances` request is sent
- **AND** the operation stays in its recorded state with the same request, hash and client token

#### Scenario: The refusal names the mismatch safely
- **WHEN** `apply` or `plan` refuses because of a deployment-scope change
- **THEN** the report names the recorded deployment and the operation
- **AND** it does not print the frozen launch payload, its tags or a secret

#### Scenario: Same deployment resumes idempotently
- **WHEN** the configured deployment equals the deployment in the frozen request
- **THEN** `apply` resumes the same request and client token
- **AND** it records one operation row and sends one retry

#### Scenario: A drained ledger is reused with its history retained
- **WHEN** every row in the ledger is terminal or failed and the configured deployment differs from the rows' recorded deployment
- **THEN** `apply` launches normally under the new deployment
- **AND** the old rows keep their state, request, hash and reservation

### Requirement: Batch headroom is reported per planned launch
`budget.remaining_after` MUST report the allowance left after the planned batch: `allowance - committed - launch_count * per_launch_reservation`. It MUST subtract the reported `launch_count`, including zero, and MUST NOT change `affordable`, `launch_count` or admission. The value is planned headroom, not proof of completed launches.

#### Scenario: Zero workers planned
- **WHEN** admission plans no worker because the allowance cannot fund one
- **THEN** `remaining_after` equals `remaining`
- **AND** no reservation is subtracted

#### Scenario: One worker planned
- **WHEN** admission plans one worker
- **THEN** `remaining_after` subtracts one per-launch reservation

#### Scenario: Several workers planned
- **WHEN** admission plans several workers within the allowance
- **THEN** `remaining_after` subtracts one reservation per planned worker

#### Scenario: The allowance caps the batch
- **WHEN** the allowance admits fewer workers than the demand
- **THEN** `remaining_after` subtracts only the admitted count
- **AND** admission still launches exactly that count

### Requirement: Inventory responses are parsed or refused

An inventory response that cannot be parsed as a complete result MUST be refused as uncertain and MUST NOT be reported as a complete empty inventory. The response MUST contain a `Reservations` list; every reservation MUST be a mapping with an `Instances` list; every instance entry MUST be a mapping carrying a non-empty string `InstanceId`. An empty `Reservations` list MUST remain a valid, complete empty inventory.

#### Scenario: Malformed inventory
- **WHEN** `DescribeInstances` returns a response that is missing a `Reservations` list, contains a malformed reservation or entry, or names an entry without an `InstanceId`
- **THEN** the read is refused with `AWS_INVENTORY_INCOMPLETE` as an uncertain outcome
- **AND** no operation is settled and no replacement launch is admitted

#### Scenario: Genuinely empty inventory
- **WHEN** `DescribeInstances` returns an empty `Reservations` list
- **THEN** the inventory is a complete empty result
- **AND** the controller applies its normal absent-instance retention rules

### Requirement: One-job process status is preserved through cleanup
The bootstrap MUST capture the exit status of the one-job runner process that ends the job attempt before its unconditional cleanup, emit exactly one bounded marker naming that status, and exit with it, so the console exit marker reports the real process status. A poll that finds no task and leaves the claim window open is not a job attempt and MUST NOT emit that marker.

#### Scenario: Process outcomes are distinguishable
- **WHEN** the one-job process ends
- **THEN** a completed process (status 0), a failure (any other status) and a timeout (124 or 137) MUST be distinguishable

#### Scenario: Cleanup runs on every path
- **WHEN** the bootstrap exits on any path, before or after registration: a setup step failed, the one-job process completed, failed or timed out, the claim window passed, or a Spot interruption notice stopped the claim loop
- **THEN** token cleanup, registration-file removal, sync and shutdown MUST run

#### Scenario: The one-job process completes
- **WHEN** the runner process exits 0
- **THEN** the bootstrap emits one completed marker with status 0 and exits 0
- **AND** the console exit marker reports the same status

#### Scenario: The one-job process fails
- **WHEN** the runner process exits with a nonzero status that is not a timeout
- **THEN** the bootstrap emits one failed marker with that status and exits with it
- **AND** token cleanup, registration-file removal, sync and shutdown still run

#### Scenario: The one-job process times out
- **WHEN** the job `timeout` ends the runner process with 124 or 137
- **THEN** the bootstrap emits one timeout marker with that status and exits with it
- **AND** token cleanup, registration-file removal, sync and shutdown still run

#### Scenario: An empty poll is not a job attempt
- **WHEN** a poll is recognised as empty and the claim window is still open
- **THEN** the bootstrap emits no `bootstrap one-job` marker for that poll
- **AND** the status of that poll is not reported as the worker's exit status

#### Scenario: The claim window passes without a task
- **WHEN** the claim window passes without a task
- **THEN** token cleanup, registration-file removal, sync and shutdown still run
- **AND** no `bootstrap one-job` marker is emitted, because no job attempt happened

#### Scenario: The registration file cannot be removed after a claim timeout
- **WHEN** the claim window passes without a task and the removal of the registration file fails
- **THEN** the bootstrap prints a warning and no `bootstrap one-job` marker
- **AND** the bootstrap exits with status 0
- **AND** token cleanup, sync and shutdown still run

### Requirement: No poll starts after a Spot interruption notice
When the bootstrap reads a Spot interruption notice, it MUST record the notice where the job account cannot change it, after it prints the interruption marker and before it signals the runner. It MUST check that record before each poll and MUST NOT start a poll once it exists. That ending is not a job attempt and MUST NOT print a step marker or a `bootstrap one-job` marker. A claim timeout that is due first ends the worker instead, with its marker.

#### Scenario: The notice arrives while an empty poll runs
- **WHEN** the notice is recorded during a poll that ends empty
- **THEN** no further poll starts and the bootstrap exits with status 0
- **AND** the cleanup and the shutdown run

### Requirement: A Spot notice first signals only the runner process
After the interruption marker, the bootstrap MUST send `SIGTERM` to the one-job runner process that the poll started, and to no other process. It MUST select it by its account, its exact program path, its mode and its parent. While no such process exists, it MUST look again until the notice window of 120 seconds ends, and MUST NOT signal any process.

#### Scenario: The path of the job contains the name of the runner
- **WHEN** the notice arrives while a job runs in a work directory whose path contains the name of the runner
- **THEN** the runner process gets `SIGTERM`, and the job's processes and the wrappers of the poll do not

#### Scenario: The runner starts after the notice
- **WHEN** no runner process exists at the notice and one starts inside the window
- **THEN** that runner gets the signal

### Requirement: Leftover processes of the job cannot hold back the result
When the signalled runner still runs 5 seconds after the signal, the bootstrap MUST send `SIGKILL` to every other process of the job account, and MUST do so again each second until the runner ended or the watch ends. It MUST read the account of a process directly before it signals it. It MUST NOT signal the runner, process 1, its own process or a process of another account.

#### Scenario: A process left the process group of its step
- **WHEN** the runner waits for a process that holds the output of a step
- **THEN** that process is ended and the runner can report the result

#### Scenario: The runner ends in time
- **WHEN** the runner ends in the first 5 seconds after the signal
- **THEN** no other process is signalled

### Requirement: The console shows if the signalled runner ended
After a delivered signal the bootstrap MUST print exactly one marker, `bootstrap spot-runner outcome=ended` or `bootstrap spot-runner outcome=running`, and MUST NOT watch the runner after the notice window. The marker MUST NOT state a job result. The exit trap MUST let the watcher print it before the shutdown.

#### Scenario: The runner ends at once
- **WHEN** the runner ends and the bootstrap exits before the next check of the watcher
- **THEN** the console shows `outcome=ended` before the shutdown

#### Scenario: The runner does not end
- **WHEN** the runner still runs near the end of the window
- **THEN** the console shows `outcome=running` and the watcher ends

### Requirement: The job timeout ends before the instance lifetime
The bootstrap MUST end a job at a fixed uptime that is earlier than the lifetime shutdown. The time between them MUST cover the kill delay, the one-job marker and the cleanup.

#### Scenario: A job reaches the timeout
- **WHEN** a job still runs at the fixed uptime
- **THEN** the job timeout ends the one-job process and the bootstrap prints its timeout marker
- **AND** the cleanup runs before the lifetime shutdown

### Requirement: Only root reaches the metadata service
Before the first poll, the bootstrap MUST reject traffic to the instance metadata addresses from every account except root, on IPv4 and, when the kernel has IPv6, on IPv6. When a rule cannot be set, the bootstrap MUST exit before the first poll.

#### Scenario: A process of another account requests metadata
- **WHEN** a process with a non-root uid connects to an instance metadata address
- **THEN** the connection is rejected

#### Scenario: A firewall rule fails
- **WHEN** a rule cannot be set
- **THEN** the worker runs no job, cleans up and shuts down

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

### Requirement: A worker polls for a task within a bounded claim window
After the runner registers, the bootstrap MUST NOT block while it waits for a task. It MUST poll by running the one-job mode without its wait option, pausing a fixed poll interval of 10 seconds between polls. The window and the interval MUST be single literals in the published bootstrap, not configuration or controller input.

#### Scenario: A job arrives within the window
- **WHEN** a poll receives a task before the claim deadline
- **THEN** the runner executes that one job under the existing job timeout
- **AND** the bootstrap starts no further poll
- **AND** the end of the job ends the worker as before

### Requirement: No poll starts once the claim deadline has passed
The claim deadline is the moment 300 seconds after registration returns, or 60 seconds before the job timeout if that is earlier. It has passed when the current time is at or after that moment, or when the clock or the uptime cannot be read. The bootstrap MUST check it after each empty poll and again after each pause. The bootstrap MUST NOT start a poll when it has passed. When it has passed at either check, the claim window has passed without a task and the bootstrap MUST end the worker.

#### Scenario: Every poll is empty until the deadline
- **WHEN** every poll is empty
- **THEN** the bootstrap pauses the poll interval between polls
- **AND** at the first check that finds the claim deadline passed, it starts no further poll and ends the worker

#### Scenario: A poll ends empty less than one interval before the deadline
- **WHEN** a poll ends empty 295 seconds after registration returned
- **THEN** the bootstrap pauses the poll interval
- **AND** at the check after the pause the claim deadline has passed, so the bootstrap starts no poll and ends the worker

#### Scenario: A poll ends empty at or after the deadline
- **WHEN** a poll ends empty 300 seconds or more after registration returned
- **THEN** the bootstrap neither pauses nor starts a further poll
- **AND** it ends the worker

### Requirement: A received job is not bounded by the claim window
The bootstrap MUST check the claim deadline only between polls, because a running poll may hold a job. A job that a poll receives MUST stay bounded by the existing job timeout and the instance lifetime. The claim deadline and the capture bound MUST NOT stop, signal or block the one-job process. The capture bound limits what the bootstrap reads, not what the runner writes.

#### Scenario: The deadline passes during a poll
- **WHEN** the claim deadline passes while a poll is running
- **THEN** the deadline does not interrupt that poll
- **AND** if the poll was empty, no further poll starts and the bootstrap ends the worker
- **AND** if the poll received a task, the job timeout and the instance lifetime bound the job
- **AND** if the poll has not returned, the worker waits for it, and the job timeout and the instance lifetime end it

#### Scenario: A job outlives the window
- **WHEN** a task was received before the claim deadline and the job is still running after it
- **THEN** the job is neither stopped nor shortened by the claim deadline

#### Scenario: A claimed job writes more output than the capture bound
- **WHEN** the one-job process of a claimed job writes more output than the capture bound
- **THEN** the bound does not stop, signal or block that process
- **AND** the poll is a finished attempt, because an oversized capture is not an empty poll

### Requirement: An empty poll is recognised by its status and message
The bootstrap MUST treat a poll as empty, and keep the claim window open, only when the one-job process exited with the documented no-task exit status and its captured output contains the documented no-task message as a complete line. A complete line is the documented message followed by one line feed, with no other byte on that line. Those values are the pinned runner version's, recorded in the worker setup guide.

#### Scenario: The documented empty result
- **WHEN** a poll exits with the documented no-task status, its capture holds the documented message as a complete line, and no process that the job account owns still exists
- **THEN** the bootstrap treats the poll as empty
- **AND** it starts the next poll only if the claim deadline has not passed after the empty poll and has not passed after the pause

### Requirement: The documented no-task status is from 2 to 123
The documented no-task status MUST be from 2 to 123, because the runner process of a claimed job can also end with 0, 1, 124 or a status of 128 or more. The bootstrap MUST NOT treat a poll as empty when its exit status is outside that range.

#### Scenario: A status outside the range
- **WHEN** a poll's capture holds the documented message and its exit status is outside 2 to 123
- **THEN** the poll is a finished attempt
- **AND** the bootstrap starts no further poll

### Requirement: The capture is closed to the job account and read after the poll ends
The capture MUST be bounded to a fixed number of bytes. The job account MUST NOT be able to open the capture by its path. The bootstrap MUST read the capture only after the one-job process has exited. The bootstrap MUST treat the poll as a finished attempt when a process that the job account owns still exists at that time.

#### Scenario: The job account cannot open the capture
- **WHEN** a process that the job account owns opens the capture by its path
- **THEN** the open is refused

#### Scenario: Job output imitates the empty result
- **WHEN** a claimed job writes the documented message by a route that the job account can use, including a path and a stream, and the one-job process ends with a status other than the documented no-task status
- **THEN** the bootstrap does not read that text as an empty poll
- **AND** the claim loop ends after that attempt

#### Scenario: A job process outlives the poll
- **WHEN** the one-job process exits with the documented no-task status, its capture holds the documented message, and a process that the job account owns still exists
- **THEN** the poll is a finished attempt
- **AND** the bootstrap starts no further poll

### Requirement: A job step cannot trace the runner of its poll
Before the first poll, the bootstrap MUST limit ptrace to a process's descendants, and it MUST keep a stricter limit that is already set. When the bootstrap cannot confirm the limit, it MUST print a warning and MUST NOT start a second poll.

#### Scenario: The image allows tracing any process of the same account
- **WHEN** the kernel's ptrace scope is 0 when the bootstrap starts
- **THEN** the bootstrap raises it to 1 before the first poll
- **AND** a job step cannot attach to the runner or open its memory for writing

#### Scenario: The limit cannot be confirmed
- **WHEN** the bootstrap cannot set or read a ptrace scope from 1 to 3
- **THEN** it prints a warning that matches no exporter error rule
- **AND** an empty first poll ends the worker as a claim timeout

### Requirement: Runner output reaches the console while a poll runs
The capture MUST NOT replace the console. The bootstrap MUST keep sending the output of the one-job process to the console while the process runs. The bootstrap MAY omit the documented no-task line of an empty poll from the console.

#### Scenario: Runner output reaches the console while a poll runs
- **WHEN** a poll receives a task and the one-job process writes output
- **THEN** that output reaches the console while the process runs
- **AND** it does not wait for the poll to end

### Requirement: Every other poll outcome ends the claim loop
Every poll outcome that is not an empty poll MUST end the claim loop as a finished attempt. That includes a completed or failed job, the documented message with another status, the documented status with another message, a capture that is oversized, unreadable or missing, a signal, a timeout, a poll that leaves a process of the job account running and any unrecognised outcome. An unrecognised outcome MUST NOT be a reason to poll again.

#### Scenario: The status or the message alone
- **WHEN** a poll exits with the documented no-task status but another message, or prints the documented message with another status
- **THEN** the poll is a finished attempt
- **AND** the bootstrap starts no further poll

#### Scenario: A request for a task fails
- **WHEN** the runner's request for a task fails, for example by a network error or a timeout, and the pinned runner therefore ends with the documented no-task status and message after an error-level log line
- **THEN** the poll matches the empty-poll signature and the bootstrap treats it as empty
- **AND** the worker still ends at the first deadline check after a poll or a pause that ends past the claim deadline
- **AND** the error-level line may reach the console, so the claim timeout can carry that runner error

#### Scenario: A poll fails for another reason
- **WHEN** a poll fails with an unrecognised status, for example because the server does not accept the registration
- **THEN** the bootstrap ends the claim loop and emits one failed marker with that status
- **AND** token cleanup, registration-file removal, sync and shutdown still run
- **AND** the bootstrap does not poll again

#### Scenario: The capture cannot be trusted
- **WHEN** the capture cannot be created, is larger than its bound or cannot be read
- **THEN** the poll is a finished attempt
- **AND** the bootstrap starts no further poll

### Requirement: A claim timeout is reported by one fixed marker
When the claim window passes without a task, the bootstrap MUST print exactly one `STEP claim-timeout` marker. It MUST NOT print the `job` step marker or a `bootstrap one-job` marker for that ending, because no job attempt happened. The marker line MUST carry no text except the uptime. It MUST leave through the existing exit path with status 0, so the console exit marker reports `bootstrap exiting rc=0`. It MUST NOT print the marker on any other path.

#### Scenario: The claim window passes
- **WHEN** the claim window passes without a task
- **THEN** the bootstrap prints one `STEP claim-timeout` marker
- **AND** it prints neither the `job` step marker nor a `bootstrap one-job` marker
- **AND** the bootstrap exits with status 0, so the console exit marker reports `bootstrap exiting rc=0`

#### Scenario: A job attempt ends the worker
- **WHEN** a poll ends as a finished attempt, whether the job completed, failed or timed out
- **THEN** the bootstrap prints no `STEP claim-timeout` marker

#### Scenario: A claim timeout does not read as a failure
- **WHEN** the claim window passes after only empty polls in which the runner logged no error-level line
- **THEN** the claim loop writes no console line that the exporter's failure rules classify as a failure kind

### Requirement: A worker whose registration is gone ends its job
The bootstrap MUST read the live output of the poll. When the runner reports an unregistered runner for 30 seconds with no gap of more than 10 seconds, the bootstrap MUST print `bootstrap registration-gone: ending the job`, MUST start no further poll and MUST send `SIGTERM` to the one-job runner process. After 10 more seconds it MUST send `SIGKILL` to the processes of the job account that are left. It MUST NOT signal a process of another account.

#### Scenario: The job is cancelled
- **WHEN** the server deletes the registration and the runner repeats a `ReportLog` or `ReportState` error `unauthenticated: unregistered runner` for 30 seconds
- **THEN** the bootstrap prints the marker line once and sends `SIGTERM` to the runner and to no other process
- **AND** the bootstrap starts no further poll, also when the ended poll reads as empty

#### Scenario: The runner does not end after the first signal
- **WHEN** the runner still runs 10 seconds after `SIGTERM`
- **THEN** it and the other processes of the job account get `SIGKILL`

#### Scenario: A short burst or a different error
- **WHEN** the output holds one such line, a burst shorter than 30 seconds, bursts separated by a gap of more than 10 seconds or a different error
- **THEN** the bootstrap prints no marker line and signals no process

### Requirement: The prune state read is bounded
The registration prune MUST read its state file without blocking and without following a link. A link, a file that is not regular and a file above 16 MiB MUST count as an unusable state: every clock starts again.

#### Scenario: A link at the path
- **WHEN** the state file path holds a link
- **THEN** the prune reports `state_reset` and does not use the content of the link target

### Requirement: The prune state is strict JSON
The registration prune MUST decode its state as UTF-8 JSON without the constants `NaN`, `Infinity` or `-Infinity` and without repeated object members. Each entry MUST have a canonical positive integer registration-id key and a non-negative integer `first_seen`. Any other content MUST count as an unusable state: every clock starts again.

#### Scenario: An entry has a negative age or a non-canonical key
- **WHEN** the state file holds a negative `first_seen`, a non-canonical id key such as `01` or `+1`, or a repeated JSON member
- **THEN** the prune reports `state_reset` and starts every clock again instead of deleting a registration early

#### Scenario: A nonstandard JSON constant
- **WHEN** the state file holds `NaN`, `Infinity` or `-Infinity`
- **THEN** the prune reports `state_reset` and starts every clock again

### Requirement: Workers register the configured labels
The repository bootstrap MUST hold a placeholder in place of the runner labels. The documented publish command MUST replace it with the items of `worker.labels`, unchanged, in their order and joined with commas. A bootstrap whose placeholder was not replaced MUST exit before the registration. The prerequisite check MUST report drift when the labels in the pinned user data differ from that value, also when only the order differs.

#### Scenario: The labels were not filled in
- **WHEN** a worker starts with user data that still holds the label placeholder
- **THEN** it registers no runner and shuts down

#### Scenario: The template carries other labels
- **WHEN** the pinned template version registers labels that differ from `worker.labels`
- **THEN** the prerequisite check reports `template_bootstrap_drift`

#### Scenario: The list equals the labels of a running deployment
- **WHEN** an operator fills in the same labels in the same order as in the published version
- **THEN** the user data is byte-identical and no new template version is necessary

### Requirement: A batch leaves out a pool that was rejected for capacity
After a definite capacity rejection, later workers of the same `apply` pass MUST NOT send a request to that pool. The controller MUST NOT persist this: a later pass MUST evaluate the pool again. No other outcome removes a pool.

#### Scenario: A later worker of the batch
- **WHEN** a pool rejects the first worker for capacity and another pool accepts it
- **THEN** the later workers of the batch are placed without a request to the rejected pool

#### Scenario: The next pass
- **WHEN** a later `apply` pass admits a worker
- **THEN** the previously rejected pool is tried in its normal order

#### Scenario: The remaining pools are exhausted
- **WHEN** every remaining pool rejects a later worker for capacity
- **THEN** the batch stops with `capacity_exhausted` and the started workers stay in place

### Requirement: Values filled into the bootstrap are limited
The configuration loader MUST accept `forgejo.base_url` only as `https`, a host, an optional port and an optional path of letters, digits and `._~-` segments, without a trailing slash. It MUST refuse a URL and comma-joined `worker.labels` above 256 bytes together. The bootstrap filled with values at that limit MUST fit in 16384 bytes.

#### Scenario: An ordinary URL
- **WHEN** the URL has a host name, a port and a sub-path
- **THEN** the configuration loads

#### Scenario: A character outside the set
- **WHEN** the URL has a character that its part does not take
- **THEN** the loader refuses the configuration and names `forgejo.base_url`

#### Scenario: The values are too long
- **WHEN** the URL and the joined labels are longer than 256 bytes together
- **THEN** the loader refuses the configuration and names the limit

### Requirement: The registration prune uses its own token source
Configuration MUST accept exactly one of `registration_cleanup.token_env` or `registration_cleanup.token_file`, resolved and loaded as the queue token is. The loader MUST refuse when both sections configure the same resolved token file. An `--apply` run MUST refuse with `CONFIG_INVALID` before any request or write when both configured sources yield the same non-empty token value.

#### Scenario: Both sections name the same token file
- **WHEN** `[forgejo].token_file` and `[registration_cleanup].token_file` resolve to the same path
- **THEN** configuration loading refuses with `CONFIG_INVALID`

#### Scenario: Distinct token files hold the same value
- **WHEN** `--apply` runs and the queue and prune token sources yield the same non-empty token value
- **THEN** the run refuses before listing or writing and the refusal does not contain the token

### Requirement: Worker labels accept digest-pinned Docker images
The configuration loader MUST accept `worker.labels` items of 1 to 200 characters from letters, digits and `._:/@-` that start with a letter or digit, and MUST still refuse whitespace, commas and shell metacharacters. It MUST keep the 256-byte combined bound on `forgejo.base_url` and the comma-joined labels. The observer MUST send the substring before the first `:` as the bare label filter and match a job's bare `runs_on` names against it.

#### Scenario: Digest-pinned Docker label loads
- **WHEN** `worker.labels` holds `docker-build:docker://registry.example/library/node:24-trixie@sha256:` followed by 64 hex digits and the combined byte bound fits
- **THEN** the configuration loads with that exact label

#### Scenario: Bare filter and runs_on match
- **WHEN** a configured worker label is `docker-build:docker://example.invalid/image:tag` and a waiting job has `runs_on` `["docker-build"]`
- **THEN** the observer sends `labels=docker-build` and counts the job as demand

#### Scenario: Shell metacharacters remain refused
- **WHEN** a label contains whitespace, `,`, `;`, `$`, backticks or quotes
- **THEN** the loader refuses the configuration with `CONFIG_INVALID`

### Requirement: A clearly cheaper type goes first
With `aws.prefer_cheaper_by_percent` above `0`, the cheapest listed type whose price is at most `100` minus the value percent of the reference price MUST move to the front with all its pools. The price of a type is the lowest price of its eligible pools. The reference is the first configured type that has one. Ties keep the configured order.

#### Scenario: Exactly the percentage cheaper
- **WHEN** the value is `5` and a later type is exactly 5% cheaper than the reference
- **THEN** that type goes first and the decision names the move

#### Scenario: Less than the percentage cheaper
- **WHEN** the value is `5` and a later type is 4% cheaper
- **THEN** the configured order stays

#### Scenario: A type has no usable price
- **WHEN** the first type has no eligible pool
- **THEN** the next type with a price is the reference

#### Scenario: The moved type is rejected for capacity
- **WHEN** every pool of the moved type is rejected for capacity
- **THEN** the admission continues with the first type in the configured order

### Requirement: The price preference is optional and visible
`aws.prefer_cheaper_by_percent` MUST be a whole number in `0..99` with default `0`, which keeps the configured order. The decision MUST name both types and both prices when a type moved, and only then. The move MUST NOT change the price cap or the reservation.

#### Scenario: One type only
- **WHEN** the value is above `0` without at least two configured types
- **THEN** the configuration is refused with `CONFIG_INVALID`

#### Scenario: No move
- **WHEN** no type qualifies
- **THEN** the decision carries no field for a move
