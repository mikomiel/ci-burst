# Proposal

## Why

A worker lives for a few minutes, so each second before the job is a visible part of
its cost. The console of 27 to 137 recent `r8g.xlarge` workers shows two avoidable waits:

- median 4.5 s between the cloud-init config and final stages. The final stage runs
  after `multi-user.target`, which waits for the PostgreSQL server that the package
  starts. Jobs need only its binaries.
- median 7 s between "Runner registered successfully" and `STEP register`. In that
  interval the bootstrap reads one small file and changes the owner of every file in
  the warm cache. Each inode comes from the snapshot on first access.

## What Changes

- The image recipe disables and masks `postgresql.service`, as it does for nginx.
- The bootstrap changes the owner of the runner home and the registration file only.

## Impact

- The new image and a new launch-template version are necessary. The gain is an
  estimate until a canary worker shows the new markers.
- An image whose cache was filled by hand as root no longer gets its owner repaired at start.
  `warm-cache.sh` fills the cache as the job account, so its images are not affected.
