# Why we will not do it

This file records what ci-burst deliberately does not do.
An agent proposes an entry and the maintainer decides.
An entry is never rewritten; a new entry supersedes it.

## WONT-001: No second scheduler

- **Status:** superseded by WONT-006 on 2026-12-31, active from 2026-11-08
- **Decision:** Forgejo stays the only scheduler and the only job-result authority. ci-burst only decides how
  many extra machines to start. It never assigns jobs.
- **Why:** Two schedulers could assign the same job in different ways.
- **Rejected:** Another scheduler, direct job assignment, and a fallback to workflow age or aggregate queue
  counts.
- **Evidence:** [AGENTS.md](../../AGENTS.md), [Design, section 2](../../openspec/changes/archive/2026-11-11-aws-spot-queue-burst/design.md), commit 2f00e87.
- **Revisit when:** not recorded

## WONT-002: No On-Demand fallback for workers

- **Status:** superseded by WONT-007 on 2026-12-31, active from 2026-11-11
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

## WONT-006: No scheduler next to the configured forge

- **Status:** active, 2026-12-31. Supersedes WONT-001.
- **Decision:** The configured forge is the only scheduler and the only job-result authority. ci-burst only
  decides how many extra machines to start. It never assigns jobs.
- **Why:** Two schedulers could assign the same job in different ways. This is true for each forge.
- **Rejected:** Another scheduler, direct job assignment, and a fallback to workflow age or aggregate queue
  counts.
- **Evidence:** [AGENTS.md](../../AGENTS.md), WHY-003.
- **Revisit when:** not recorded

## WONT-007: No On-Demand workers and no type outside the list

- **Status:** active, 2026-12-31. Supersedes WONT-002.
- **Decision:** The controller launches only Spot workers of the configured types, in the configured zones. It
  follows the configured order, or starts with a cheaper listed type when the operator allows it (WHY-006). A
  cheaper type outside the list is only reported. The short-lived builder of the image script is not a worker.
- **Why:** The controller must not go outside the declared configuration. Only the operator knows which types can
  run the jobs.
- **Rejected:** On-Demand fallback or replacement. Automatic discovery and substitution of a zone, a Region or a
  type.
- **Evidence:** [Supported limits](../operations.md#supported-limits), [#492](https://github.com/mikomiel/ci-burst/issues/492).
- **Revisit when:** not recorded

## WONT-008: No plugin system for forges

- **Status:** active, 2026-12-31
- **Decision:** The code has a closed choice of known adapters. It does not load adapters from other packages.
- **Why:** Three known adapters do not need a framework, and foreign code would run in the process that can launch
  machines.
- **Rejected:** Entry points, a registry, dynamic imports.
- **Evidence:** [#407](https://github.com/mikomiel/ci-burst/issues/407).
- **Revisit when:** A fourth forge is accepted.

## WONT-009: No controller for several repositories or forges

- **Status:** active, 2026-12-31
- **Decision:** One controller serves one repository on one forge.
- **Why:** One budget, one ledger and one writer are easy to check. Several queues need rules for how they share the
  budget.
- **Rejected:** A list of repositories or forges in one configuration.
- **Evidence:** WONT-004, WHY-003.
- **Revisit when:** A real use case comes with a design for the shared budget.

## WONT-010: No token that creates runners on a GitHub or GitLab worker

- **Status:** active, 2026-12-31
- **Decision:** For GitHub and GitLab, a token that can create or remove runners stays on the controller. The
  Forgejo worker keeps its present setup: its bootstrap reads a registration token and removes it before a job
  starts.
- **Why:** Job code runs on the worker and is not trusted.
- **Rejected:** A forge administration token in the image, in user data or in a store that the worker can read.
- **Evidence:** [Threat model](../../SECURITY.md), [Runner setup](../runner-setup.md), WHY-004.
- **Revisit when:** Never weaken this.

## WONT-011: No GitHub workers for public repositories

- **Status:** active, 2026-12-31
- **Decision:** The GitHub support is for private repositories.
- **Why:** In a public repository, a pull request from an unknown author can run its code on the operator's
  machines and account.
- **Rejected:** Support with only a warning in the documentation.
- **Evidence:** [#483](https://github.com/mikomiel/ci-burst/issues/483).
- **Revisit when:** A tested design separates the jobs of unknown authors.

## WONT-012: No GitHub jobs longer than one hour

- **Status:** active, 2026-12-31
- **Decision:** The lifetime limit of a worker stays one hour, also for GitHub.
- **Why:** The controller reserves the cost of the full lifetime for each machine. A longer lifetime raises the
  reservation, and a Spot interruption then loses more work.
- **Rejected:** A lifetime of six hours, as in the draft for GitHub.
- **Evidence:** [#483](https://github.com/mikomiel/ci-burst/issues/483).
- **Revisit when:** The live test passed and an operator has a concrete need.
