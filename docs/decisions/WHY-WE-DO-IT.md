# Why we do it

This file records the ci-burst choices that we keep.
An agent proposes an entry and the maintainer decides.
An entry is never rewritten; a new entry supersedes it.

## WHY-001: A small Python CLI with a local SQLite ledger

- **Status:** active, 2026-11-11
- **Decision:** The controller is a bounded Python command line that a scheduler runs, with TOML configuration
  and a SQLite ledger. It is not a service.
- **Why:** A daemon, a web service or a distributed datastore adds deployment and recovery state without
  any benefit for a small bounded fleet. Go was viable but is not needed for a low-throughput
  control loop.
- **Rejected:** Go. A daemon, a web service, a distributed datastore and a plugin system.
- **Evidence:** [Design, section 1](../../openspec/changes/archive/2026-11-11-aws-spot-queue-burst/design.md), [AGENTS.md](../../AGENTS.md).
- **Revisit when:** not recorded

## WHY-002: Unknown state blocks new machines

- **Status:** active, 2026-11-11
- **Decision:** The controller records launch intent and committed cost before a cloud request. Unknown queue,
  price, ownership or state blocks new capacity. Only an explicit `apply` launches.
- **Why:** The cloud answer can be lost after the machine was already created. An immediately empty,
  eventually consistent read does not prove that no launch happened.
- **Rejected:** Stateless polling, because it loses uncertain operations and cost state.
- **Evidence:** [Threat model](../../SECURITY.md), [Design, section 4](../../openspec/changes/archive/2026-11-11-aws-spot-queue-burst/design.md).
- **Revisit when:** not recorded

## WHY-003: Three forges, one for each deployment

- **Status:** active, 2026-12-31. Only Forgejo works today.
- **Decision:** ci-burst supports Forgejo, GitHub and GitLab. One deployment serves one repository on one of them.
- **Why:** The cost protection does not depend on the forge. An outside contributor already wrote a draft
  for GitHub.
- **Rejected:** Forgejo only. A separate product for each forge.
- **Evidence:** [#483](https://github.com/mikomiel/ci-burst/issues/483) for GitHub, [#407](https://github.com/mikomiel/ci-burst/issues/407) to
  [#410](https://github.com/mikomiel/ci-burst/issues/410) for the shared part and GitLab. Related: WONT-008, WONT-009.
- **Revisit when:** The live test of a forge fails for a reason that the design cannot solve.

## WHY-004: One own runner for each GitHub or GitLab worker

- **Status:** active, 2026-12-31. The code is not built yet.
- **Decision:** The controller registers one runner for one machine and stores its configuration so that only
  this machine can read it. GitHub gives a just-in-time configuration; GitLab gives a runner that the controller
  deletes after the job. This is an exception to one rejected option of WONT-003: a runner registration by the
  controller. The rest of WONT-003 stays.
- **Why:** Job code is not trusted. Such a configuration belongs to one runner only, so a job cannot register
  another one with it.
- **Rejected:** A registration token or a runner token that several workers share. A token on the worker that can
  create runners.
- **Evidence:** [#485](https://github.com/mikomiel/ci-burst/issues/485), [#487](https://github.com/mikomiel/ci-burst/issues/487),
  [#409](https://github.com/mikomiel/ci-burst/issues/409).
- **Revisit when:** not recorded

## WHY-005: A new forge launches nothing before a live test

- **Status:** active, 2026-12-31. The code for GitHub and GitLab is not built yet.
- **Decision:** `apply` refuses for a forge until a live test passed. The operator keeps the evidence with the
  deployment and only then sets `qualification = "live-verified"`.
- **Why:** Tests with fakes do not prove how the real forge and AWS behave together.
- **Rejected:** Launches as soon as the unit tests pass.
- **Evidence:** [Contracts](../contracts.md), [Configuration](../configuration.md), [#489](https://github.com/mikomiel/ci-burst/issues/489).
- **Revisit when:** not recorded

## WHY-006: An optional preference for the cheaper listed type

- **Status:** active, 2026-12-31
- **Decision:** The operator can let the controller start with a cheaper type from the configured list, when it is
  cheaper by at least a set percentage. Without the setting the configured order stays.
- **Why:** The order of Spot prices changes over time, and the controller already reads these prices.
- **Rejected:** The fixed order as the only mode. Always the cheapest type, because small price changes would then
  change the machine type often.
- **Evidence:** [#491](https://github.com/mikomiel/ci-burst/issues/491), [Admission](../admission.md). Related: WONT-007.
- **Revisit when:** Measured job times show that the cheaper type costs more for each job.

## WHY-007: Notifications without a new dependency

- **Status:** active, 2026-12-31. The code is not built yet.
- **Decision:** Optional messages go to an Apprise server, Pushover or ntfy with plain HTTPS requests from the
  standard library.
- **Why:** The process can use AWS credentials, so each added library is a risk. The requests are simple.
- **Rejected:** The Apprise Python library.
- **Evidence:** [#493](https://github.com/mikomiel/ci-burst/issues/493), [pyproject.toml](../../pyproject.toml).
- **Revisit when:** not recorded
