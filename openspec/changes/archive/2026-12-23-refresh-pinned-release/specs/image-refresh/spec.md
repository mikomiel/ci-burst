## ADDED Requirements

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

## MODIFIED Requirements

### Requirement: Pruning is owned and retryable
The prune MUST filter on this deployment's own build label, or on the source label of this product for the image of a replaced release, and MUST run on every pass whose retention computed its eviction plan, so a refused prune is retried even when that pass removed no tag.

#### Scenario: A refused prune
- **WHEN** the prune returns a failure
- **THEN** the run logs it and the next qualifying pass attempts the prune again

#### Scenario: An unrelated dangling image
- **WHEN** another product's dangling image carries the standard OCI revision label
- **THEN** it is not a prune candidate
