# Proposal

## Why

`plan` answers in reason codes that a person or an agent must look up in the
source. `reap --apply` reports `termination_requested` when it requested
nothing, which claims an action that did not happen.

## What Changes

- A read-only `explain` command evaluates what `plan` evaluates and states the
  decision, each reason code's meaning and the next step.
- An applied cleanup pass with no refusal and nothing to request reports
  `nothing_to_terminate` and still exits `0`.
- `--version` and a help line for every subcommand.

## Impact

- A consumer that matches `termination_requested` to mean "a clean applied pass"
  must also accept `nothing_to_terminate`.
- Non-goals: no new provider or queue call, no ledger write, no configuration,
  credential or IAM change.
