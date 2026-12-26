## ADDED Requirements

### Requirement: Values filled into the bootstrap are limited
The configuration loader MUST accept `forgejo.base_url` only as `https`, a host, an optional port and an optional path of letters, digits and `._~-` segments, without a trailing slash. It MUST refuse a URL and comma-joined `worker.labels` above 256 bytes together. The bootstrap filled with values at that limit MUST fit in 16384 bytes.

#### Scenario: An ordinary URL
- **WHEN** the URL has a host name, a port and a sub-path
- **THEN** the configuration loads

#### Scenario: A character outside the set
- **WHEN** the URL has a character that its part does not take
- **THEN** the loader refuses the configuration and names `forgejo.base_url`

#### Scenario: The values are too long
- **WHEN** the URL and the joined labels are longer than 256 bytes together
- **THEN** the loader refuses the configuration and names the limit
