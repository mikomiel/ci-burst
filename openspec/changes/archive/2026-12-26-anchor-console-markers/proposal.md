# Proposal

## Why

`export` finds a lifecycle marker anywhere in a console line. Text that only quotes a marker counts
as one. No way was found for a job to write such a line with the shipped image, so this change is
for robustness. It does not fix a vulnerability.

## What Changes

- A marker counts only at the start of a line, or directly after the cloud-init prefix.
- Failure lines are still classified anywhere in a line.

## Impact

- `ci_burst/export.py`. The bootstrap and the image do not change.
- A real marker that starts in the middle of a line is no longer recorded. See the design.
- Rollback: run the previous image. The format of the record does not change.
