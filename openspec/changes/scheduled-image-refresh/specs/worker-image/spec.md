## ADDED Requirements

### Requirement: Refresh reads its inputs from a data file
With an inputs file option, refresh MUST take its `WARM_*` inputs and `WARM_CANARY_COMMAND` only from that JSON object. The key set MUST be closed and each value MUST be a string. It MUST refuse, before any cloud request, a missing or invalid file, another key, a repeated key, a value that is not a string, and an archive URL with a query string or user information. It MUST NOT run a command of the file on the host.

#### Scenario: A presigned URL
- **WHEN** the archive URL has a query string
- **THEN** refresh refuses, prints no URL and makes no cloud request

#### Scenario: An unknown key
- **WHEN** the file holds a key outside the set
- **THEN** refresh refuses and names the key without its value

### Requirement: Refresh can check without a change
Refresh MUST offer a check that reports the inputs digest and whether the pinned image carries it, and that changes no image, builder, launch-template version or pin. When the image does not match, the check MUST also make every refusal that refresh makes before its first change, a builder of another run at work included.

#### Scenario: A builder is at work
- **WHEN** the image does not match and another builder is at work
- **THEN** the check fails and names the builder

### Requirement: An optional schedule refreshes the image
ci-burst MUST ship an optional timer, service and host program, not enabled by default, that run refresh on the host of the controller with the script and recipe that the controller image carries. The container MUST get the image-build credential and MUST NOT get the scaling credential, the Forgejo token or the ledger directory. Two scheduled runs MUST NOT run at the same time. Documentation MUST describe setup and how to turn the schedule off, and the manual refresh MUST keep working.

#### Scenario: Equal inputs
- **WHEN** the pinned image carries the current digest
- **THEN** the run starts no machine and records `current`

#### Scenario: Changed inputs
- **WHEN** the digest differs and no hold or limit applies
- **THEN** a tested image is built and the live pin names it, without a manual step

#### Scenario: No inputs file was ever delivered
- **WHEN** the timer is enabled and no check ever completed
- **THEN** the run records `no_inputs`, exits with 0 and no alert condition is true

#### Scenario: The file disappears
- **WHEN** a delivered file is removed after a completed check
- **THEN** the run records `failed`

### Requirement: The schedule publishes only a tested image onto an unmoved pin
The run MUST hold the lock on the live file while it decides and prunes, and MUST NOT hold it during the build. The run MUST build from a copy of the deployment configuration. After the canary passed, it MUST lock the live file, check that the lock holds the file of that name, and check that the live pin equals the pin at the start. It MUST check the promotion on a copy of the current live file before it publishes. Else it MUST leave the live file unchanged and record `failed`.

#### Scenario: A setting changed during the build
- **WHEN** the operator changed another setting and the pin did not move
- **THEN** the live file keeps that setting and gets the new pin

#### Scenario: The pin moved or the lock stays busy
- **WHEN** the live pin differs from the pin at the start, or the lock is not free in time
- **THEN** nothing is changed

#### Scenario: The canary fails
- **WHEN** the canary command fails
- **THEN** the live pin is unchanged and the metrics show `failed` and no match

### Requirement: The host writes the live file itself
For a promotion and a rollback the host MUST make the new file from the live bytes, change only the pin and its record, and rename it into place. It MUST refuse a pin that is not one plain line. It MUST NOT publish a file that the container wrote. From the build copy it MUST take only the version, a positive integer in a regular file of at most 1 MiB, without following a link or blocking.

#### Scenario: The copy has other changes
- **WHEN** the container changed another key of its copy
- **THEN** the live file gets only the new pin and its record

#### Scenario: The build copy cannot be used
- **WHEN** the build copy is a link, a FIFO or too large, or its pin is not a positive integer
- **THEN** the run records `failed` and the live file is unchanged

### Requirement: Scheduled builds are limited
The schedule MUST leave a minimum time, by default 6 hours, between builds and MUST start at most 2 builds while the inputs digest stays the same. After a passed check it MUST record the attempt before refresh starts, and the attempt MUST count however it ends. A state file that cannot be read MUST stop the run before a build. Deleting the state file MUST reset the limits and the hold.

#### Scenario: A run is killed
- **WHEN** a run is killed after it recorded its attempt
- **THEN** the attempt counts

#### Scenario: Two builds failed
- **WHEN** two builds for one digest did not end in a promotion
- **THEN** no further build starts until the inputs change or the operator deletes the state file

