## ADDED Requirements

### Requirement: The queue wait record read is bounded
The controller MUST read `queue-seen.json` without blocking and without following a link. A link, a file that is not regular and a file above 16 MiB MUST count as an unreadable file.

#### Scenario: A FIFO at the path
- **WHEN** `plan` runs with the queue wait on and a FIFO is at the path
- **THEN** the read does not block and the result reports `queue_seen_reset`
