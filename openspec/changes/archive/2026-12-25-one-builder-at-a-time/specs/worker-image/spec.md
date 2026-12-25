## ADDED Requirements

### Requirement: A builder at work stops a second build
A builder is at work when it is pending or running and younger than 14400 seconds, the longest lifetime that the warm recipe accepts. While another builder is at work, a build MUST refuse before its launch, and a refresh that has to build MUST refuse before it deletes an image. Each MUST name the builder and change nothing. Of two runs that launch at the same time, the later one, or with equal launch times the one with the larger instance ID, MUST end only its own builder and fail.

#### Scenario: Another builder is at work
- **WHEN** a build, or a refresh that has to build, starts and a builder of the deployment is pending or running and younger than 14400 seconds
- **THEN** the command names it and exits non-zero, with no launch, no termination and no deleted image

#### Scenario: Two runs launch at the same time
- **WHEN** after its launch a run finds another builder at work that launched earlier, or at the same time with a smaller instance ID
- **THEN** it terminates only its own builder and fails

## MODIFIED Requirements

### Requirement: A failed build leaves nothing behind
At most one build, promote or prune MUST run at a time for one deployment configuration on one host. A build that fails or is interrupted MUST terminate its builder and remove its unfinished image. A run MUST terminate only its own builders and the leftovers of its deployment. A builder that is stopping, stopped or older than 14400 seconds is a leftover, and a build MUST terminate it before its launch.

#### Scenario: A step fails
- **WHEN** any step after the launch fails
- **THEN** the command terminates the builder, publishes no version and exits non-zero

#### Scenario: An earlier run was killed
- **WHEN** a build starts and a builder of the deployment is stopping, stopped or older than 14400 seconds
- **THEN** the command terminates it before it launches a new one

#### Scenario: A run ends beside another builder
- **WHEN** a run ends, with or without success, and a builder that it did not launch exists
- **THEN** it terminates only its own builder

#### Scenario: A second run starts
- **WHEN** a build, promote or prune starts while another one holds the lock
- **THEN** it refuses before any cloud request
