# Identities, scheduling and rollback

Part of the [operator contract](operations.md).

## Identities

Use two routes, both machine identities; never copy a human login cache and
never place credentials on a worker.

- **Scaling identity**: read instance, template, Spot-price and Spot-request data;
  launch up to the configured fleet size, only as tagged Spot instances from the
  template's image; create the ownership tags; request termination.
  [deployment.md](deployment.md#3-create-the-identities) owns the
  example policy and its limits; an operator applies it.
  It needs no IAM administration, image creation, VPC construction or secret
  access.
- **Cleanup identity**: describe and terminate owned instances only. It must
  work without Forgejo, without the scaling database and without launch
  permission.

Scope resource permissions to the deployment's tags where the provider
supports it, and review the policy before a pilot. The controller never
creates IAM resources, networks, images or bootstrap-secret infrastructure.

## Scheduler, cleanup and rollback

Run `apply` from an external scheduler. Schedule `reap --apply` separately,
outside the scaler's process and host failure boundary, and test it while the
scaler is stopped. A `reap` command in the repository is not evidence that this
path is deployed.

Three different times bound one admission pass:

- `controller.pass_deadline_seconds` (30..290, default 240) is the
  controller's own budget for one `apply` pass. It is a cooperative deadline
  checked between phases and before each provider read; the AWS client adds a
  connect (10 s) and read (30 s) transport timeout, which bounds a transport
  step and not a whole response. When the pass budget is reached, the
  remaining phases are deferred and the pass reports `refused` with
  `pass_deadline_exceeded` and `phases_deferred`; it does not send an expired
  intent or a stale quote. A batch ends between two launches, never inside one,
  and reports `launched` when it launched a worker. A call already in flight can
  return after the budget; the next check reports the overrun.
- `TimeoutStartSec=300` on the shipped apply unit is the outer systemd bound.
  It covers the container start, the pass budget and the call in flight when the
  budget ends. A stalled AWS call can take 40 seconds, and a stalled queue read
  can take longer than `forgejo.timeout_seconds` (default 10), which bounds each
  transport step. The default budget of `240` leaves room for them. Keep
  `forgejo.timeout_seconds` near its default: a read can wait for it more than
  once. A budget near the maximum of `290` does not: systemd can then
  kill the unit before the controller prints its result. A later pass resolves
  an intent that such a pass wrote. For a budget above `240`, raise this timeout
  too.
- `aws.max_lifetime_seconds` is the worker instance's own lifetime, not the
  pass duration. `apply` admits only when it is `3600`, the value that the
  worker bootstrap arms for its shutdown and its job bound, so the expiry tag
  and the cost reservation of a new worker use the bootstrap's duration (#138).
  Another value makes the controller refuse `apply` with
  `WORKER_LIFETIME_MISMATCH` before it takes the writer lock or opens the
  ledger; `reap`, `status`, `export` and `plan` keep working, so set
  the value to `3600` and admission resumes. `apply` also refuses to send some
  unresolved intents again, for their recorded lifetime or their age
  ([Durable state and ownership](state.md#durable-state-and-ownership)).

`reap`, `status` and `export` keep their existing behaviour and do not take the
pass deadline. `reap --apply` runs from its own unit and timer on the cleanup
host, so expiry cleanup survives an `apply` pass that defers or a scaler that
is stopped.

Rollback order:

1. stop admission (disable the `apply` schedule) — immediate;
2. keep expiry cleanup running;
3. inspect `status` and the ledger;
4. terminate only proven owned resources and confirm their terminal state;
5. revert source through a reviewed change; do not rewrite published history.

Stopping cleanup is not part of rollback.
