# Proposal

## Why

A warm image is only useful while it matches the lockfiles of the jobs. Today a
refresh is six manual steps: build, test machine, comparison, promote, prune and a
note. A person skips a step or does not do it at all, and jobs download again.

## What Changes

- `worker_image.py refresh` runs prune, build, a canary on a new machine and promote
  as one command, and does nothing when the pinned image has the current inputs.
- Warm images carry the tag `warm-inputs-sha256`, a digest of all inputs of the layer.

## Impact

- The example IAM policy does not change: the canary is a tagged builder.
- `build`, `promote` and `prune` keep their options and their behaviour.
- Non-goals: a timer, a write to another host, a rebuild of the base layer, and a
  canary that registers a runner. A canary job stays the operator's step.
