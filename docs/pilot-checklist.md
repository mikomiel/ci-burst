# Pilot checklist

This checklist is a preparation record, not authorization. Creating cloud
resources, changing IAM or network configuration, publishing an image or
running a pilot needs a separate operator decision with cost, lifetime and
cleanup bounds.

## 1. Image and template

- [ ] Image builds the pinned runner and the job toolchain the queue needs.
- [ ] On a launched worker, the recorded toolchain check passes as the job user
      and fails on any missing command — a loop, not a multi-argument
      `command -v`, which can succeed when only one name resolves:
      `for t in jq promtool uv ruff node /usr/lib/postgresql/*/bin/postgres /usr/lib/postgresql/*/bin/initdb; do command -v "$t" >/dev/null || { echo "MISSING $t"; missing=1; }; done; test -z "${missing:-}"`.
      Include the PostgreSQL **server** executables rather than `psql` alone,
      and check the pinned versions the persistent fleet declares. A missing
      tool is an image defect to fix in the image, never a reason to route the
      job elsewhere.
- [ ] The worker emits a Bash AST using the exact parser path.
      As the `runner` job account, run `set -o pipefail` in Bash, then run:
      `printf '%s\n' ':' | /usr/bin/shfmt --to-json -ln bash | jq -e '.Type == "File" and .Stmts[0].Cmd.Type == "CallExpr"'`.
      `:` is parser input, not a command for the shell to execute.
- [ ] Template version is numeric and points at a literal, immutable image id.
- [ ] `InstanceType`, architecture and memory suit the intended job class.
- [ ] `InstanceInitiatedShutdownBehavior = terminate`; disposable volumes
      delete on termination.
- [ ] Bootstrap registers a repository-scoped ephemeral runner, polls for a task
      in a bounded claim window, runs at most one job, exits after it, and also
      exits on bootstrap failure and when the claim window passes without a job.
- [ ] Maximum lifetime covers image boot, the claim window, one job and a failed
      bootstrap.
- [ ] The claim window is qualified live before the template version that
      carries it is set in the deployment, with every check in
      [runner-setup.md § The claim window](runner-setup.md#the-claim-window)
      ("Qualify it live before you enable it"): a bounded launch with no job
      queued ends with `STEP claim-timeout` and then `bootstrap exiting rc=0`, a
      launch that claims a job ends with the `completed` one-job marker, and the
      empty-poll, registration, forged-message and surviving-process checks pass
      on the pinned runner.
- [ ] The worker holds no controller, provisioning or AWS credential.
- [ ] Registration credentials arrive through an operator-owned secure channel —
      not user data, image layers or logs. The pinned runner CLI accepts its
      token only as an argument, so the bootstrap reads it from a `0600` file and
      shreds that file before the job starts.

## 2. Labels

- [ ] Every advertised label is qualified against the image and machine.
- [ ] The routing decision is recorded in `operations.md` § "The routing
      decision", including which labels the worker shares with the persistent
      fleet and the accepted risk of that overlap.
- [ ] A job with the burst label completes on the burst worker, a job with the
      shared pool label can be assigned to it, and a job requiring a label the
      worker does not advertise does not.

## 3. Forgejo contract

- [ ] An owner-scoped read token can call the runner-jobs endpoint.
- [ ] One waiting and one running job classify correctly in a `plan` run
  (dependency-blocked work is not listed by the endpoint)
      correctly in a `plan` run.
- [ ] `qualification = "live-verified"` is set only after that evidence is
      recorded with the deployment.

## 4. Capacity, quota and network

- [ ] The Region and every configured pool (instance type × availability-zone
      candidate) has Spot capacity; the account's Spot quota covers the
      configured `controller.max_instances` workers.
- [ ] The worker reaches the Forgejo endpoint over the approved path; TLS
      verification is on and no redirect is followed.
- [ ] Egress from the worker is limited to what the queue needs; the worker
      cannot reach unrelated private networks.
- [ ] Every configured instance type produced one **registered** worker in a
      canary run, and every configured candidate was exercised at least once; a
      pool that produced none was removed, not merely configured.
- [ ] When the worker subnets route through a router instance, its boot
      configuration forwards every candidate subnet CIDR, and it still does
      after a reboot ([router.md](router.md)).

## 5. Identity, limits and state

- [ ] Scaling and cleanup use separate machine identities with the reviewed
      scopes; neither is a copied human login cache.
- [ ] `max_spot_price`, `max_lifetime_seconds`, `controller.max_instances`,
      `window_seconds`, `allowance` and `non_compute_allowance` are reviewed for
      the pilot, and the allowance covers the admitted batch size.
- [ ] The ledger path is on durable local storage with the writer lock proven.
- [ ] The scheduler runs `apply`; a separate scheduler runs `reap --apply`
      outside the scaler's failure boundary, and that path was tested while the
      scaler was stopped.

## 6. Ownership and cleanup evidence

- [ ] A plan reports the exact template, Region, ordered pools, selected pool,
      tracked spend and forward commitment.
- [ ] A launched worker's readback shows all four ownership tags and the expiry.
- [ ] A refused or denied cleanup stays visible and does not free its slot.
- [ ] The operator knows that an accepted termination request is not confirmed
      removal and that residual charges may remain.

## 7. Rollback

- [ ] Disabling the `apply` schedule stops admission without touching cleanup.
- [ ] Owned resources can be identified from tags alone for cleanup.
- [ ] Reverting the source is a reviewed change, not a history rewrite.

## 8. Acceptance

- [ ] One comparable job completed and its cost was recorded against the
      tracked cost and the operator's expectation.
- [ ] Abrupt instance loss was reconciled; Forgejo, not ci-burst, decided the
      job result.
- [ ] No On-Demand fallback, automatic retry or manufactured success occurred.
