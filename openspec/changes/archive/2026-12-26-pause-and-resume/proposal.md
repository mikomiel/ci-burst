# Proposal

## Why

To stop new workers, the operator must stop the `ci-burst-apply` timer and service on the
host. Nothing shows that work is paused, and nothing resumes it. This change is stage 1 of
issue #363.

## What Changes

- A host program `ci-burst-pause` with `pause --reason TEXT --until TIME` and `resume`. The
  end time is required, so a forgotten pause ends by itself.
- While a pause is in force, the controller sends no launch request. Reconcile, expiry,
  `reap`, `prune-registrations` and `export` continue, and the `apply` timer keeps running.
- A pause state that cannot be read counts as paused, with a warning.
- The state is one root-owned file outside the ledger directory. The containers mount its
  directory read-only.
- `plan`, `explain`, `apply` output, the page and the metrics show the pause, its reason and
  its end. The sample alert for waiting jobs excludes a pause that has an end.

## Impact

- Without a pause file, the controller behaves as before. An installation that keeps its old
  units keeps working.
- To use a pause, the operator installs the program and the changed `apply`, `export` and
  `page` units by hand. The program refuses to pause when `apply` would not see the pause.
- `report` reads one more local file.
- Three product pull requests: controller (A), host program and units (B), display (C).

## Non-goals

- Router resize and controls in the browser (stages 2 and 3 of #363).
- A web service, a new image command or a new configuration key.
- A pause without an end. The "Rollback" procedure in `docs/container.md` stays the
  emergency stop.
- Termination of workers. Workers that run keep their lifetime.
- A stop of worker image builds. They are not workers of the controller.
