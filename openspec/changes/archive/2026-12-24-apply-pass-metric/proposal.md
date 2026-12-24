# Proposal

## Why

The metrics textfile does not say what the last `apply` pass decided. A host can look healthy while jobs wait and no worker will come.

## What Changes

- The ledger keeps one record of the last `apply` pass that reached its end.
- `export` publishes its time, decision, first reason and unmet demand as three series.

## Impact

- The first record adds one table to the ledger. The schema version does not change, because the record is auxiliary evidence: a rollback stays a plain image switch.
- The exit codes and the admission decision do not change.
- Not included: a change of `status`.
