# Proposal

## Why

About 15% of workers end their claim window without a job. In one deployment
that was about 400 of 2,700 workers in 7 days. Each of them leaves an ephemeral
runner registration with the status `offline`. Forgejo 17.0.1 removes an
ephemeral runner only after it ran a job, so these registrations stay for good.
The rate was 60 to 80 new registrations a day. The fleet snapshot reported
`offline_registrations` 257 on one day and 472 four days later.

Two effects follow (GitHub issue #149, item 3):

- The runner list grows without bound. Forgejo returns every registration in
  one unpaged response, so a bounded reader eventually overflows.
- An alert on offline runners over the same scope is permanently true, so it no
  longer detects a real outage.

## What Changes

- `apply` gains one bounded Forge mutation: it deletes the registration of a
  worker that it knows has ended. `plan` stays read-only and reports what it
  would delete.
- The match is exact. The controller records the runner name of each worker
  while the provider still lists the instance. It deletes a registration only
  when the name equals a recorded name, the recorded instance has a final
  provider state, the registration is ephemeral and the registration is
  offline. It never deletes by age.
- The runner read keeps the registration `id` and `name`. Today it discards them,
  and a delete needs both.
- The controller re-reads the registration immediately before the delete. A
  `404` counts as already removed.
- A per-pass cap limits the deletes. The apply result and a metric report the
  deleted, skipped and failed counts. A refused or failed delete never blocks
  admission and never fails the pass.
- The cleanup is opt-in. It needs a second Forgejo credential, read from its own
  environment variable. Without that variable the behaviour is today's.
  Configuration refuses a cleanup token variable that equals `forgejo.token_env`.
- The `bounded-operation` requirement "Observation is the default" is modified to
  name this one mutation.
- Registrations from before names were recorded are out of scope for the
  automatic path. An operator procedure handles them (stage 4 of the tasks).

## Impact

- The new credential is a write credential on the controller host. Forgejo has no
  runner-only scope. The least scope is a dedicated Forgejo user that is an
  administrator of the one CI repository only, with a token that holds
  `write:repository` and nothing else. The code limits the blast radius (see
  the threat model in `design.md`).
- A registration of a worker that ended without a claim is removed one or more
  passes after the controller sees the instance end. It is not removed at once.
- No change to admission, price, budget, reservation, expiry, the reaper, the
  queue read or `export`'s read-only stance toward the forge.
- A ledger column for the recorded runner name is added. `apply` is the only
  writer of the ledger, as before.
- Source work and operator work are separate. Creating the Forgejo user and
  token, rendering the token on the controller host and enabling the cleanup are
  operator steps and not source tasks.

## Non-goals

- Deleting a registration by age or by status alone.
- Using Forgejo's `[cron.cleanup_offline_runners]` task.
- Reusing the read-only queue token for the delete.
- Per-launch runner creation through the API (item 1 of the issue). This change
  does not depend on it and does not block it.
- A bootstrap change.
- Automatic cleanup of registrations whose worker predates the recorded names.
- Deleting a persistent (non-ephemeral) runner under any condition.

## Differences from the issue

- The issue suggests matching by name or by two observations over time. This
  change takes the name match only. Age rules need state that the list rows do
  not carry.
- The issue lists the `idle` status refusal as a prerequisite. The
  `fleet-observation` specification already accepts `idle`, so this change does
  not repeat it.
