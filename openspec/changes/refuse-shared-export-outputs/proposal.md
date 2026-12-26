## Why

In #411 a successful export can replace its counter record with metrics.
The next run loses the saved totals.

## What Changes

Refuse two output options that name one file and identify both options.
Keep the defaults, record format and publication order unchanged.

## Capabilities

### Modified Capabilities

- `worker-observation`: extend the unsafe output path requirement to output pairs.

## Impact

The export preflight, CLI tests and observation guide change. Operators with
overlapping destinations must select separate files. No migration is required.
