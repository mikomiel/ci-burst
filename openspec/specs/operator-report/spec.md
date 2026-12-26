# operator-report Specification

## Purpose

Defines the read-only report and page: what they show, where each value comes from, and why the page cannot act.

## Requirements

### Requirement: A report from local files only
`report` MUST read only the deployment TOML, the ledger, the directory of `export` beside the ledger and the pause file. It MUST NOT call a provider or the queue, need a credential, or change any of these files. It MUST work when all of them are on a read-only mount. It MUST refuse more than 100,000 launches in the reported 30 days, and the size of the history that it reads and of its output MUST be bounded.

#### Scenario: No network and no credential
- **WHEN** the command runs with no network, no token and no cloud profile
- **THEN** it reports and exits 0

#### Scenario: The state directory is read-only
- **WHEN** the command cannot write the state directory
- **THEN** it reports and exits 0

### Requirement: Missing data is stated and unreadable data refuses
The report MUST state that a ledger, a history or an export record is missing. A configuration or a ledger that cannot be read MUST refuse with exit code 2.

#### Scenario: There is no ledger
- **WHEN** the configured database does not exist
- **THEN** the report says so, shows no cost and creates no file

#### Scenario: A writer crashed and left its journal
- **WHEN** the ledger needs a rollback
- **THEN** the command refuses with `STATE_UNREADABLE` and changes no file

### Requirement: The age of the data is visible
The report MUST state when it was made and the number of workers in use out of the limit. It MUST warn when the last export or the last fleet snapshot is more than 15 minutes older than the report. The page MUST tell the reader how to see that the page itself is old.

#### Scenario: The export stopped
- **WHEN** the export record was last saved two hours ago
- **THEN** the page shows a warning with that age

### Requirement: The report shows when workers were in use
The report MUST give the largest number of workers in use at the same time for each of the last 96 quarters of an hour in UTC, the current one included, from the start and end times in the ledger. A row that ended without an instance MUST NOT count. The page MUST draw these values, the workers of each day and the estimated cost of each day as charts without a script, and MUST mark the limit in the first chart as the current one.

#### Scenario: One worker replaces another
- **WHEN** a worker starts at the moment at which another one ends
- **THEN** the quarter of an hour shows one worker and not two

#### Scenario: A worker ends on the boundary
- **WHEN** a worker ends at the first moment of a quarter of an hour
- **THEN** it does not count in that quarter

#### Scenario: A time in the ledger is after the report
- **WHEN** the clock stepped back and the start of a worker in use is later than the time of the report
- **THEN** the worker counts in the current quarter of an hour

### Requirement: Every cost is an estimate from the ledger
The report MUST take costs only from the ledger and price them by the rule of the budget window. It MUST label them as estimates that are not the AWS bill. It MUST count as unsettled only an ended or failed row that has an instance and no settled cost.

#### Scenario: A launch failed without an instance
- **WHEN** a failed row has no instance
- **THEN** it adds no cost, no worker and no unsettled row

### Requirement: The history is untrusted input
The report MUST show a history record only when each of its values validates, and MUST count the other lines. It MUST show at most 40 changes, newest first, and say when the history cannot be read or does not hold the current settings. For a setting that a record does not name, it MUST say only that it changed.

#### Scenario: A value holds a shell command
- **WHEN** a record is valid JSON and a value is `4; <command>`
- **THEN** the line is counted as damaged and its value is not shown in the page or the JSON

### Requirement: A restore command holds no text from the history
A command that the report prints from the history MUST hold only values that the parser and formatter of `settings` wrote again, and MUST name the value that it expects to replace. The report MUST print one only for a change that is still in force.

#### Scenario: A later change replaced the value
- **WHEN** a later change of the same setting exists, or the new value of a change is not the current value
- **THEN** the report prints no command for that change

### Requirement: A page that cannot act
The page MUST be one HTML file with no script, no form and no external resource, and with a content security policy that allows only inline style. It MUST escape every value. It MUST show the whole stop procedure of the container guide and not the timer command alone.

#### Scenario: A value holds markup
- **WHEN** a text value holds a script tag
- **THEN** the page shows it as text

### Requirement: The output file is replaced whole or not at all
With `--output`, the command MUST write a temporary file in the same directory and rename it, with mode 0644. It MUST refuse a link, a target that is not a regular file, a missing directory, the configuration file and any path in the directory of the ledger or of `export`. A refusal or a failure MUST leave the old file.

#### Scenario: The ledger cannot be read
- **WHEN** the command refuses
- **THEN** the old page stays as it was and no temporary file remains

#### Scenario: The target is an input
- **WHEN** `--output` names the ledger or the deployment TOML
- **THEN** the command refuses with `OUTPUT_REFUSED` and the file keeps its bytes

#### Scenario: The target is a link
- **WHEN** `--output` names a symbolic link
- **THEN** the command refuses with `OUTPUT_REFUSED` and does not change the link or its target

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
