## MODIFIED Requirements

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
