## ADDED Requirements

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
