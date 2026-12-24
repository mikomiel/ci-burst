# Proposal

## Why

Retention kept a window of recent builds and every commit that two state files named.
The rules needed about 260 lines of shell. A rollback uses `previous`, and an older
release comes from the registry by its digest, so the other images have no use (#338).

## What Changes

- Retention keeps only the images that `latest` and `previous` name, with the `sha-<12>`
  tags of those images. It removes each other `sha-<12>` tag of this product.
- Retention no longer reads the deployed ref or the deployment-state document, and it
  writes no temporary file.
- `CI_BURST_RETAIN_BUILDS` is removed.
- The retention failure line no longer has the number of tags on the host.

## Impact

- A host that still sets `CI_BURST_RETAIN_BUILDS` works. The refresh ignores the variable.
- The first good run after the installation of the new script removes the older images.
  That cannot be undone. To go back further than `previous`, pin an earlier release.
- The promotion, the smoke, the pinned release, the candidate cleanup and the unit
  report do not change.
