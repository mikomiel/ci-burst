# Spec Delta

## ADDED Requirements

### Requirement: Promotion changes only the image
The promote command MUST refuse unless the image is the only difference between the template data of the pinned and the named version, and is available with the ownership tag of the deployment. It MUST name other fields without their values. It MUST change only the top-level pin in the local configuration, in one atomic step that keeps mode, owner and all other bytes. It MUST refuse when a zone has its own pin.

#### Scenario: Only the image differs
- **WHEN** the named version has another available image of the deployment and no other difference
- **THEN** the pin moves, the previous version is recorded and the command to go back is printed

#### Scenario: Another field differs
- **WHEN** the user data or any other field differs
- **THEN** the command names the field, prints no value and changes no file

#### Scenario: A zone has its own pin
- **WHEN** a zone candidate sets its own version
- **THEN** the command refuses and changes no file

### Requirement: A promotion can be undone without the cloud
The rollback MUST move the pin back only from the version that the last promotion set to the version that it recorded. It MUST make no cloud request and need no canary.

#### Scenario: The cloud API does not answer
- **WHEN** a person or agent runs the printed command while AWS requests fail
- **THEN** the pin moves back to the previous version

#### Scenario: The pin moved after the promotion
- **WHEN** the current pin or the named version is not the recorded one
- **THEN** the command refuses and changes no file

#### Scenario: A promotion is interrupted
- **WHEN** a promotion ends after it wrote its record and before the pin moved
- **THEN** the previous promotion can still be undone and prune still keeps its image

## MODIFIED Requirements

### Requirement: Rollout stays the operator's existing flow
Rollout of a warm image MUST remain the operator flow that `deploy/runner/image/README.md` describes: create the image, create a new launch-template version, move the deployment configuration's `launch_template_version` to it, and run the toolchain check on a launched worker. A canary before that move MUST be documented as an operator obligation, and neither the controller nor the promote command may be described as enforcing it.

#### Scenario: A warm image is rolled out
- **WHEN** an operator has created a warm image
- **THEN** the controller does not use it until the operator publishes a launch-template version and moves the configured version to it
- **AND** the documentation tells the operator to run a canary before that move

#### Scenario: No canary evidence exists
- **WHEN** an operator moves the configured version without a canary
- **THEN** the controller launches from it anyway, because it does not check for canary evidence

### Requirement: A failed build leaves nothing behind
At most one build, promote or prune MUST run at a time for one deployment configuration on one host. A build that fails or is interrupted MUST terminate its builder and remove its unfinished image. A build MUST start from nothing: it MUST first terminate every builder that an earlier run left.

#### Scenario: A step fails
- **WHEN** any step after the launch fails
- **THEN** the command terminates the builder, publishes no version and exits non-zero

#### Scenario: An earlier run was killed
- **WHEN** a builder of the deployment still runs when a build starts
- **THEN** the command terminates it before it launches a new one

#### Scenario: A second run starts
- **WHEN** a build, promote or prune starts while another one holds the lock
- **THEN** it refuses before any cloud request

### Requirement: Old images are pruned by an explicit rule
The prune command MUST keep the images of the versions that the deployment configuration pins or the person names, of the version before the last promotion, and the newest N available images. It MUST delete the other images with the ownership tag of the deployment and their snapshots, only with an explicit apply option, and MUST report each snapshot that remains. It MUST refuse when it cannot resolve a pinned version to an image.

#### Scenario: A dry run
- **WHEN** the command runs without the apply option
- **THEN** it lists what it keeps and what it would delete, and deletes nothing

#### Scenario: A zone pins its own version
- **WHEN** a zone candidate pins an older version
- **THEN** the image of that version is kept

#### Scenario: A promotion can still be undone
- **WHEN** the last promotion recorded a previous version
- **THEN** the image of that version is kept

#### Scenario: A pin is unknown
- **WHEN** the configuration is unreadable or a pinned version does not exist
- **THEN** the command exits non-zero and deletes nothing
