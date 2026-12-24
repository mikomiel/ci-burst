# image-refresh Specification

## Purpose
Promote a proven controller image on a host, from `main` or from one pinned
release. After the proof, keep only the serving image and the image before it.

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

### Requirement: Only the images of latest and previous are kept
Retention MUST keep only the images that `latest` and `previous` name, with the `sha-<12>` tags of those images. It MUST remove each other `sha-<12>` tag of this product. Each removal MUST name the image and the one full `IMAGE:TAG` name, so every other name of that image stays. Retention MUST NOT remove a name of another product.

#### Scenario: An older build
- **WHEN** a `sha-<12>` tag names an image that is neither the image of `latest` nor the image of `previous`
- **THEN** that name is removed and nothing else is

#### Scenario: A build that is the image of `previous`
- **WHEN** a `sha-<12>` tag names the image of `previous`
- **THEN** both names stay

#### Scenario: Another product names the same image
- **WHEN** a removed `sha-<12>` tag names an image that also has a name of another product
- **THEN** that other name still resolves

### Requirement: An unreadable image stops the retention
Retention MUST read the image IDs of `latest` and `previous` before the first removal. If it cannot read one of them, it MUST remove nothing, prune nothing and log a retention failure. A missing `previous` is normal, but an error is not absence.

#### Scenario: `latest` cannot be read
- **WHEN** the engine cannot report the image ID of `latest`
- **THEN** retention removes nothing, prunes nothing and logs a retention failure

#### Scenario: The images cannot be listed
- **WHEN** the engine cannot list the images of this product, so `previous` is unknown
- **THEN** retention removes nothing, prunes nothing and logs a retention failure

#### Scenario: A host without `previous`
- **WHEN** the listing succeeds and shows no `previous`
- **THEN** retention keeps the image of `latest` and removes the other build tags

### Requirement: Pruning is owned and retryable
The prune MUST filter on this deployment's own build label, or on the source label of this product for the image of a replaced release. It MUST run on every pass that read the retained images, so a refused prune is retried even when that pass removed no tag.

#### Scenario: A refused prune
- **WHEN** the prune returns a failure
- **THEN** the run logs it and the next qualifying pass attempts the prune again

#### Scenario: An unrelated dangling image
- **WHEN** another product's dangling image carries the standard OCI revision label
- **THEN** it is not a prune candidate

### Requirement: A refused removal does not fail the run
A refused untag or prune MUST be logged with its reason, at warning level in the refresh unit's journal. It MUST NOT change the exit status, because the promotion has already succeeded and the serving image is correct.

#### Scenario: The engine refuses an untag
- **WHEN** the engine refuses to remove one tag
- **THEN** the run logs that tag, continues with the other tags and completes successfully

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
