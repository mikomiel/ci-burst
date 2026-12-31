# Operating ci-burst

This page and the pages in [Pages](#pages) are the operator contract for the
product source in this repository. They do not authorize a deployment, a cloud
account change or a pilot. Read [SECURITY.md](../SECURITY.md) first.

## Scope and authority

ci-burst observes one Forgejo repository queue and decides how many AWS Spot
workers should exist, up to a configured bound. It is a capacity decision, not a
scheduler:

- Forgejo owns job assignment, dependencies, retries and CI results.
- AWS owns instance lifecycle and billing.
- ci-burst owns launch intent, ownership metadata and a conservative forward
  cost commitment.

A release publishes a semantic-version tag, the controller image, the Python package and an
immutable GitHub Release. Warm worker images, deployment, and live Forgejo
qualification each have their own approval and evidence. A green validation
run establishes source behavior.

The source runs on Python 3.12 or newer and needs `boto3` at runtime. The
standard-library tests run without the SDK, a token or a cloud account.

## Commands

```sh
python -m ci_burst plan   --config deployment.toml   # observation only
python -m ci_burst explain --config deployment.toml [--json]  # plan in plain words
python -m ci_burst apply  --config deployment.toml   # may launch the configured fleet
python -m ci_burst status --config deployment.toml   # evidence, no mutation
python -m ci_burst export --config deployment.toml --state-file PATH --events-file PATH --metrics-file PATH
python -m ci_burst report --config deployment.toml [--format json|html] [--output PATH]  # settings, history, cost
python -m ci_burst settings --config deployment.toml SETTING=VALUE [...]  # preview of a change; writes nothing
python -m ci_burst reap   --config deployment.toml   # expired resources, no launch
python -m ci_burst reap   --config deployment.toml --apply
python -m ci_burst prune-registrations --config deployment.toml          # dry run
python -m ci_burst prune-registrations --config deployment.toml --apply  # deletes
python -m ci_burst close-intent --config deployment.toml --operation ID          # dry run
python -m ci_burst close-intent --config deployment.toml --operation ID --apply  # ledger only
```

`report --output` refuses a path in the directory of the ledger
([rules](panel.md#the-report)).

Exit codes of these commands: `0` for a completed decision; `2` for a refusal,
which includes a provider error that a command does not turn into a decision;
`1` for a `launch_failed`, `uncertain`, `cleanup_failed`, `cleanup_degraded` or
`prune_failed` decision and for an unexpected error. A refusal is not proof that
nothing changed: `apply` records what it reconciles before it can refuse.
Every command prints one JSON document with stable reason codes; `explain` prints
text unless `--json`, and `report --format html` prints [a page](panel.md). `settings --render`
prints the new TOML and puts the JSON document on standard error. A refusal
prints no TOML and puts the JSON document on standard output.
`explain` evaluates exactly what `plan` does and exits `2` when the
decision is `refused`. `ci_burst/explain.py` owns the meaning and next step of
each reason code in a plan result. `plan`, `explain`,
`status`, `export`, `report` and `settings` perform no cloud mutation and no ledger write; `apply` is
the only launch path; `reap` never needs Forgejo or the scaling ledger;
`prune-registrations --apply` is the only path that deletes a runner registration;
`close-intent --apply` changes one ledger row and nothing at the provider
([Close an unresolved launch](troubleshooting.md#close-an-unresolved-launch)).

The scaler host also has one program outside the image,
`ci-burst-pause pause --reason TEXT --until TIME` and `ci-burst-pause resume`.
It stops launch requests for a limited time
([Pause and resume](container.md#pause-and-resume)); it is not the emergency
stop.

## Pages

When something is wrong, run `ci-burst explain` and open
[troubleshooting.md](troubleshooting.md).

| Page | Open it for |
| --- | --- |
| [configuration.md](configuration.md) | the TOML file, its keys and ranges, zone candidates and instance-type pools |
| [contracts.md](contracts.md) | the queue contract, live qualification, the worker image and launch template, labels and routing |
| [admission.md](admission.md) | how many workers a pass launches, claim grace, the launch decision and capacity fallback |
| [costs.md](costs.md) | tracked cost, the allowance, the provider bill and the budget window |
| [state.md](state.md) | the ledger, unresolved launch intents, ownership scope and tags |
| [scheduling.md](scheduling.md) | identities, the scheduler, cleanup placement and rollback |
| [observation.md](observation.md) | worker evidence, events, metrics, the fleet snapshot, [sample alerts](observation.md#sample-alerts) and the registration prune |
| [notifications.md](notifications.md) | optional messages when the budget is used up, the router is down or a watched type is cheaper |
| [troubleshooting.md](troubleshooting.md) | symptoms, status and cleanup results, unresolved launches, the futile launch hold |

[deployment.md](deployment.md) sequences an installation, and
[region-move.md](region-move.md) a move to another AWS Region.

## Supported limits

One repository, one Region and one ordered list of placement pools: the
availability-zone candidate list (the single-zone key is the one-candidate form),
optionally multiplied by an ordered instance-type list of at most four types
within the [instance type rule](configuration.md#instance-type-rule), up to [`controller.max_instances`](configuration.md) owned instances, one writer and
one ledger. Ordered fallback is supported only for a definite insufficient
capacity rejection, within one admission and at most once per configured pool. Not
supported: concurrent controllers, multiple ledgers, warm pools, On-Demand
fallback, automatic zone or Region discovery and substitution, provider
selection, job retries, workflow rewrites, image construction and secret
distribution.
