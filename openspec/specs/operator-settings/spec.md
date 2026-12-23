# operator-settings Specification

## Purpose

Defines how an operator previews and applies a change of one of four settings, so that a bad, stale or partial change never reaches the deployment TOML.

## Requirements

### Requirement: A settings change is validated before it exists
`settings` MUST change only `controller.max_instances`, `controller.min_queue_wait_seconds`, `budget.allowance` and `aws.max_spot_price`. It MUST write no file of the deployment and need no credential, network or state directory. It MUST write each value again in the format of the product, and MUST pass the new text through the loader, which owns every limit. Every byte except the values MUST stay. It MUST refuse a value that is not on one plain line of its own.

#### Scenario: Comments and strings hold the same text
- **WHEN** a comment or a multi-line string holds the same assignment as the setting
- **THEN** only the setting changes

#### Scenario: A value is out of its range
- **WHEN** the loader refuses the new text
- **THEN** the command exits 2 and prints no new text

### Requirement: The preview states the effect
The preview MUST show each old and new value, the old and new worst-case hourly rate, the command that restores the old values, and when a change applies: with the next pass, normally after about a minute and up to about six minutes while a pass runs.

#### Scenario: One value changes
- **WHEN** the operator previews fewer workers
- **THEN** the preview shows both values, both rates and the restore command

### Requirement: A raise and a stale command are refused
The command MUST refuse a change that raises the allowance or the worst-case hourly rate unless `--allow-raise` is given, and MUST still show its effect. It MUST refuse when a setting differs from the value that `--expect` names.

#### Scenario: A raise without the flag
- **WHEN** a change raises the worst-case hourly rate and the flag is absent
- **THEN** the command shows the preview with `RAISE_REFUSED`, prints no new text and exits 2

#### Scenario: Another change came first
- **WHEN** the file does not hold the expected value
- **THEN** the command refuses and prints the current value

### Requirement: The host script replaces the file whole or not at all
The host script MUST write only with `--apply`. It MUST then take the lock of `worker_image.py` without waiting, confirm that the path still names the locked file and record its checksum before it renders. It MUST take the preview and the new text from one run, check the checksum again and rename a file with the same owner and mode. A refusal or a failure MUST show the output of the run on standard error and leave the file.

#### Scenario: An image build runs
- **WHEN** another command holds the lock
- **THEN** the script says that an image command can hold it, names the stop procedure and changes nothing

#### Scenario: The file changes during the run
- **WHEN** the checksum differs before the rename
- **THEN** the script changes nothing and exits 2

#### Scenario: The container fails
- **WHEN** the run fails or its text is incomplete
- **THEN** the file keeps its bytes and no temporary file remains
