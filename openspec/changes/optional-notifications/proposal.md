## Why

An operator without a metrics system learns of a used-up budget or a stopped router only when jobs
wait. Issue #493 asks for a short message when the state of ci-burst changes.

## What Changes

- Add optional `[notify.apprise]`, `[notify.ntfy]` and `[notify.pushover]` tables whose values are
  paths of files.
- `export` sends a message when `budget_used_up` or `router_down` differs from the last delivered state,
  after it published its files. The controller sends nothing.
- Keep what each channel got in `notify.json` beside the observation record.

Non-goals: other events (issue #492 may add one), retries within a run, message templates and a
change of the shipped units.

## Capabilities

### New Capabilities

- `operator-notification`: channels, events, delivery and what a message holds.

## Impact

- `ci_burst/notify.py`, `ci_burst/config.py` and `ci_burst/export.py`.
- `tests/test_notify.py`, `docs/notifications.md`, configuration docs and `SECURITY.md`.
- Rollback: remove the `[notify]` tables, then run the previous image. An earlier release refuses a
  file that holds them.
