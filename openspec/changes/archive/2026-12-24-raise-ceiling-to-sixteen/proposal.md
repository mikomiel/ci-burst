# Proposal

## Why

`controller.max_instances` stops at twelve. A deployment with more runnable jobs
than that cannot configure more workers (#336).

## What Changes

- The supported range of `controller.max_instances` is `1..16`. The default stays 1.
- Configuration validation and the report history use one constant.
- One `export` run reads up to 20 consoles, four more than the largest fleet. A budget of 16
  would leave no read for an ended worker while the fleet is full.

## Impact

- A deployment that keeps its value behaves as before.
- A higher value raises the hourly ceiling. The allowance still caps each batch.
- The Spot vCPU quota of the Region can refuse a launch. `docs/deployment.md` says what to compare.
