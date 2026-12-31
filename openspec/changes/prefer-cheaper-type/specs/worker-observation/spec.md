# Spec Delta

## MODIFIED Requirements

### Requirement: Closed content of a history record
A record MUST hold only the time, `controller.max_instances`, `controller.min_queue_wait_seconds`, `budget.allowance`, `aws.max_spot_price`, `aws.launch_template_version`, `aws.instance_types`, `aws.prefer_cheaper_by_percent` when it is above `0`, and one digest of all other settings. A zone candidate's own template version MUST be part of that digest.

#### Scenario: Another setting changed
- **WHEN** a setting that the record does not name changes
- **THEN** the appended record differs only in its time and digest
- **AND** it holds no address or repository name

#### Scenario: The top-level template version moves
- **WHEN** `aws.launch_template_version` changes and zone candidates follow it
- **THEN** the digest does not change
