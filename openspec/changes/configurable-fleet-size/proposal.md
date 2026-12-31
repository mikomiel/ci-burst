# Proposal

## Why

`controller.max_instances` accepts only `1..16`. The configuration alone should decide the
fleet size. Issue #502.

## What Changes

- `controller.max_instances` accepts any whole number of at least `1`; the default stays `1`.
- `export` selects every unfinished live worker for a console read. The refusal
  `console_read_cap_exceeded` is removed.
- A run with more than 20 first reads makes them in a new random order.
- One AWS request names at most 1000 instances, so a large fleet can still be terminated.
- `export` refuses a configuration history that is a hard link to an input, also without a
  notification channel.
- Non-goals: a new setting, a warning, a parallel read or launch, a longer time bound and a
  change of the allowance or of the Spot quota.
