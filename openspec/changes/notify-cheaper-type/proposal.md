# Proposal

## Why

Issues #492 and #493 are closed, but an operator who watches prices gets no message. `export`
knows the cheaper watched types and sends no notification about them.

## What Changes

- Add the event `cheaper_type` to the existing notifications.
- The start message names the cheaper instance types.
- Non-goals: a new setting, hysteresis, a message for each type and a comparison on the report page.

## Impact

- `ci_burst/notify.py` and `ci_burst/export.py`.
- `tests/test_notify.py`, `docs/`, and `SECURITY.md`.
