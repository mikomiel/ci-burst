# Spec Delta

## MODIFIED Requirements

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

## ADDED Requirements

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
