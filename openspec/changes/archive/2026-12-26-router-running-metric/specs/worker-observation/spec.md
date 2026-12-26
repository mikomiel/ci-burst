## ADDED Requirements

### Requirement: The state of the configured router is published
When the configuration names a router instance, `export` MUST read its state once per run and publish 1 for `running` and 0 for every other state or an id that the provider does not know. When the read fails or its answer is not valid, the command MUST publish no value, report `router_state_omitted` and keep the run and all other series. Without the setting, it MUST NOT make this read. The instance id MUST NOT be in a series, an event, the result or the report.

#### Scenario: The router runs
- **WHEN** the provider reports the state `running`
- **THEN** the textfile gives 1

#### Scenario: The router is stopped or gone
- **WHEN** the provider reports another state or does not know the id
- **THEN** the textfile gives 0

#### Scenario: The read fails
- **WHEN** the provider refuses the read, does not answer or gives an answer that is not valid
- **THEN** the textfile has no router series and keeps the other series
- **AND** the result notes `router_state_omitted`

#### Scenario: No router is configured
- **WHEN** the setting is absent
- **THEN** the command makes no router read and publishes no router series
- **AND** the configuration history gets no new record because of the new setting

#### Scenario: The router read is slow
- **WHEN** the router read uses all the time of the first console reads
- **THEN** the run publishes its result and leaves those consoles for a later run
