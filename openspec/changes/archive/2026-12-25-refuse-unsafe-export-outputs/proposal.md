# Proposal

## Why

`export` replaced the ledger or the configuration file when an output option named it by mistake,
and still reported success (#382).

## What Changes

- `export` refuses an output option that names a directory, the configuration file or a file of
  the ledger, before it reads the provider or writes a file.
- A directory at the event path now gives exit code 2 at the start of a run, not 1.

## Impact

- `ci_burst/cli.py` and `ci_burst/export.py`. The paths of the shipped unit do not change.
- Rollback: run the previous image. No stored data changes.
