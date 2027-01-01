# Proposal

## Why

The configured type order is fixed, so a later type that is clearly cheaper is
used only after a capacity rejection. Issue #491.

## What Changes

- A new optional `aws.prefer_cheaper_by_percent` (`0..99`, default `0`) moves a
  listed type that is that much cheaper than the first one to the front.
- A decision names the move in `price_preference`.
- Non-goals: a new price read, a price history, and a change of the price cap,
  the reservation or the launch rules.
