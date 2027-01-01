# worker-image Specification

## Purpose

Let an operator add a warm package cache to the worker image without a cloud
credential in the build and without consumer-specific code in ci-burst.

## Requirements

### Requirement: Optional warm-cache layer
ci-burst MUST provide an optional script that adds a warm-cache layer to the worker image. The layer MUST be generic: the consumer MUST supply the source archive URL, its sha256, the warm commands and optionally an offline gate command, and no consumer-specific command MUST live in ci-burst. The script MUST NOT create an image and MUST NOT hold or require a cloud credential. An operator who does not run it MUST keep the unchanged cold base image.

#### Scenario: A consumer supplies its own commands
- **WHEN** an operator runs the script with an archive URL, its sha256 and warm commands
- **THEN** the script runs those commands and no command from ci-burst's own source
- **AND** the script makes no cloud API call

#### Scenario: A required input is missing
- **WHEN** the sha256 is absent or the warm commands are empty
- **THEN** the script refuses before it runs any consumer command
- **AND** it prints no ready marker

#### Scenario: The layer is not used
- **WHEN** the operator never runs the script
- **THEN** the base image and its cold start are unchanged

### Requirement: Source archive is verified
The script MUST fetch the source archive and compare its bytes with the supplied sha256 before it extracts or runs anything from it. A mismatch MUST stop the script without a ready marker. The script MUST extract the archive into a directory outside the job account's home.

#### Scenario: The archive matches its digest
- **WHEN** the fetched bytes match the supplied sha256
- **THEN** the script extracts them and continues

#### Scenario: The archive does not match its digest
- **WHEN** the fetched bytes differ from the supplied sha256
- **THEN** the script exits non-zero before any warm command runs
- **AND** it prints no ready marker

### Requirement: Warm commands run as the job account with the shared cache environment
The script MUST run the warm commands, and the offline gate when one is supplied, as the job account with an empty inherited environment, the job's umask, and the shared cache environment. The cache variables MUST resolve under the job account's `cache` directory.

#### Scenario: Commands run unprivileged and clean
- **WHEN** the script runs a warm command
- **THEN** the command runs as the job account, not as root
- **AND** it receives only the named variables, including every variable of the shared cache environment

#### Scenario: A job reads what the warm step wrote
- **WHEN** a job later runs on a worker launched from the warm image
- **THEN** it runs with the same cache variables as the warm commands
- **AND** it finds the warm content at the paths those variables name

### Requirement: Failure produces no image
The script MUST print its ready marker only after the warm commands, the offline gate when supplied, and the clean-up have all succeeded. A failure at any step MUST end the script with a non-zero status and without the ready marker. A failed build MUST NOT be offered for image creation.

#### Scenario: A warm command fails
- **WHEN** a warm command exits non-zero
- **THEN** the script exits non-zero without the ready marker

#### Scenario: The offline gate fails
- **WHEN** the offline gate command exits non-zero
- **THEN** the script exits non-zero without the ready marker

#### Scenario: Everything passes
- **WHEN** every step succeeds
- **THEN** the script prints the ready marker once, as its last output
- **AND** it prints the source digest beside the marker

### Requirement: The builder is time-bounded and survives to image creation
The script MUST arm a lifetime timer that powers the builder off before it runs any consumer command. After a successful build it MUST print the ready marker and keep the builder running for a bounded snapshot window, still bounded by the lifetime timer. After a failed build it MUST hold briefly for the console and then power the builder off. Documentation MUST require terminate-on-shutdown and delete-on-termination storage for the builder.

#### Scenario: The build succeeds
- **WHEN** every step has passed and the ready marker is printed
- **THEN** the builder stays running for the snapshot window and is not powered off by the script's own exit path
- **AND** the lifetime timer still powers it off if the operator never creates the image

#### Scenario: The build fails
- **WHEN** any step fails
- **THEN** the script prints no ready marker, holds briefly for the console and then powers the builder off

#### Scenario: The builder outlives its work
- **WHEN** a step hangs past the builder lifetime
- **THEN** the timer powers the builder off

### Requirement: Only the script prints the ready marker
The script MUST send the stdout and stderr of every warm command and of the offline gate to a log file and MUST NOT write them to its own output. On failure the script MAY print a tail of that log, and MUST prefix every printed line with a fixed frame so that no consumer line can begin with the ready marker. Only the script itself MUST print the ready marker, and only on the success path.

#### Scenario: A failing command prints the marker
- **WHEN** a warm command or the offline gate prints the ready marker text and exits non-zero
- **THEN** the script exits non-zero
- **AND** no line of its output begins with the ready marker

#### Scenario: A passing command prints the marker
- **WHEN** a successful warm command prints the ready marker text
- **THEN** that text does not appear unframed in the script's output
- **AND** the script's own marker is the only unframed one

#### Scenario: A failure shows its cause
- **WHEN** a warm command fails
- **THEN** the script prints a framed tail of the command's log so the operator can read the cause

