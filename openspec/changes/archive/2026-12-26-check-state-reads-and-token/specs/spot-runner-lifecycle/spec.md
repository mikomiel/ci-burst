## ADDED Requirements

### Requirement: The prune state read is bounded
The registration prune MUST read its state file without blocking and without following a link. A link, a file that is not regular and a file above 16 MiB MUST count as an unusable state: every clock starts again.

#### Scenario: A link at the path
- **WHEN** the state file path holds a link
- **THEN** the prune reports `state_reset` and does not use the content of the link target
