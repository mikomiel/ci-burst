# Proposal

## Why

The ledger keeps every operation as the cost record. Each `apply` and `export` pass read all of
it once a minute, so a pass got slower with each worker that ever ran.

## What Changes

- A timed pass reads only the operations that can still change or count.
- The launch evidence read looks up the operations of the workers in its window. A failed ledger
  read stops the pass, and does not open the launch gate.
- An index on the creation time serves the budget window. The schema version does not change.

## Impact

- `ci_burst/ledger.py`, `controller.py`, `export.py` and `launch_evidence.py`.
- `plan` and `status` still list the full history. No row is deleted.
- Rollback: run the previous image. It ignores the index.