### Requirement: The image carries no consumer source or registration
Before the ready marker the script MUST remove the extracted source, the runner registration file and every entry in the job account's home other than `cache`, and MUST clean cloud-init state including its logs. A clean-up failure MUST prevent the ready marker.

#### Scenario: Clean-up completes
- **WHEN** the script reaches the ready marker
- **THEN** no extracted source, no runner registration file and no entry in the job account's home other than `cache` remain

#### Scenario: Clean-up fails
- **WHEN** a clean-up step fails
- **THEN** the script exits non-zero without the ready marker

### Requirement: The cache environment has one definition
The job-account cache environment MUST be defined once in a shared file. The warm layer and the image build MUST use that definition. The published bootstrap's cache assignments MUST equal it in every name and value, and a repository test MUST fail when any copy differs or lacks a name.

#### Scenario: A copy diverges
- **WHEN** `bootstrap.sh` or `provision.sh` sets a cache variable to a value that differs from the shared file
- **THEN** the repository test fails and names the variable

#### Scenario: A variable is dropped
- **WHEN** a copy omits a variable that the shared file defines
- **THEN** the repository test fails and names the variable

#### Scenario: A path leaves the cache directory
- **WHEN** a shared value resolves outside the job account's `cache` directory
- **THEN** the repository test fails, because the clean-up would delete it

### Requirement: Warm images are traceable and documented honestly
Documentation MUST state that the image is tagged with the source digest and that a lockfile change is the reason to rebuild. It MUST state that a stale content-addressed package or download cache (uv, npm, pip, browser downloads) costs only time, because the job resolves its own lockfile against it.

#### Scenario: A lockfile changes
- **WHEN** a lockfile that the warm commands read changes
- **THEN** the documentation directs the operator to rebuild the layer
- **AND** a job on the older warm image still resolves its own lockfile through its package cache, only more slowly

### Requirement: Cache validity beyond package caches is the consumer's
Documentation MUST NOT extend the stale-cache claim to any other cache a consumer places under `cache/`, such as a validation or result cache. The consumer MUST key such a cache on its source, lockfiles, toolchain and environment, and ci-burst does not guarantee its validity.

#### Scenario: A consumer warms a result cache
- **WHEN** a consumer's warm commands fill a cache that is not content-addressed
- **THEN** the documentation states that the consumer owns that cache's validity
- **AND** it makes no claim that a stale entry is harmless

### Requirement: Rollout stays the operator's existing flow
Except for the refresh command, which runs its own canary command, rollout of a warm image MUST remain the operator flow that `deploy/runner/image/README.md` describes: create the image, create a new launch-template version, move the deployment configuration's `launch_template_version` to it, and run the toolchain check on a launched worker. A canary before that move MUST be documented as an operator obligation, and neither the controller nor the promote command may be described as enforcing it.

#### Scenario: A warm image is rolled out
- **WHEN** an operator has created a warm image
- **THEN** the controller does not use it until the operator publishes a launch-template version and moves the configured version to it
- **AND** the documentation tells the operator to run a canary before that move

#### Scenario: No canary evidence exists
- **WHEN** an operator moves the configured version without a canary
- **THEN** the controller launches from it anyway, because it does not check for canary evidence

### Requirement: Instance-type selection guidance
Documentation MUST state that the newest generation of the same shape belongs first in `aws.instance_types` and an older type after it as capacity fallback, and that the choice is verified with per-type job duration and cost per job. The documented examples MUST list the newest generation first.

#### Scenario: An operator orders the types
- **WHEN** an operator reads the deployment guide
- **THEN** the guide states the ordering rule and the measurement that checks it
- **AND** the guide reconciles the rule with its earlier advice to keep the template's type first
- **AND** its example lists the newest generation first

### Requirement: End-to-end runbook
One owner document MUST give an end-to-end runbook from source archive and sha256 to a pinned launch-template version, covering hosting the archive at a credential-free URL, the build command, the canary, the pin and the removal of old images. It MUST give copy-paste commands with comments and placeholders only, and MUST state that a presigned URL is short-lived and never logged or committed.

#### Scenario: An operator follows the runbook
- **WHEN** an operator follows the runbook with their own values
- **THEN** every step has a command or an instruction and every identifier is a placeholder
- **AND** the runbook names the console lines that the build command requires

#### Scenario: The archive URL is sensitive
- **WHEN** the runbook hosts the archive behind a presigned URL
- **THEN** it states that the URL expires soon and is never logged or committed

### Requirement: Generic warm-command examples
Documentation MUST give generic warm-command examples, each with an offline gate counterpart, for uv or Python projects, npm, pip, Playwright browsers and a monorepo check runner that has a prime mode and an offline mode. Every cache path in an example MUST lie under the shared cache directory. The Playwright example MUST state that the job environment is the bootstrap's, so a consumer sets `PLAYWRIGHT_BROWSERS_PATH` in its own workflow. Examples MUST NOT name a consumer.

