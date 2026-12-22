# Proposal

## Why

An ephemeral worker that ends without claiming a job leaves an `offline` registration in
Forgejo. Forgejo 17.0.1 deletes an ephemeral runner only after it ran a job, so these
registrations stay until an operator deletes them. Issue #149 reports about 50 a day.

## What Changes

- A new command, `prune-registrations`, deletes the offline registrations that ended
  ephemeral workers leave. Without `--apply` it deletes nothing.
- It runs as its own unit and timer with its own write token, so the pass that launches
  workers never holds a token that can delete a runner. The unit ships as a dry run.
- It identifies a registration by its id and uuid and ages it from the first time it saw
  it, never by the runner name. `design.md` states the rule.
- The `[registration_cleanup]` table turns it on; without it the command reports `disabled`.
- `docs/operations.md` describes the rule and `docs/deployment.md` the install.

## Impact

- One new write path to Forgejo: delete one runner registration by id. No AWS call, no
  launch, and no change to admission, the ledger or the queue decision.
- New operator inputs: a dedicated bot token in its own env-file, the table, and two unit
  files that the refresh drift check now lists. New state: `registrations.json` beside
  the ledger.
- It replaces the closed PR #254, whose in-controller design used the runner name as
  identity. Names are reused, so a name can match a live registration.
- Non-goals: deleting persistent runners, changing the worker bootstrap, changing a
  Forgejo server setting, and deregistering from a worker.
