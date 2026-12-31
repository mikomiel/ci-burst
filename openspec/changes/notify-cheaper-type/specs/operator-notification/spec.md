# Spec Delta

## ADDED Requirements

### Requirement: Export reports a cheaper watched type
`export` MUST report `cheaper_type` as active while at least one watched type is cheaper than every listed type by the set percentage, and inactive while none is. Without a watch list, or without a price of every listed type, the state MUST be unknown. The start message MUST name the types that are cheaper in that run. Delivery MUST follow the rules of the other events.

#### Scenario: A watched type stays cheaper
- **WHEN** two runs in a row see a cheaper watched type
- **THEN** each channel gets one message, which names the type

#### Scenario: The prices are not known
- **WHEN** the price read fails after a delivered start
- **THEN** no message is sent and the saved state stays

## MODIFIED Requirements

### Requirement: A message holds no identifying detail beyond the deployment name
A message MUST hold only fixed sentences, the deployment name and the names of cheaper watched instance types. It MUST NOT hold an amount, repository name, address or identifier. An address or token MUST NOT appear in an output of ci-burst.

#### Scenario: The budget is used up
- **WHEN** the message for `budget_used_up` is sent
- **THEN** it holds the deployment name and the sentence, and no amount
