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
