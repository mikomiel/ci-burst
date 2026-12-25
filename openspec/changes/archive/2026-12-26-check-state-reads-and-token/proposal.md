# Proposal

## Why

Queue reads sent a token without the check that the registration client has (#392). Two state
files were read without the checks that the other state readers have (#395). A zone of a
multi-segment region was not published (#401).

## What Changes

- Queue and registration list reads refuse a token that is not printable ASCII without space.
- A link, a file that is not regular and a file above 16 MiB count as a damaged state file.
- `export` publishes zones such as `us-gov-west-1a`.

## Impact

- `ci_burst/forgejo.py`, `controller.py`, `registration_prune.py` and `export.py`.
- Rollback: run the previous image. No stored data changes.