### Requirement: An operator rollback holds
When the current digest is the last one that the schedule promoted and the pin no longer names an image with it, the run MUST record `held` and MUST build nothing until the inputs change or the operator deletes the state file.

#### Scenario: After a rollback
- **WHEN** the operator rolls back the last scheduled promotion and the inputs do not change
- **THEN** the run starts no machine

#### Scenario: Inputs return to an earlier value
- **WHEN** the schedule promoted A, then B, and the inputs are A again
- **THEN** the run is not held

### Requirement: The schedule can be monitored
Every run that holds the schedule lock MUST write a state file and one Prometheus textfile, also on failure. They MUST give the time of the last completed check, a result from the set `current`, `promoted`, `held`, `waiting`, `no_inputs`, `failed` and `unfinished`, whether the pinned image matches, since when it does not match, and the builds for the digest. A failed check MUST NOT advance the check time. Documentation MUST give example alerts for a long mismatch and for a missing check.

#### Scenario: The check fails
- **WHEN** the credential or the cloud API does not work
- **THEN** the textfile shows `failed` with the earlier check time

### Requirement: The schedule has its own limited identity
The scheduled refresh MUST use a separate identity with the example image policy, which the operator creates; ci-burst MUST NOT create it. The policy MUST limit the tag keys of a launch and of tagging on creation to the three tag keys of a builder. Documentation MUST state that the policy does not limit the instance type or count.

#### Scenario: A controller tag on a launch
- **WHEN** a launch with this identity also carries an ownership tag of the controller
- **THEN** the example policy does not allow the request

## MODIFIED Requirements

### Requirement: A person builds an image with one command
A build command that a person runs MUST launch one tagged builder without an instance profile. It MUST create an image only when the console shows the ready marker, the gate result and, for the warm layer, the source digest, each as a whole line after an optional kernel or cloud-init prefix. It MUST add a launch-template version and MUST NOT change the version that workers use. The controller MUST NOT run it. No timer runs it, except the optional scheduled refresh that the operator enables.

#### Scenario: The builder passes
- **WHEN** the console shows every expected line
- **THEN** the command creates a tagged image and a version that copies the pinned version with that image
- **AND** the version that the deployment pins is unchanged

#### Scenario: The console is incomplete
- **WHEN** the marker is present without the gate result or with another source digest
- **THEN** the command creates no image and exits non-zero

#### Scenario: A line carries the cloud-init prefix
- **WHEN** the marker line starts with `cloud-init[671]: `
- **THEN** the command accepts it

### Requirement: A failed build leaves nothing behind
At most one build, promote or prune MUST run at a time for one deployment configuration on one host, except during a scheduled build. A build that fails or is interrupted MUST terminate its builder and remove its unfinished image. A run MUST terminate only its own builders and the leftovers of its deployment. A builder that is stopping, stopped or older than 14400 seconds is a leftover, and a build MUST terminate it before its launch.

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

#### Scenario: A manual prune during a scheduled build
- **WHEN** a person prunes while the image of a scheduled build is pending or not yet pinned
- **THEN** that image stays

### Requirement: Old images are pruned by an explicit rule
The prune command MUST keep the images of the versions that the deployment configuration pins or the person names, of the version before the last promotion, the newest N available images, and each image that is still being created. It MUST delete the other images with the ownership tag of the deployment and their snapshots, only with an explicit apply option, and MUST report each snapshot that remains. It MUST refuse when it cannot resolve a pinned version to an image.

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

#### Scenario: An image is being created
- **WHEN** an image of the deployment is pending
- **THEN** it is kept, and a later prune can delete it

### Requirement: Image rights belong to a person
The shipped example policy for image work MUST limit every write to resources with the ownership tag or to one named launch template, MUST deny an instance profile on a builder, and MUST NOT allow a change of the default template version. The controller and worker identities MUST NOT get these rights.

#### Scenario: A resource of another owner
- **WHEN** the person asks to terminate, image or delete a resource without the ownership tag
- **THEN** the example policy does not allow the request

### Requirement: Refresh is one repeatable command
The refresh command MUST prune the old images unless an option keeps them, build the warm image, run the operator's canary command on a new machine started from that image and promote the version, in this order. It MUST NOT move the pin before the canary passed. The canary MUST run as the job account with the shared cache environment and MUST NOT register a runner.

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
