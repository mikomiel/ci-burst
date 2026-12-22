# ci-burst

A small Forgejo queue-driven AWS Spot runner controller. This is an original
public project licensed under GPL-3.0-only.

## What it does

- Observes runnable jobs for one Forgejo repository and explicit runner labels.
- Adds up to a configured number of Spot instances (default one, maximum twelve)
  from an operator-prepared, pinned launch template while the queue has work and
  the budget allows it.
- Keeps Forgejo as the only scheduler and job-result authority.
- Persists launch intent, ownership, the accepted Spot price and a conservative
  forward cost commitment before every cloud request, and settles each worker's
  tracked cost when it terminates.
- Defaults to observation; requires an explicit apply to launch, and offers an
  independent expiry-cleanup path that never launches.
- Turns the console of the workers it owns into deduplicated events and a
  metrics textfile, so a launch that never registers is visible as an event
  rather than as a queue that does not move. The reader is bounded, holds no
  queue credential and copies no arbitrary console text.
- Optionally, and off by default, builds a warm worker image on request with the
  `image` commands. They end in an inert candidate launch-template version, and a
  person promotes it by editing the pin. The scaling path never builds an image
  and never moves its own pin.

The product source is implemented, covered by standard-library tests and
released. A release publishes a container image, but it is not a deployment: the
deployment procedure and the live Forgejo contract qualification are the
operator's records. `qualification = "fixtures-only"` is
the shipped default and blocks `apply` until an operator records that evidence.
AWS resources, IAM, networking, registration credentials and the runner image
remain operator-owned prerequisites. No cost-saving or absolute AWS-billing-cap
claim has been established.

## Install

A release publishes a container image for `linux/amd64` and `linux/arm64`.
Replace `X.Y.Z` with a version from
[GitHub Releases](https://github.com/mikomiel/ci-burst/releases):

```sh
podman pull ghcr.io/mikomiel/ci-burst:X.Y.Z
```

To verify that this repository built the image, run:

```sh
gh attestation verify oci://ghcr.io/mikomiel/ci-burst:X.Y.Z --repo mikomiel/ci-burst
```

Versions up to 0.14.0 have no image.
[docs/container.md](docs/container.md#get-the-image) shows how to use the image
with the systemd units, or how to build it.

## Try it

Requires Python 3.12 or newer. Live use needs the `boto3` runtime dependency
(`pip install -e .`); tests need neither the SDK nor any credential.

```sh
python -m ci_burst plan   --config deployment.toml
python -m ci_burst apply  --config deployment.toml
python -m ci_burst status --config deployment.toml
python -m ci_burst export --config deployment.toml --state-file observed.json --events-file worker-events.ndjson --metrics-file ci-burst.prom
python -m ci_burst reap   --config deployment.toml [--apply]
python -m ci_burst prune-registrations --config deployment.toml [--apply]
```

The optional warm-image build has its own commands, which answer `disabled` until
the `[image]` tables are enabled:

```sh
python -m ci_burst image plan    --config deployment.toml
python -m ci_burst image run     --config deployment.toml [--apply [--until-done]] [--force]
python -m ci_burst image status  --config deployment.toml [--refresh]
python -m ci_burst image promote --config deployment.toml [--version N | --rollback] [--write]
```

A minimal configuration is in [docs/operations.md](docs/operations.md), which
also owns the queue contract, the worker image/template contract, labels,
cost scope, identities, rollback and status semantics. To build the
operator-owned worker prerequisites, including the IAM role, SSM parameter and
bootstrap, follow [docs/runner-setup.md](docs/runner-setup.md); an optional warm-cache
layer for that image, built by hand or with the opt-in `image` commands, is in
[docs/warm-image.md](docs/warm-image.md). The commands, exit codes and reason
codes of the `image` group are in
[docs/operations.md](docs/operations.md#automated-warm-image-build), and their
container lines are in [docs/container.md](docs/container.md#run-the-image-commands).
Once those exist, the
[deployment walkthrough](docs/deployment.md) sequences the control-plane
identities, hosts, configuration, scheduling and live qualification. The
[pilot checklist](docs/pilot-checklist.md) is a preparation record, not
authorization. Running the controller from a container beside Forgejo, driven
by systemd timers, is described in [docs/container.md](docs/container.md). A worker subnet with no internet
path of its own needs the optional in-VPC router in [docs/router.md](docs/router.md).

## Project stage

The delivered product change is archived as the [AWS Spot queue-burst
change](openspec/changes/archive/2026-11-11-aws-spot-queue-burst/proposal.md),
with its [design](openspec/changes/archive/2026-11-11-aws-spot-queue-burst/design.md),
[acceptance specifications](openspec/changes/archive/2026-11-11-aws-spot-queue-burst/specs/)
and [task record](openspec/changes/archive/2026-11-11-aws-spot-queue-burst/tasks.md).
Its requirements are promoted to the [capability
specifications](openspec/specs/), and the next behavioural change needs its own
proposal.

[Release Please](https://github.com/googleapis/release-please) maintains the
version and [changelog](CHANGELOG.md) from merged conventional commits. It
creates a lightweight `v`-prefixed tag, and the tag starts the workflow that
publishes the image and then an immutable GitHub Release. [CONTRIBUTING.md](CONTRIBUTING.md#releases) describes release approval
and publication. Deployment has its own approval and evidence.

## Checks

Use Node.js 22.20+, Python 3.12+, npm and uv:

```sh
npm ci --ignore-scripts
npm run check:lint
npm run check:policy
npm run check:spec
```

`check:lint` runs ruff at the version in `uv.lock`. `check:policy` runs the
Python source tests, four modules at once, and the workflow-policy tests.
Validation CI is read-only and uses no cloud credentials or billable
operations; it does not prove a live Forgejo/AWS integration. Separate
trusted-default-branch workflows can publish the Gandalf-backed `review`
status and merge eligible ordinary PRs after maintainer-controlled activation.
They never execute PR-head code with a write token. See
[review, merge and activation](CONTRIBUTING.md#review-and-merge).

## Contributing and security

Read [CONTRIBUTING.md](CONTRIBUTING.md), [AGENTS.md](AGENTS.md) and
[SECURITY.md](SECURITY.md). GitHub is the sole source/PR surface. Changes use
protected-main pull requests; controlled automated merging is not active merely
because this policy exists.

License: [GPL-3.0-only](LICENSE). Copyright (C) 2026 ci-burst contributors.
No affiliation with Forgejo or Amazon Web Services is implied.
