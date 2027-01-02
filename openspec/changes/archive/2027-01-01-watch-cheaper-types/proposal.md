# Proposal

## Why

An operator does not see that a type which is not in use has become cheaper. Issue #492.

## What Changes

- New optional `aws.watch_instance_types` (at most eight) and `aws.watch_saving_percent`
  (`1..99`, default `5`).
- `export` publishes the price of the listed and watched types and says which watched
  type is cheaper.
- Non-goals: a watched type as a launch candidate, an interval setting, a price history, a
  notification and a comparison on the report page.
