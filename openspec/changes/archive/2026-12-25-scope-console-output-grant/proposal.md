# Proposal

## Why

The shipped scaler policy let its identity read the console of any instance in the account and
Region, although `export` reads only this deployment's workers (#393).

## What Changes

- The console grant in `deploy/iam/scaling-policy.json` requires the `ci-burst:managed` and
  `ci-burst:deployment` instance tags.

## Impact

- The example policy and `docs/deployment.md`. An operator attaches the policy again.
- Rollback: attach the previous policy document. No stored data changes.