#### Scenario: Example paths stay in the shared cache
- **WHEN** a documented example sets a cache variable or path
- **THEN** the value lies under the shared cache directory
- **AND** a repository test fails when it does not

#### Scenario: A browser cache is warmed
- **WHEN** the Playwright example installs browsers into a cache path
- **THEN** the documentation states that the job's workflow must set the same browsers path, because the bootstrap does not

### Requirement: The archive prefix is an explicit input
`warm-cache.sh` MUST accept one optional input `WARM_SRC_STRIP_COMPONENTS` with the value 0 or 1, default 0, and MUST pass it to the extraction. Any other value MUST end the script before any consumer command runs and without the ready marker. The value MUST come from the environment, never from the archive.

#### Scenario: A forge archive with one top-level directory
- **WHEN** `WARM_SRC_STRIP_COMPONENTS` is 1
- **THEN** the extraction removes the one leading path component
- **AND** the warm commands run from the extracted source root

#### Scenario: The input is absent
- **WHEN** `WARM_SRC_STRIP_COMPONENTS` is unset
- **THEN** the extraction keeps every path component

#### Scenario: The input is invalid
- **WHEN** `WARM_SRC_STRIP_COMPONENTS` is 2, negative or not an integer
- **THEN** the script exits non-zero before any consumer command
- **AND** it prints no ready marker

### Requirement: Warm commands cannot reach the metadata service
Before the fetch and before any consumer command, `warm-cache.sh` MUST reject the instance metadata addresses for every account except root, on IPv4 and, when the kernel has IPv6, on IPv6. It MUST check that each rule is in place. A rule that is not in place MUST end the build without the ready marker.

#### Scenario: A non-root account asks for the user data
- **WHEN** a process of any account except root connects to a metadata address
- **THEN** the firewall rejects the connection

#### Scenario: A rule is not in place
- **WHEN** a firewall rule cannot be added or its check fails
- **THEN** the script exits non-zero before the fetch
- **AND** it prints no ready marker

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

### Requirement: The configuration lock covers the live file
A build, promote or prune MUST check that the configuration path still names the file it locked before reading it or making a cloud request. A run that opened a file that the path no longer names MUST refuse and change nothing.

#### Scenario: The locked configuration was replaced
- **WHEN** the configuration file is replaced after a run opens it and before it takes the lock
- **THEN** the run refuses before reading the new file or any cloud request

### Requirement: A builder at work stops a second build
A builder is at work when it is pending or running and younger than 14400 seconds, the longest lifetime that the warm recipe accepts. While another builder is at work, a build MUST refuse before its launch, and a refresh that has to build MUST refuse before it deletes an image. Each MUST name the builder and change nothing. Of two runs that launch at the same time, the later one, or with equal launch times the one with the larger instance ID, MUST end only its own builder and fail.

#### Scenario: Another builder is at work
- **WHEN** a build, or a refresh that has to build, starts and a builder of the deployment is pending or running and younger than 14400 seconds
- **THEN** the command names it and exits non-zero, with no launch, no termination and no deleted image

#### Scenario: Two runs launch at the same time
- **WHEN** after its launch a run finds another builder at work that launched earlier, or at the same time with a smaller instance ID
- **THEN** it terminates only its own builder and fails

### Requirement: Promotion changes only the image
The promote command MUST refuse unless the image is the only difference between the template data of the pinned and the named version, and is available with the ownership tag of the deployment. It MUST name other fields without their values. It MUST change only the top-level pin and its own record line in the local configuration, in one atomic step that keeps mode and owner. It MUST refuse when a zone has its own pin.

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
- **WHEN** a promotion or a rollback ends early at any point
- **THEN** the pin and the record are both unchanged or both replaced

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

### Requirement: Unchanged inputs make no new image
A warm image MUST carry a digest of the archive digest, the extraction option, the warm commands, the gate command and the recipe. The digest MUST NOT include the archive URL. Refresh MUST launch nothing and change nothing when the pinned image carries the digest of the current inputs, unless the operator names a base image or a volume size.

#### Scenario: Nothing changed
- **WHEN** refresh runs again with the same inputs and another presigned URL
- **THEN** it exits with 0 and launches no machine

#### Scenario: A lockfile changed
- **WHEN** the archive digest or a command differs
- **THEN** refresh builds a new image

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

### Requirement: Worker start does not wait for unused work
The image recipe MUST disable and mask the service of every server that it installs only for its binaries. The runner bootstrap MUST NOT walk the files of the cache before the job starts: it MUST change the owner of only the runner home and the registration file. A cache in the image MUST already belong to the job account.

#### Scenario: A server package is installed for its binaries
- **WHEN** a worker boots from the image
- **THEN** no PostgreSQL or nginx server starts
- **AND** the binaries of both are present

#### Scenario: The image holds a warm cache
- **WHEN** the bootstrap has registered the runner
- **THEN** it changes the owner of the runner home and the registration file
- **AND** it does not change the owner of the cache files
