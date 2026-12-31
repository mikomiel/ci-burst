# Spec Delta

## MODIFIED Requirements

### Requirement: Closed content of a history record
A record MUST hold only the time, `controller.max_instances`, `controller.min_queue_wait_seconds`, `budget.allowance`, `aws.max_spot_price`, `aws.launch_template_version`, `aws.instance_types`, `aws.prefer_cheaper_by_percent` when above `0`, `aws.watch_instance_types` and `aws.watch_saving_percent` when a watch list is set, and one digest of all other settings. A zone's own template version MUST be part of that digest.

#### Scenario: Another setting changed
- **WHEN** a setting that the record does not name changes
- **THEN** the appended record differs only in its time and digest
- **AND** it holds no address or repository name

#### Scenario: The top-level template version moves
- **WHEN** `aws.launch_template_version` changes and zone candidates follow it
- **THEN** the digest does not change

## ADDED Requirements

### Requirement: Watched types are optional and no launch candidates
`aws.watch_instance_types` MUST list at most eight unique type names, none of `aws.instance_types`, and MUST need a non-empty `aws.instance_types`. `aws.watch_saving_percent` MUST be `1..99`, default `5`, and MUST need a watch list. A watched type MUST NOT be a candidate of a new launch.

#### Scenario: A listed type is watched
- **WHEN** a name is in both lists
- **THEN** the configuration is refused with `CONFIG_INVALID`

### Requirement: The price of a watched type is published
With a watch list, each `export` run MUST read the prices once and publish each listed and watched price per zone. It MUST publish `1` for a watched type whose lowest price is at most `100` minus the percentage of the lowest listed price, else `0`, and nothing unless every listed type has a price. A missing or stale price MUST give no sample. Without a watch list it MUST make no price request.

#### Scenario: Exactly the percentage cheaper
- **WHEN** the value is `5` and a watched type is exactly 5% cheaper
- **THEN** its series is `1`

#### Scenario: Less than the percentage cheaper
- **WHEN** the value is `5` and a watched type is 4% cheaper
- **THEN** its series is `0`

#### Scenario: The price read fails
- **WHEN** the provider refuses the price read
- **THEN** the run notes `spot_prices_omitted` and keeps every other series
