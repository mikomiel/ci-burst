# Design

## Decision

After each accepted worker, `_launch` removes the pools with a `capacity_rejected`
attempt from its eligible list. It derives the preferred type and the rotation
width again from that list, and the start stays `index % width`.

## State and failure behaviour

- Only a definite capacity rejection removes a pool. An uncertain or other
  failure stops the batch as before.
- The accepted pool always remains, so the list is never empty for a later worker.
  A later worker whose remaining pools all reject still ends `capacity_exhausted`.
- When every pool of the preferred type is rejected, later workers spread over the
  next type: the rejection, not batch spread, reached it.
- If the only preferred pools left have stale price evidence, the batch stops with
  `spot_price_stale`, as the batch spread rule requires, and does not use a later type.
