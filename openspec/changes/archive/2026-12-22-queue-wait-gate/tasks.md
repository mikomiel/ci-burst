# Tasks

Archived 2026-12-22. The open live and operator tasks are tracked in
https://github.com/mikomiel/ci-burst/issues/273.

Section 1 is source work. Section 2 needs operator approval and authorizes nothing here.

## 1. Source

- [x] 1.1 Add and validate `controller.min_queue_wait_seconds` in `ci_burst/config.py`,
  covered by `tests/test_config.py`.
- [x] 1.2 Add `Controller._queue_wait`, its decision fields, `queue_wait_not_reached`
  and `QUEUE_SEEN_UNWRITABLE`, covered by `QueueWaitTests`.
- [x] 1.3 Document the setting in `docs/operations.md` and `docs/deployment.md`.

## 2. Operator steps (not source tasks)

- [ ] 2.1 Set `controller.min_queue_wait_seconds = 300` in the deployment configuration.
- [ ] 2.2 Compare launches per day and the share of workers that end in a claim timeout
  over the week after 2.1 with the week before; keep the result outside this repository.
