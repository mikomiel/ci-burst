# Proposal

## Why

`worker_image.py refresh` is safe, but a person must run it. When the dependencies of a
consumer change, each new worker downloads the difference. The job still passes, so jobs
get slow without a visible cause. This change answers issue #361.

## What Changes

- `refresh --inputs FILE` reads the `WARM_*` inputs and `WARM_CANARY_COMMAND` from one
  JSON data file, in place of the environment.
- `refresh --check` reports the inputs digest and whether the pinned image matches it.
- The controller image carries `deploy/runner/image`.
- An optional timer on the host of the controller runs the refresh. It works on a copy of
  the deployment TOML and moves the live pin only after the canary passed.
- The schedule limits builds, keeps an operator rollback, and writes a state file and one
  Prometheus textfile.
- The schedule uses its own AWS identity. The example image policy gets a limit on tag
  keys, so that identity cannot add the ownership tags of the controller.

## Impact

- Off by default. A host that does not enable the timer behaves as before.
- The manual `refresh`, `build`, `promote` and `prune` commands keep working.
- A scheduled build does not hold the lock on the live TOML, so settings changes stay
  possible while it runs.
- The requirement that no timer runs a build changes.
- Three product pull requests: command options and image content (A), schedule (B), policy
  (C).

## Non-goals

- An image for each branch or pull request.
- More than one consumer.
- A new ledger or a state machine with several stages (removed in #280).
- A change of the base image or of the instance settings.
- Creating IAM or network resources. The operator creates the identity.
- A hook command that runs consumer code on the host.
