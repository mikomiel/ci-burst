## ADDED Requirements

### Requirement: A marker starts its console line
The command MUST accept a marker only at the start of a console line or directly after the cloud-init prefix. Only a line feed MUST end a line. Other text MAY stand before the timestamp of that prefix, unless it contains `|`. The command MUST classify a failure anywhere in a line.

#### Scenario: A marker after the cloud-init prefix
- **WHEN** a line is `[   10.7] cloud-init[400]: STEP register`
- **THEN** the command records the registration step

#### Scenario: Marker text later in a line
- **WHEN** a line has marker text after other text or after the frame `  | `
- **THEN** the command records no marker from that line

#### Scenario: Marker text after another control character
- **WHEN** a framed line has marker text after a carriage return or a Unicode line separator
- **THEN** the command records no marker from that line

#### Scenario: A failure in a framed line
- **WHEN** a line has the frame `  | ` and then a known failure text
- **THEN** the command records the failure kind
