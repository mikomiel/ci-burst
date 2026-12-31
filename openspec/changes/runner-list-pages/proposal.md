# Proposal

## Why

Forgejo returns the runner list in pages, usually of 30 entries. The product reads only the
first page, so counts are too low and stale registrations on later pages stay. Issue #504.

## What Changes

- The registration snapshot and `prune-registrations` read every page.
- Non-goals: a new setting, a change of the queue read and a change of what may be deleted.
