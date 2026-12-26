# Proposal

## Why

Within one batch, a later worker can start on, or fall back to, a pool that the
provider already rejected for capacity. The request creates nothing, but it
takes time and adds log noise. Issue #398, part 1.

## What Changes

- A pool rejected for insufficient capacity is left out for the rest of that
  `apply` pass. It is held in memory only, so the next pass tries it again.
- Non-goals: persistence across passes, batched price queries and a new pool order.
