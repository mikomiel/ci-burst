## MODIFIED Requirements

### Requirement: Export refuses an unsafe output path
`export` MUST refuse with `OUTPUT_REFUSED` and exit code 2 when an output option names a directory, the configuration file, the ledger, or the `-wal`, `-shm`, `-journal` or `.lock` file of the ledger. It MUST name the option, and MUST refuse before it reads the ledger or the provider or writes a file. It MUST also refuse with the same code and timing when two output options name the same file. In that case it MUST name both options. A symbolic or hard link counts as the file it leads to.

#### Scenario: An option names the ledger
- **WHEN** `--metrics-file`, `--events-file` or `--state-file` names the ledger or a link to it
- **THEN** the command refuses and the ledger keeps its bytes

#### Scenario: An option names another file beside the ledger
- **WHEN** the output paths are distinct and an output option names a file in the directory of the ledger that is not one of its files
- **THEN** the command accepts it

#### Scenario: Metrics would replace the record
- **WHEN** `--metrics-file` and `--state-file` name the same file
- **THEN** the command names both options and leaves the record unchanged

#### Scenario: The operator corrects the paths
- **WHEN** the operator retries with three distinct safe output paths
- **THEN** the command accepts the paths
