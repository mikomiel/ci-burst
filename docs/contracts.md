# Queue, worker and label contracts

Part of the [operator contract](operations.md).

## Queue contract

The qualified contract is `forgejo-17.0.1-runners-jobs`:
`GET /api/v1/repos/{owner}/{repo}/actions/runners/jobs`, authenticated with
the operator's token, returning one JSON array of `ActionRunJob` records.
The name says from which Forgejo version the shape of this response was read, and
nothing compares it with the version of your server. After an upgrade, run
`ci-burst plan` while a job waits: this read-only check refuses a response that
it cannot read.

A record is eligible demand only when:

- its `status` is `waiting`, whatever its `needs` array says;
- its complete `runs_on` set is supported by the configured worker labels;
- its `handle` is present, and repeated records for that attempt agree.

Records with `running`, `success`, `failure`, `cancelled` or `skipped` do not
contribute, and a `blocked` record is counted but is never eligible demand. Any
status outside those and `waiting`, a missing required field, a non-array
payload other than `null`, invalid JSON, a response above the size bound or an
unreadable request makes demand unavailable rather than zero. The contract
defines no pagination, so one response is the complete queue for that
repository.

`needs` is metadata, not a dependency signal. The server fills it from the
workflow and leaves it populated after the dependency has succeeded, so an
empty-`needs` rule would hide every dependent job forever. A record without the
`needs` key is still refused: absent dependency metadata is an unexpected
shape, and it is not an empty queue.

**Dependency-blocked work is not listed.** This endpoint answers with the jobs a
runner with these labels may take and the ones already assigned; a job whose
dependencies are unfinished is not in that set. Measured on `forgejo
17.0.1+gitea-1.22.0` on 2026-11-10: a run reported three `blocked` jobs, and
the label-filtered response returned only its one `running` record. `status` `blocked`
is therefore accepted and counted defensively — a server that starts returning
it is not treated as an unknown status — but no live record has been observed
and a deployment cannot qualify against one.

The `labels` query is mandatory, not an optimisation: the server applies no
label filter when it is absent and admits every waiting or running job in the
repository. The adapter sends the worker's bare label names (the part before the
executor suffix, so `strong-ci` for `strong-ci:host`) and reads `null` as an
empty queue, because the server marshals an empty selection — a filter that
matches nothing, or no waiting or running job at all — as `null`. The filter is
a union prefilter, so a job selected by one shared label is still compared
against its complete `runs_on` set above; it never substitutes for that
comparison.

