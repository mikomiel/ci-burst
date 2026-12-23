# Spec Delta

## ADDED Requirements

### Requirement: Refresh is one repeatable command
The refresh command MUST prune the old images, build the warm image, run the operator's canary command on a new machine started from that image and promote the version, in this order. It MUST NOT move the pin before the canary passed. The canary MUST run as the job account with the shared cache environment and MUST NOT register a runner.

#### Scenario: The canary passes
- **WHEN** the canary command succeeds on the new image
- **THEN** the pin moves with its record for the rollback
- **AND** the image that was pinned before stays

#### Scenario: The canary fails
- **WHEN** the canary command fails, or the run is interrupted before it passed
- **THEN** the command deletes the new image, terminates the machine, changes no file and exits non-zero

#### Scenario: The configuration is a copy
- **WHEN** the controller's own configuration goes back to the version before the pin while the build runs
- **THEN** the image of that version still exists, because no older image is deleted after the build started

#### Scenario: An old snapshot stays
- **WHEN** the clean-up of old images leaves a snapshot
- **THEN** the refresh continues, and the command names the snapshot and exits non-zero

### Requirement: Unchanged inputs make no new image
A warm image MUST carry a digest of the archive digest, the extraction option, the warm commands, the gate command and the recipe. The digest MUST NOT include the archive URL. Refresh MUST launch nothing and change nothing when the pinned image carries the digest of the current inputs, unless the operator names a base image or a volume size.

#### Scenario: Nothing changed
- **WHEN** refresh runs again with the same inputs and another presigned URL
- **THEN** it exits with 0 and launches no machine

#### Scenario: A lockfile changed
- **WHEN** the archive digest or a command differs
- **THEN** refresh builds a new image

## MODIFIED Requirements

### Requirement: Rollout stays the operator's existing flow
Except for the refresh command, which runs its own canary command, rollout of a warm image MUST remain the operator flow that `deploy/runner/image/README.md` describes: create the image, create a new launch-template version, move the deployment configuration's `launch_template_version` to it, and run the toolchain check on a launched worker. A canary before that move MUST be documented as an operator obligation, and neither the controller nor the promote command may be described as enforcing it.

#### Scenario: A warm image is rolled out
- **WHEN** an operator has created a warm image
- **THEN** the controller does not use it until the operator publishes a launch-template version and moves the configured version to it
- **AND** the documentation tells the operator to run a canary before that move

#### Scenario: No canary evidence exists
- **WHEN** an operator moves the configured version without a canary
- **THEN** the controller launches from it anyway, because it does not check for canary evidence
