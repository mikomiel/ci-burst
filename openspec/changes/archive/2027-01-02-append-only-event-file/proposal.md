## Why

In #522 `export` replaces its event file on every run, also when the run adds
no event. A collector that reads the file by path sees a new file each time and
reads the whole bounded history again.

## What Changes

- A run without new events does not write or replace the event file.
- A run with new events appends its lines to the same file and leaves the
  earlier bytes unchanged.
- The file is replaced whole only when the new lines would pass the size bound;
  the replacement keeps the newest whole lines up to half the bound.
- The next run that appends drops an incomplete last line left by an
  interrupted append and notes `event_tail_dropped`.
- Keep the file name, the refusals of a link, a FIFO and a directory, and
  at-least-once delivery.

## Capabilities

### Modified Capabilities

- `worker-observation`: the event file is appended in place and replaced only
  above its bound.

## Impact

- `ci_burst/export.py`, `tests/test_export.py` and `docs/observation.md`.
- No configuration, file name or collector change is needed. Rollback is the
  previous release; the earlier code replaces the file whole on its next run.
