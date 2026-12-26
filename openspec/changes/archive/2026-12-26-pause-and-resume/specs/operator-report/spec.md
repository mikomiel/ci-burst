## MODIFIED Requirements

### Requirement: A report from local files only
`report` MUST read only the deployment TOML, the ledger, the directory of `export` beside the ledger and the pause file. It MUST NOT call a provider or the queue, need a credential, or change any of these files. It MUST work when all of them are on a read-only mount. It MUST refuse more than 100,000 launches in the reported 30 days, and the size of the history that it reads and of its output MUST be bounded.

#### Scenario: No network and no credential
- **WHEN** the command runs with no network, no token and no cloud profile
- **THEN** it reports and exits 0

#### Scenario: The state directory is read-only
- **WHEN** the command cannot write the state directory
- **THEN** it reports and exits 0

## ADDED Requirements

### Requirement: The report does not write into the pause directory
`report --output` MUST refuse a path in the pause directory, before it writes anything.

#### Scenario: The output path is the pause file
- **WHEN** `--output` names a path in the pause directory
- **THEN** the command refuses and the pause file does not change

### Requirement: The report shows a pause
While a pause is in force, the report MUST give its reason and end, and the page MUST warn at the top. The reason MUST be escaped. An unreadable pause state MUST give a warning and MUST NOT make the report refuse.

#### Scenario: A pause is in force
- **WHEN** the page is made during a pause
- **THEN** it shows that new workers are paused, the reason and the end in UTC

#### Scenario: The state cannot be read
- **WHEN** the pause file is damaged
- **THEN** the page warns that new workers are paused because the state is unreadable
