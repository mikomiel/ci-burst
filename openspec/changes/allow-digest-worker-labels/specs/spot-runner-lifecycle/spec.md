## ADDED Requirements

### Requirement: Worker labels accept digest-pinned Docker images
The configuration loader MUST accept `worker.labels` items of 1 to 200 characters from letters, digits and `._:/@-` that start with a letter or digit, and MUST still refuse whitespace, commas and shell metacharacters. It MUST keep the 256-byte combined bound on `forgejo.base_url` and the comma-joined labels. The observer MUST send the substring before the first `:` as the bare label filter and match a job's bare `runs_on` names against it.

#### Scenario: Digest-pinned Docker label loads
- **WHEN** `worker.labels` holds `docker-build:docker://docker.io/library/node:24-trixie@sha256:` followed by 64 hex digits and the combined byte bound fits
- **THEN** the configuration loads with that exact label

#### Scenario: Bare filter and runs_on match
- **WHEN** a configured worker label is `docker-build:docker://example.invalid/image:tag` and a waiting job has `runs_on` `["docker-build"]`
- **THEN** the observer sends `labels=docker-build` and counts the job as demand

#### Scenario: Shell metacharacters remain refused
- **WHEN** a label contains whitespace, `,`, `;`, `$`, backticks or quotes
- **THEN** the loader refuses the configuration with `CONFIG_INVALID`
