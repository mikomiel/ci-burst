# Proposal

## Why

`[worker].labels` is configurable, but the worker bootstrap registered one fixed set of
labels. A deployment with other labels paid for workers that take no job.

## What Changes

- `deploy/runner/bootstrap.sh` holds a placeholder for the labels, as it does for the
  Forgejo URL. The publish command fills in the items of `[worker].labels`.
- The prerequisite check fills in the same items and reports other labels as drift.

## Impact

- A deployment whose list equals the labels that it published needs no new template
  version: the filled user data has the same bytes.
- A deployment with the same labels in another order sees drift. It puts the list in the
  published order.
- No new setting and no render command. The lifetime, the claim window, the parameter
  name and the runner name prefix stay literals.
