# Proposal

## Why

A job counts as demand the moment it waits, although persistent runners often
absorb a short wait. A burst worker launched for such a job spends a slot and
money on a wait that would have ended without it. Holding the launch until a job
has waited N seconds is meant to avoid that; the operator chooses N.

## What Changes

- Add `controller.min_queue_wait_seconds`, an integer from 0 to 3600, default 0.
  At 0 behaviour is unchanged: nothing is read, written or reported.
- Above 0, demand counts only jobs the controller has seen for that long. Forgejo
  gives a job no queued-at time, so `apply` records first sight per
  `<job_id>:<attempt>` in `queue-seen.json` beside the ledger; `plan` never writes it.
- Decisions report `queue_wait_seconds` and `queue_wait_held`, a pass reports
  `queue_seen_reset`, and held jobs alone wait with `queue_wait_not_reached`.
- Non-goals: per-job thresholds, and any change to the worker, the template, the
  slot limit, the allowance or the price checks.
