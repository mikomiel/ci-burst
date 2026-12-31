# Why we will not do it

This file records what ci-burst deliberately does not do.
An agent proposes an entry and the maintainer decides.
An entry is never rewritten; a new entry supersedes it.

## WONT-001: No second scheduler

- **Status:** active, 2026-11-08
- **Decision:** Forgejo stays the only scheduler and the only job-result authority. ci-burst only decides how
  many extra machines to start. It never assigns jobs.
- **Why:** Two schedulers could assign the same job in different ways.
- **Rejected:** Another scheduler, direct job assignment, and a fallback to workflow age or aggregate queue
  counts.
- **Evidence:** [AGENTS.md](../../AGENTS.md), [Design, section 2](../../openspec/changes/archive/2026-11-11-aws-spot-queue-burst/design.md), commit 2f00e87.
- **Revisit when:** not recorded

## WONT-002: No On-Demand fallback for workers

- **Status:** active, 2026-11-11
- **Decision:** The controller launches only Spot workers. It does not fall back to On-Demand and does not
  substitute a Region or zone on its own. It follows the configured candidate order.
  The short-lived builder of the image script is not a worker.
- **Why:** The controller must not go outside the declared configuration.
- **Rejected:** On-Demand fallback or replacement. Automatic zone or Region discovery and substitution.
- **Evidence:** [Supported limits](../operations.md#supported-limits), [Design, section 4](../../openspec/changes/archive/2026-11-11-aws-spot-queue-burst/design.md).
- **Revisit when:** not recorded

## WONT-003: Workers never get provisioning credentials

- **Status:** active, 2026-11-11
- **Decision:** A worker is untrusted after it accepts job code. It never receives the controller's
  cloud-provisioning identity.
- **Why:** CI job code is not trusted.
- **Rejected:** Controller-managed runner registration, which needs a separate trusted secret-delivery
  channel. Inline secrets in user data, SSH arguments, images or logs.
- **Evidence:** [Threat model](../../SECURITY.md), [Design, section 3](../../openspec/changes/archive/2026-11-11-aws-spot-queue-burst/design.md).
- **Revisit when:** not recorded

## WONT-004: No several controllers for one queue

- **Status:** active, 2026-11-13
- **Decision:** The supported topology is one deployment, one controller host, one ledger and one writer.
  Several deployments do not form one fleet.
- **Why:** Each deployment would see the same waiting jobs and start a second machine for them, with
  separate allowances and no shared exclusion.
- **Rejected:** Several deployments as one fleet. More jobs for each worker. Distributed controllers.
- **Evidence:** [Ceiling design](../../openspec/changes/archive/2026-11-12-raise-concurrency-ceiling/design.md),
  [Supported limits](../operations.md#supported-limits).
- **Revisit when:** not recorded

## WONT-005: No worker-image pipeline in the controller

- **Status:** active, 2026-12-22
- **Decision:** The built `ci-burst image` command group was deleted. A separate script in
  `deploy/runner/image` builds worker images. Its scheduled refresh is optional and off by
  default.
- **Why:** The pipeline was never enabled, its modules were 41% of the package, and the warm cache that
  it builds measured 1% to 11% shorter jobs in one sample.
- **Rejected:** The `ci-burst image` commands to plan, run and promote an image build.
- **Evidence:** [Withdrawal](../../openspec/changes/archive/2026-12-22-automated-warm-image-build/proposal.md), commit 106cde8 (#280),
  [Warm worker image](../warm-image.md).
- **Revisit when:** not recorded
