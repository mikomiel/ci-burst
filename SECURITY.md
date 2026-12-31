# Security policy

## Project status

The controller source is implemented and has tagged releases. The project does
not support a production deployment: the shipped default is `fixtures-only`, and
live qualification is the operator's recorded evidence. A green CI run, a merge
or a tag is not proof of a live deployment.

## Reporting a vulnerability

Use [GitHub private vulnerability reporting](https://github.com/mikomiel/ci-burst/security/advisories/new)
for this repository. Do not report a vulnerability in a public issue or pull request.

Provide the affected commit/version, expected boundary, observed behavior
and a synthetic reproduction. Never send cloud keys, runner registration
tokens, session caches or production data. No response-time or bounty
commitment is made.

## Threat model

This section says which failures the code defends against and which it does not. The
[specifications](openspec/specs/) hold the requirements: a check that one requires stays.

**Trusted:**
- The operator, and root on the controller host.
- The deployment TOML. The loader refuses an invalid value; a valid one is the operator's decision.
- Images, networking and secure runner registration. The operator owns them, not ci-burst.
- ci-burst as the only writer of its state directory. A root step on the host and the operator
  page do not rely on this, because a compromised container can write there.

**Not trusted:**
- Job code on a worker, after the worker accepts a job.
- Worker console output. `export` publishes only markers that it recognises. None is a job result.
- An answer from Forgejo or the cloud API, as to shape, completeness and the age of a price. An
  invalid or incomplete answer never counts as zero. The content of a valid answer is not
  verified in another way, but absence in one answer does not prove that a resource is gone.

**What must hold**, also after a crash, a timeout or a lost launch answer:
- No launch request goes out before the ledger holds its intent and its committed cost.
- Unknown queue, price, ownership or state blocks new capacity.
- A worker never receives the controller's cloud-provisioning identity.
- Expiry cleanup terminates only an instance with ownership tags and a valid, expired expiry tag.
- A cleanup failure stays visible and does not imply that charges stopped.
- Forgejo owns scheduling and CI results. A VM launch is not a passed job.
- Pull request checks use no cloud credential, change nothing in the cloud and make no release.

**State files:** a regular file with damaged content is missing evidence.
- [Ledger](docs/state.md): when SQLite cannot read the file, `plan` and `apply` stop and launch
  nothing. One damaged row of a finished worker does not stop them. If the file is missing or
  empty, `apply` starts an empty ledger. A live worker of the lost ledger then blocks launches,
  but the earlier spend is no longer counted.
- [`observed.json`](docs/observation.md#worker-evidence): the launch hold ignores a damaged file.
  `export` replaces a file that it cannot decode. In another damaged file it keeps valid values.
- `queue-seen.json` and `registrations.json`: unusable content counts as empty. That only delays a
  launch or a deletion.
- [`notify.json`](docs/notifications.md#delivery-and-failures): unusable content counts as empty.
  That only repeats or omits a message.

**Outbound messages:** only with `[notify]`, `export` sends fixed sentences with the deployment name,
and the names of cheaper watched instance types, over `https` to the configured services, with
redirects refused. Their addresses and tokens come from files and appear in no output of ci-burst.

**Not supported**, so not a defect by itself:
- A person or another process that edits a state file, or changes a mount or a link, during a run
  or outside a documented procedure. The root step on the host and the operator page are the
  exception: a compromised container that does this to them is in scope. The checks for links and
  special files that the specifications require stay supported everywhere.
- Several controllers for one deployment, or copies of its ledger. The lock stops only a second
  writer of the same file.
- Protection from root on the controller host, and of a worker's own secrets from root on that
  worker. The controller and the cloud account still do not trust the worker.
- Recovery of a ledger row that a person edited.
