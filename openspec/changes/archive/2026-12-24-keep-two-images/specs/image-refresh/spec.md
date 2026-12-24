## ADDED Requirements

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

### Requirement: A refused removal does not fail the run
A refused untag or prune MUST be logged with its reason, at warning level in the refresh unit's journal. It MUST NOT change the exit status, because the promotion has already succeeded and the serving image is correct.

#### Scenario: The engine refuses an untag
- **WHEN** the engine refuses to remove one tag
- **THEN** the run logs that tag, continues with the other tags and completes successfully

## MODIFIED Requirements

### Requirement: Pruning is owned and retryable
The prune MUST filter on this deployment's own build label, or on the source label of this product for the image of a replaced release. It MUST run on every pass that read the retained images, so a refused prune is retried even when that pass removed no tag.

#### Scenario: A refused prune
- **WHEN** the prune returns a failure
- **THEN** the run logs it and the next qualifying pass attempts the prune again

#### Scenario: An unrelated dangling image
- **WHEN** another product's dangling image carries the standard OCI revision label
- **THEN** it is not a prune candidate

## REMOVED Requirements

### Requirement: The retained set is explicit
**Reason**: The window of recent builds and the refs of the two state files no longer keep a build.
**Migration**: "Only the images of latest and previous are kept" replaces it.

### Requirement: The retained set fails closed
**Reason**: Retention no longer reads the deployed ref or the deployment-state document.
**Migration**: "An unreadable image stops the retention" replaces it.

### Requirement: The eviction plan is complete before any removal
**Reason**: Retention compares each tag with two image IDs that it read before the first removal, so no lookup can fail between two removals.
**Migration**: None.

### Requirement: A retention failure does not misreport the deployment
**Reason**: Retention writes no temporary file, and the failure line has no number of tags.
**Migration**: "A refused removal does not fail the run" replaces it.
