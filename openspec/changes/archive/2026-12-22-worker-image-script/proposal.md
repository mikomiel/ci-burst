# Proposal

## Why

The automated image pipeline was removed before it was ever enabled. What stayed is a long
manual runbook, and no rule or command removes old images, whose snapshots are billed (#142).
A person needs a short, safe way to build an image and to delete old ones.

## What Changes

- One script, `deploy/runner/image/worker_image.py`, that a person runs from a checkout.
  `build` makes an image and an unused launch-template version from `provision.sh` or
  `warm-cache.sh`. `prune` deletes old images and their snapshots.
- An example IAM policy for that person, scoped by an ownership tag.
- `warm-cache.sh` blocks the metadata service for every account except root, as the worker
  bootstrap does. The input `WARM_SRC_OWNER` goes away: nothing sets it.
- The specification gains the requirement for `WARM_SRC_STRIP_COMPONENTS`, which the script
  already implements.

## Impact

- The numeric pin in the deployment TOML stays the only record of what workers launch. The
  script does not change it, and no timer runs the script.
- The controller and the worker get no new right and no new code path.
- Assumption: an operator does not edit state files by hand while a command runs.
- Non-goals: a promote or rollback command, support for `$Default`, deletion of
  launch-template versions, and an upload of the source archive.
- Not proven here: no build ran against AWS. The first real build is an operator step.
