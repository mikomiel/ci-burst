# Proposal

## Why

A rebuilt worker image reaches production only through a hand edit of the pin. Nothing
checks that the new version differs only in the image, and nothing records the way back.
An agent should refresh the image after a large CI change without a question each time.

## What Changes

- `worker_image.py promote N` moves the pin of the local deployment TOML to a version
  whose only difference is the image. `promote N --rollback` undoes the last promotion
  without a cloud request.
- `prune` keeps the image from before the last promotion.
- `AGENTS.md` gets a standing rule: what an agent may do in a deployment whose operator
  has adopted the rule, and what stays with the operator.

## Impact

- The numeric pin in the TOML stays the only record of what workers launch. The command
  uses only the read rights of the example image policy; no IAM change.
- The command cannot prove a canary. The image rights show that an instance existed, not
  that it ran a job, so the canary stays a documented duty and there is no flag for it.
- A deployment with a pin on a zone candidate is refused: it needs one version per pin.
- Assumption: an operator does not edit state files by hand while a command runs.
- Not proven here: no promotion ran against AWS or a real deployment.