Attempts are deduplicated by `handle`. A retry is a new handle and remains
distinguishable. ci-burst never assigns, requeues or reserves a job, and it does
not promise exclusivity merely because it observed a record. Untrusted values of
the queue response (status, handle) are never echoed in refusal details; an
echoed handle must match a bounded identifier shape or is reported as
`<redacted>`. The registration list has its own rule: see
[Fleet snapshot](observation.md#fleet-snapshot).

### Qualifying live support

`qualification = "fixtures-only"` is the shipped default and blocks `apply`.
To qualify a deployment, the operator must, with an owner-scoped read token:

1. confirm the endpoint returns the shape above for the repository when the
   adapter's explicit `labels` filter is sent — this qualification does not use
   an unfiltered request;
2. observe one known waiting job and one running job, and verify the demand
   classification. Dependency-blocked work cannot be part of this evidence: the
   endpoint does not list it (see § Queue contract);
3. record the evidence with the deployment;
4. only then set `qualification = "live-verified"`.

A changed response shape or semantics needs a new contract identifier, not a
re-declaration. A newer Forgejo version whose response shape is unchanged keeps
the existing identifier — re-qualify the deployment live with `ci-burst plan`
and a canary before enabling `apply`. Correcting how the adapter reads an
unchanged shape does not need a new identifier either.

#### Replayable contract reading

`tests/fixtures/forgejo/contract.json` is the versioned contract reading. It
names the pinned upstream project and tag (`forgejo` `v17.0.1`), the handler
(`GetActionRunJobs` in `routers/api/v1/shared/runners.go`), the response record,
the request variant behind every fixture in `tests/fixtures/forgejo/`, and the
demand, counters, notes or refusal the parser must produce for it. Each fixture
is marked as a shape the pinned handler can emit or as a defensive shape that
only exercises the parser. The manifest states that it is a reading of the
source, not a live observation: no server, request, token or credential produced
it.

The manifest also records the route's authorization: the repository-scoped route
is registered with `reqOwner`, which admits the repository owner or a site
administrator and otherwise answers `403 user should be the owner of the repo`;
an account that can merely read the repository is refused.

`tests/test_forgejo.py` replays every fixture through the real observer and
compares the result with the manifest. The matrix therefore proves the parser's
classification against the pinned contract — including shapes the endpoint does
not emit — and that the adapter always sends an explicit, non-empty `labels`
parameter. It proves nothing about a running server.

Only an isolated operator canary can establish live compatibility: a
repository-scoped ephemeral runner registers, takes exactly one job to
completion and exits, and an idle worker ends at its claim deadline without
taking a job. The canary must record the exact Forgejo server version and the
exact runner version it ran.

Requalification is required when either recorded version changes, or when a
server returns a response shape no fixture pins. A new contract identifier also
needs a new manifest reading. Passing the matrix does not set
`qualification = "live-verified"` and does not re-qualify a server the operator
has not run.

## Worker image and launch template

The image and template are operator-owned prerequisites. ci-burst launches a
pinned template; it does not build images, configure networks or distribute
registration credentials. A person builds the optional warm image with a script
([warm-image.md](warm-image.md#runbook)). A complete setup guide, with the
IAM role, SSM SecureString parameter, network choices and bootstrap, is
[runner-setup.md](runner-setup.md). The controller refuses a template that is not
usable:

- numeric `launch_template_version`, never an alias;
- literal `ImageId`, never `resolve:ssm:` or another indirection;
- `InstanceType` set — the template's type, and the reference type for any
  configured `aws.instance_types` list;
- `InstanceInitiatedShutdownBehavior = terminate`;
- bootstrap `UserData` present (the controller checks presence only and never
  reads, stores or reports its contents).

The repository's [`deploy/runner/bootstrap.sh`](../deploy/runner/bootstrap.sh),
with `[forgejo].base_url` and `[worker].labels` in place of its placeholders, is
the user data of the version a candidate pins: edit it, publish a new template
version and bump the pin together. `scripts/check_prerequisites.py` compares the
pinned version's user data with that result and reports drift, so an edit that was
merged but never published does not pass unnoticed; the controller itself still
checks presence only.

The worker contract the template must implement:

- a repository-scoped ephemeral runner that executes at most one job
  (`forgejo-runner one-job` or equivalent);
- process exit after the assigned job, and exit on bootstrap failure or when
  no job arrives within the bounded claim window
  ([runner-setup.md § The claim window](runner-setup.md#the-claim-window)),
  followed by instance shutdown and termination;
- disposable volumes with delete-on-termination;
- no controller, provisioning or AWS credential on the worker;
- registration credentials acquired through an operator-owned secure channel.
  Inline user data, image layers and logs are not accepted channels, and
  ci-burst never generates or forwards that secret. The pinned runner CLI
  accepts its token only as an argument, so the published bootstrap reads it
  from a `0600` file and shreds that file before the job starts; the exposure
  this leaves to host root and exec auditing, and its bounds, are in
  [runner-setup.md § Threat model](runner-setup.md#threat-model);
- a maximum lifetime that covers image boot, the claim window, one job and a
  failed bootstrap. Ephemeral registration is not an expiry mechanism;
- the job toolchain the deployment's queue needs, not only the runner binary.
  Runner classes differ by architecture and by cost tier, never by which
  packages are installed: a job may be batched onto any runner of its
  architecture, so every image carries the same set the persistent fleet
  provides. `jq`, `promtool`, the pinned node/uv/ruff toolchain, the PostgreSQL
  server binaries and whatever parsers a job invokes are the usual members.

  A missing tool does not reliably fail the job. Depending on the workflow it
  either fails, or skips the checks that needed it and exits green — a green
  result that validated less than it claims. So the requirement lives here
  rather than in a label, and a job keeps its own assertions about what it
  needs; the image is verified rather than assumed.

A candidate may pin its own numeric template version. Every version a candidate
names must satisfy this contract; a template whose `Placement` pins one zone
makes the other candidates ineligible instead of overriding that pin.

Changing the image or bootstrap means a new template version and a
configuration change; an approved version is not edited in place. For a version that
differs only in the image, `worker_image.py promote` makes that change and can undo it
([warm-image.md § Canary and cutover](warm-image.md#canary-and-cutover)).

The controller never deletes a worker image. The snapshot storage of an image is
billed and untracked, so tracked cost does not bound it (see
[Cost tracking and the allowance](costs.md#cost-tracking-and-the-allowance)).
[warm-image.md § Remove old images](warm-image.md#remove-old-images) owns the
retention rule and the command that a person runs.

## Labels

Labels are routing claims, not evidence of hardware, architecture or toolchain
capability. A job label matches a worker label when the two are equal or the
worker label's name part before `:` is equal (for example `homelab` matches
`homelab:host`). The whole job label set must match.

A broad label can also accept jobs outside the intended class. Exclusive burst
routing requires a label only the burst worker advertises, and the operator
must qualify that label against the image and machine before relying on it.

### The routing decision

The worker of the recorded deployment advertises four labels. Each one has one meaning:

- `cloud-ci`: any cloud worker;
- `aws`: the provider. A worker of another provider would carry its own provider
  label instead;
- `strong-ci`: the shared heavy pool;
- `linux-arm64`: the architecture of the image.

Because of the pool label, cloud capacity is extra capacity for the pool that
actually backs up, not a separate island - a `runs-on: strong-ci` job can be
picked up by the burst worker, which is the point of bursting. `cloud-ci`
remains the explicit route: a workflow that asks for it is asking for cloud
capacity specifically, which is what a manual dispatch uses to qualify a
deployment without adding work to the pool. It is not a guarantee that the
qualification job is the one the worker runs — a shared label means the worker
takes whichever matching job Forgejo assigns next.

Both pools see `strong-ci` demand, and that is intended. It has consequences an
operator must budget for:

- the controller counts `strong-ci` demand, so it launches when the pool is busy
  rather than only when someone dispatches. Each launch reserves the configured
  maximum price × lifetime against the window, so a busy day consumes the
  allowance faster than a dispatch-only deployment would; the window guard is
  what stops it, and it refuses rather than overspending;
- a job the worker takes can fail if the worker or its network does. Forgejo
  records that failure like any other and the job can be re-run; nothing about
  the label makes the job less safe to run, because the worker runs the same
  repository code as the pool;
- the worker's own labels decide what Forgejo may **assign**, while
  `[worker].labels` in the deployment decides what the controller **counts** as
  demand. The bootstrap takes its labels from the same list
  ([runner-setup.md § Worker bootstrap](runner-setup.md#worker-bootstrap)), and
  `check-prerequisites` reports a published version with other labels; such a mismatch
  either launches for work the worker cannot take, or misses work it could.

Complete-label-set matching is a subset check, so a job whose `runs_on` is a
subset of the worker's labels is eligible — including a job that asks only
`[strong-ci]` or only `[linux-arm64]`. That is consistent with sharing the pool
label. It also means a workflow that asks for a label the worker does not
advertise stays waiting for another runner, and no label match proves anything
about capability.

Because the toolchain is part of every image, the labels a job names are
expected to say *where* it runs, not *what is installed*: a pool or arch label
must never be the mechanism that keeps a job away from a runner whose image is
missing a package. An image that lacks part of the queue's toolchain is a
runner-baseline defect, fixed by changing the image, and routing around it hides
the defect for as long as the label holds.

Accepted risk, stated plainly:

- a job that names only labels the worker advertises, and needs a capability the
  image lacks, may fail at run time **or may appear to succeed while producing
  the wrong artifact** — a host-architecture selection is the obvious example,
  and labels cannot detect it. Qualification of the image for the job class, and
  assertions inside the job, are the mitigations; neither the label match nor the
  controller verifies what a job produces;
- a worker that dies mid-job takes that job down with it. That is a failed run,
  not a wrong result, and it is why the burst label stays available for
  workloads that should only ever run on cloud capacity;
- a label change on a running deployment is a coordinated change, not one edit.
  A label that the controller counts and a worker does not register commits cost
  to a job that the worker cannot take. To add a label, give each pinned template
  version, also one pinned by a single zone candidate, a new version filled with
  the new list, and canary each new version. The operator then puts the same list
  in `[worker].labels` and moves every pin to its new version in one edit. The
  pins move by hand, because
  [`promote`](warm-image.md#canary-and-cutover) refuses a bootstrap change. Only then
  use the label in `runs-on`. To remove a label, first stop its use in `runs-on`,
  then do the same steps with the shorter list.
  This section and the deployment example record the set.
