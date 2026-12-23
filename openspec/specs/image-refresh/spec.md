# image-refresh Specification

## Purpose
After a pass that proves the serving image, keep each state host's image tags
to an explicit set: the named refs, the running and rollback images, and a
bounded window of recent builds. The refresh loop removes only this
deployment's build tags outside that set and prunes only its own dangling
images. It fails closed when it cannot read the state that names the retained
refs.

## Requirements

### Requirement: Retention runs only on a proven serving image
Retention MUST remove build tags only after the refresh has proven that the
serving image is the promoted one: after the serving tag moved and the deployed
ref is recorded, or on a run whose serving label equals the channel commit. No
retention deletion may occur before that proof, so a failed promotion removes
nothing. Dropping the run's own candidate name is not retention.

#### Scenario: A promotion succeeds
- **WHEN** the serving tag has moved to the candidate and the deployed ref is recorded
- **THEN** retention runs once for that host

#### Scenario: A promotion fails
- **WHEN** the build, the smoke run or the serving-tag move fails
- **THEN** no build tag or serving name is removed and no image is pruned

### Requirement: The retained set is explicit
Retention MUST keep `latest`, `previous`, the `sha-<12>` tag of the deployed ref recorded on the host, the `sha-<12>` tag of every 40-hex ref the deployment-state document names, and the newest `CI_BURST_RETAIN_BUILDS` builds overall by image creation time. It MUST remove only `sha-<12>` tags outside that set, and each removal MUST name the image and the one full `IMAGE:TAG` name to remove, so every other name on that image stays resolvable.

#### Scenario: An old build outside the set
- **WHEN** a build tag is older than the retained window and is not named by either ref source
- **THEN** that name is removed and nothing else is

#### Scenario: A ref the state document names
- **WHEN** the deployment-state document names a commit whose tag is older than the window
- **THEN** that tag is kept

#### Scenario: A build shares its image with a rollback tag
- **WHEN** an evicted build tag names the same image as `previous`
- **THEN** only the build name is removed and `previous` still resolves

#### Scenario: An uninspectable tag
- **WHEN** the engine cannot report the creation time of a build tag
- **THEN** the tag is kept and reported as unverified

### Requirement: The retained set fails closed
A retained ref that exists but cannot be read MUST stop deletion for that run and be reported, rather than being treated as absent.

#### Scenario: An unparsable state document
- **WHEN** the deployment-state document exists and does not parse
- **THEN** retention removes nothing and logs a retention failure

#### Scenario: A corrupted deployed ref
- **WHEN** the recorded deployed ref is not a 40-hex commit
- **THEN** retention removes nothing and logs a retention failure

#### Scenario: A deployed ref that is not a regular file
- **WHEN** the deployed-ref path exists but is not a regular file
- **THEN** the run does not read it, so it cannot block on it, and retention removes nothing

#### Scenario: A state path that is not a readable document
- **WHEN** the deployment-state path exists but is a directory, a device or a dangling symlink
- **THEN** retention removes nothing, prunes nothing and logs a retention failure

### Requirement: Pruning is owned and retryable
The prune MUST filter on this deployment's own build label, or on the source label of this product for the image of a replaced release, and MUST run on every pass whose retention computed its eviction plan, so a refused prune is retried even when that pass removed no tag.

#### Scenario: A refused prune
- **WHEN** the prune returns a failure
- **THEN** the run logs it and the next qualifying pass attempts the prune again

#### Scenario: An unrelated dangling image
- **WHEN** another product's dangling image carries the standard OCI revision label
- **THEN** it is not a prune candidate

### Requirement: The eviction plan is complete before any removal
Retention MUST compute every name it intends to remove before removing the first one, so a failure while classifying a tag leaves nothing partly applied.

#### Scenario: A membership lookup fails
- **WHEN** reading the retained or window set fails for a reason other than "no match"
- **THEN** retention removes nothing, prunes nothing and logs a retention failure

### Requirement: A retention failure does not misreport the deployment
A refused untag or prune MUST be logged with its reason and the number of tags still on the host, at warning level in the refresh unit's journal, and MUST NOT change the exit status, because the promotion has already succeeded and the serving image is correct. It MUST NOT be treated as an alert condition in this change.

#### Scenario: The engine refuses an untag
- **WHEN** an untag or the prune returns a failure
- **THEN** the run logs a retention failure and still completes successfully

#### Scenario: A scratch file cannot be allocated or written
- **WHEN** the retention step cannot create or write its temporary files
- **THEN** retention removes nothing, logs a retention failure and still completes successfully

### Requirement: A run that does not promote leaves no candidate image
On every exit the refresh MUST remove the candidate name, so an image that only that name holds is deleted. It MUST NOT remove any other name, so an image that `latest`, `previous` or a build tag names stays. A termination signal MUST stop the run, and the same cleanup MUST apply.

#### Scenario: A failed smoke run
- **WHEN** the smoke run fails
- **THEN** only the candidate name is removed

#### Scenario: A terminated run
- **WHEN** the run receives TERM before the promotion
- **THEN** it exits nonzero and starts no further step

### Requirement: A host can run one pinned release
When the image state directory holds a `release` file, the refresh MUST fetch the tag of the version that the file names instead of `main`, and MUST pull the published image by the digest in the file instead of building one. The file MUST hold exactly one `X.Y.Z@sha256:<digest>` value. Every step after the build MUST be the same as for a build of `main`. Without the file the refresh MUST build `main`.

#### Scenario: A pinned release
- **WHEN** the file names a version and the digest of its image
- **THEN** the refresh pulls that image, runs the smoke on it and promotes it without a build

#### Scenario: An unusable file
- **WHEN** the path exists but does not hold exactly one version with a digest
- **THEN** the run fails before the fetch, and the serving image stays

#### Scenario: An image of another commit
- **WHEN** the revision label of the pulled image is not the commit of the tag
- **THEN** the run fails before the smoke, and the serving image stays

#### Scenario: Another image of the same commit serves
- **WHEN** the serving image has the commit of the tag but is not the image that the promotion of this release recorded
- **THEN** the refresh pulls and promotes the pinned image

#### Scenario: The file is removed
- **WHEN** a host with a pinned release no longer has the file
- **THEN** the next run follows `main` again
