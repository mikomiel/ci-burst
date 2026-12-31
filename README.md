# ci-burst

ci-burst starts AWS Spot machines when the Forgejo Actions queue of one
repository has waiting jobs. Each machine takes at most one job and then ends.

It is for people who host their own Forgejo and whose own runners sometimes
cannot keep up. Forgejo still assigns every job and owns its result. ci-burst
only decides how many extra machines to start, within limits that you set.

The offline demo has three waiting jobs and a limit of two machines (output shortened):

```text
# plan: 3 jobs wait, the limit is 2 workers
decision: would_launch - apply would launch workers now.
demand: 3
launch_count: 2

# apply, with the fake AWS
decision: launched

# plan, one minute later
decision: wait - apply would admit no new worker now.
reason: slot_busy - Every configured worker slot is in use.
```

## Quick start

1. Run the demo. It needs only Python 3.12 or newer on Linux: no account, no credential.
   It uses invented data and also writes a sample of the operator page.

   ```sh
   git clone https://github.com/mikomiel/ci-burst.git
   cd ci-burst
   python3 examples/offline_demo.py
   ```

2. Read [Do you need it?](https://github.com/mikomiel/ci-burst#do-you-need-it) and [What you set up](https://github.com/mikomiel/ci-burst#what-you-set-up).
3. Follow the [deployment walkthrough](https://github.com/mikomiel/ci-burst/blob/main/docs/deployment.md) from the top. It sends
   you to the [worker setup](https://github.com/mikomiel/ci-burst/blob/main/docs/runner-setup.md) at the right moment.
4. Run `plan` against your own queue. It only reads. `uv tool install ci-burst` gives
   you the command on your own Linux computer, from version 0.27.0. The two hosts use the image.
5. [Check ci-burst against your Forgejo](https://github.com/mikomiel/ci-burst/blob/main/docs/deployment.md#7-qualify-live-support),
   then start the [first machine](https://github.com/mikomiel/ci-burst/blob/main/docs/deployment.md#8-first-burst) by hand.
   Until you record that check in the configuration, `apply` launches nothing.

## Do you need it?

It can fit when:

- you host Forgejo, and one repository sometimes queues more jobs than your
  runners can take;
- you have an AWS account and can manage IAM, a network and a machine image;
- your jobs can run again after a failure.

Use something else when:

- a permanent runner keeps up with your queue. That is simpler. Both can also
  work together: ci-burst can wait before it starts a machine for a job;
- you need one controller for several repositories or several AWS Regions;
- a job must not be interrupted. AWS can take a Spot machine back during a job.
  The job can then fail, and ci-burst does not start it again;
- you need On-Demand machines as a fallback, or a cloud other than AWS.

Other limits:

- It is built for the runner-jobs API of Forgejo 17.0.1. It does not check the version
  of your server, so [run `plan` after an upgrade](https://github.com/mikomiel/ci-burst/blob/main/docs/contracts.md#queue-contract).
- It runs one machine at a time by default. `controller.max_instances` raises that number.
- Jobs run directly on the machine, not in a container. The supplied image
  recipe is for arm64.
- Your cost limits use estimates. They are not a hard cap on the AWS bill, and
  the project makes no claim that you save money.

[Supported limits](https://github.com/mikomiel/ci-burst/blob/main/docs/operations.md#supported-limits) lists more of them.

## Project status and direction

- The maintainer uses it for one Forgejo repository on AWS.
- Releases are 0.x: configuration can change between releases. The
  [changelog](https://github.com/mikomiel/ci-burst/blob/main/CHANGELOG.md) marks breaking changes.
- Current work is mostly about reliability and less setup work.
- [GitHub Actions](https://github.com/mikomiel/ci-burst/issues/483) and GitLab are planned.
  Other clouds are under discussion, not promised. See the
  [open issues](https://github.com/mikomiel/ci-burst/issues).
- To help, pick a
  [good first issue](https://github.com/mikomiel/ci-burst/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22)
  and read [CONTRIBUTING.md](https://github.com/mikomiel/ci-burst/blob/main/CONTRIBUTING.md#your-first-pull-request).

## What you set up

ci-burst creates none of these for you:

| You need | Guide |
|---|---|
| A worker: IAM role, registration token, network, machine image, launch template | [Worker setup](https://github.com/mikomiel/ci-burst/blob/main/docs/runner-setup.md) |
| Two AWS identities: one that launches, one that only cleans up | [Identities](https://github.com/mikomiel/ci-burst/blob/main/docs/deployment.md#3-create-the-identities) |
| Two Linux hosts with systemd and rootful podman: one launches, one cleans up | [Hosts](https://github.com/mikomiel/ci-burst/blob/main/docs/deployment.md#4-prepare-the-two-hosts) |
| A Forgejo token of the repository owner or a site administrator | [Read token](https://github.com/mikomiel/ci-burst/blob/main/docs/deployment.md#the-forgejo-read-token) |
| The controller image, from a release or your own build | [Get the image](https://github.com/mikomiel/ci-burst/blob/main/docs/container.md#get-the-image) |

Read [SECURITY.md](https://github.com/mikomiel/ci-burst/blob/main/SECURITY.md) before you start. Jobs run code on your machines.

## How it stays within limits

- `plan` and `explain` only read. Only `apply` launches.
- It records each launch and its estimated cost before it asks AWS. It starts
  only as many machines as your allowance can still cover.
- When the queue, a price, the ownership of a machine or its own state is
  unknown, it starts no new machine.
- A separate cleanup command ends expired machines. Run it on a second host, so
  that it works when the launch host is down.

The [threat model](https://github.com/mikomiel/ci-burst/blob/main/SECURITY.md#threat-model) says what it does not protect
against.

## Written with AI agents

Parts of this project are written with AI agents. `main` requires green CI checks
and an approval by the review bot
([Review and merge](https://github.com/mikomiel/ci-burst/blob/main/CONTRIBUTING.md#review-and-merge)). The agents follow
[AGENTS.md](https://github.com/mikomiel/ci-burst/blob/main/AGENTS.md). Judge the code by its tests and
[specifications](https://github.com/mikomiel/ci-burst/tree/main/openspec/specs), and do your own check before you use it.

## More

- [Commands and operator pages](https://github.com/mikomiel/ci-burst/blob/main/docs/operations.md)
- [Configuration](https://github.com/mikomiel/ci-burst/blob/main/docs/configuration.md)
- [Notifications](https://github.com/mikomiel/ci-burst/blob/main/docs/notifications.md)
- [Troubleshooting](https://github.com/mikomiel/ci-burst/blob/main/docs/troubleshooting.md)
- [Contributing](https://github.com/mikomiel/ci-burst/blob/main/CONTRIBUTING.md) and [security reports](https://github.com/mikomiel/ci-burst/blob/main/SECURITY.md)
- [Changelog](https://github.com/mikomiel/ci-burst/blob/main/CHANGELOG.md) and [releases](https://github.com/mikomiel/ci-burst/releases)

License: [GPL-3.0-only](https://github.com/mikomiel/ci-burst/blob/main/LICENSE). Copyright (C) 2026 ci-burst contributors.
No affiliation with Forgejo or Amazon Web Services is implied.
