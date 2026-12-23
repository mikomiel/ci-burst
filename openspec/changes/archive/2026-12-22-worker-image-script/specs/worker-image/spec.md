# Spec Delta

## ADDED Requirements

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
A build command that a person runs MUST launch one tagged builder without an instance profile. It MUST create an image only when the console shows the ready marker, the gate result and, for the warm layer, the source digest, each as a whole line after an optional kernel or cloud-init prefix. It MUST add a launch-template version and MUST NOT change the version that workers use. No timer or controller runs it.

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
At most one build or prune MUST run at a time for one deployment configuration on one host. A build that fails or is interrupted MUST terminate its builder and remove its unfinished image. A build MUST start from nothing: it MUST first terminate every builder that an earlier run left.

#### Scenario: A step fails
- **WHEN** any step after the launch fails
- **THEN** the command terminates the builder, publishes no version and exits non-zero

#### Scenario: An earlier run was killed
- **WHEN** a builder of the deployment still runs when a build starts
- **THEN** the command terminates it before it launches a new one

#### Scenario: A second run starts
- **WHEN** a build or prune starts while another one holds the lock
- **THEN** it refuses before any cloud request

### Requirement: Old images are pruned by an explicit rule
The prune command MUST keep the images of the versions that the deployment configuration pins or the person names, and the newest N available images. It MUST delete the other images with the ownership tag of the deployment and their snapshots, only with an explicit apply option, and MUST report each snapshot that remains. It MUST refuse when it cannot resolve a pinned version to an image.

#### Scenario: A dry run
- **WHEN** the command runs without the apply option
- **THEN** it lists what it keeps and what it would delete, and deletes nothing

#### Scenario: A zone pins its own version
- **WHEN** a zone candidate pins an older version
- **THEN** the image of that version is kept

#### Scenario: A pin is unknown
- **WHEN** the configuration is unreadable or a pinned version does not exist
- **THEN** the command exits non-zero and deletes nothing

### Requirement: Image rights belong to a person
The shipped example policy for image work MUST limit every write to resources with the ownership tag or to one named launch template, MUST deny an instance profile on a builder, and MUST NOT allow a change of the default template version. The controller and worker identities MUST NOT get these rights.

#### Scenario: A resource of another owner
- **WHEN** the person asks to terminate, image or delete a resource without the ownership tag
- **THEN** the example policy does not allow the request

## MODIFIED Requirements

### Requirement: End-to-end runbook
One owner document MUST give an end-to-end runbook from source archive and sha256 to a pinned launch-template version, covering hosting the archive at a credential-free URL, the build command, the canary, the pin and the removal of old images. It MUST give copy-paste commands with comments and placeholders only, and MUST state that a presigned URL is short-lived and never logged or committed.

#### Scenario: An operator follows the runbook
- **WHEN** an operator follows the runbook with their own values
- **THEN** every step has a command or an instruction and every identifier is a placeholder
- **AND** the runbook names the console lines that the build command requires

#### Scenario: The archive URL is sensitive
- **WHEN** the runbook hosts the archive behind a presigned URL
- **THEN** it states that the URL expires soon and is never logged or committed
