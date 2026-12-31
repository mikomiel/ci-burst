# Admission

Part of the [operator contract](operations.md).

## Fleet size and fan-out

Admission is demand-driven. One tick computes a batch size from three bounds:

```
launches = min(max(0, waiting jobs - recent launches), free slots, affordable workers)
```

- **Waiting jobs** is the eligible demand in the qualified queue observation.
- **Recent launches** is the number of owned operations in the state `starting`
  or `running` that were created less than `controller.claim_grace_seconds` ago.
  Each one covers one waiting job, so only the demand it does not cover is
  requested (§ Claim grace below).
- **Free slots** is `controller.max_instances` minus the non-terminal owned
  operations in the ledger. An intent, starting, running, terminating or
  uncertain worker occupies a slot; a terminal or failed one does not.
- **Affordable workers** is `(allowance - committed) // per_launch` for the
  current anchored window, with `committed` and `per_launch` as defined in
  [Cost tracking and the allowance](costs.md#cost-tracking-and-the-allowance).

An operator pause waits with `paused`, and a pause state that cannot be read waits with
`pause_unreadable`, before each check below. No price or template is read and no intent is
written.

A zero bound is not an error. No free slot waits with `slot_busy`, no demand waits
with `no_runnable_demand` (or `queue_wait_not_reached` when every eligible job
is still inside `min_queue_wait_seconds`), demand that recent launches already cover waits with
`awaiting_claim`, repeated futile launches refuse with `recent_launches_futile`
([Futile launch hold](troubleshooting.md#futile-launch-hold)), and no affordable worker refuses with
`budget_allowance_exhausted`. When the allowance allows fewer launches than both
the uncovered demand and the free slots, the batch is capped and the decision
carries the `budget_capped_batch` note. `plan` reports the same `demand`,
`recent_launches`, `free_instances` and `launch_count` that an `apply` would use,
when the ledger matches the provider inventory.

Each worker in a batch has its own launch intent, ledger operation, frozen
request, client token and reservation. A batch is not one admission with several
instances: every worker can be resumed, reconciled, expired and charged on its
own.

With [`aws.prefer_cheaper_by_percent`](configuration.md#prefer-a-cheaper-type)
above `0`, a clearly cheaper type can move to the front of the pool list before
the batch starts. "First type" below means the first type of that list.

The launch order rotates the eligible pool list cyclically by the worker index,
inside the first eligible type's block, so a batch starts at successive pools of
that type and wraps: four workers over two zones start A, B, A, B. Rotation
spreads workers across the ordered zones; it is not a capacity guarantee, and a
later instance type is reached only by a definite capacity rejection, never by
batch spread. A rotation that starts inside the first type stays there until
that type's pools are exhausted. If no zone of the first type has fresh price
evidence, the batch stops with `spot_price_stale` rather than starting a later
type. Without a configured list each candidate keeps its template version's
type and the batch rotates across every eligible candidate.
Each worker starts at the first pool in its rotation whose quote is
still fresh, records the earlier pools as `skipped` (`spot_price_stale`), and
walks its own pool order only on a definite capacity rejection.
A pool rejected for capacity is left out for the rest of that pass, so later
workers rotate over the remaining pools and the next pass tries it again.

The worker contract stays one job per worker. An idle worker polls for a task
during its claim window, then prints `STEP claim-timeout`, shuts down and
terminates. The claim window is the expected end of an idle worker, not a bound:
a poll that hangs is ended only by the job timeout and the instance lifetime, and
a failed shutdown or a provider fault only by the instance lifetime and by
expiry cleanup. A worker that boots from an earlier template version has no
claim window and waits for one job until the job timeout or its maximum
lifetime. A reservation prices the full configured lifetime, and its forward
commitment is released only when the worker settles, so an idle worker keeps its
worst case committed for as long as it lives, and money already spent is never
refunded. Fan-out therefore trades committed allowance for readiness: N workers
can take N jobs at once, and a worker that never gets a job is expected to end
soon after its claim window but can still cost up to its configured lifetime.

If any worker in the batch ends in anything other than an accepted launch, the
controller stops the batch and leaves the workers already launched in place. It
does not terminate them to make the batch uniform.

The pass deadline is checked before each worker is committed. If it passed while
an earlier request was in flight, the batch stops with `pass_deadline_exceeded`,
`phases_deferred` names `launch` and no further operation is created: the
decision is `launched` when a worker already launched, otherwise `refused`. The
next capacity fallback of a worker is not sent after the deadline either; its
operation is then `failed` and its slot is free. A later worker
with no fresh candidate stops the same way with `spot_price_stale`.

Lowering `controller.max_instances` below the number of live owned workers never
terminates anything. New admission waits with `slot_busy` and the decision
carries the note `above_configured_limit` until enough workers finish on their own
lifetime; expiry cleanup remains the only owner of termination. Observation
reports the same condition and keeps reading the draining workers' consoles, so
the drain stays visible while it lasts.

### Claim grace

A job stays `waiting` until a worker claims it, and a worker needs time to boot,
register and poll. Without a bound, every tick would launch another worker for the
same job, up to the free slots. Forgejo reports no link between a worker and a
job, so the controller uses time: each recent launch covers one waiting job for
`controller.claim_grace_seconds` (default `300`, the claim window of the worker
bootstrap; range `60..1800`; there is no off value).

- Only an owned operation in the state `starting` or `running` covers a job. A
  `terminating` operation is shutting down and will not claim one, but it still
  occupies a slot until it is terminal; an `intent`, `uncertain`, `terminal` or
  `failed` operation covers nothing.
- The age is the controller clock minus the `created_at` in the ledger, and the
  launch covers a job only while that age is less than the grace. A restart
  neither forgets a launch nor extends its grace.
- When no demand is left uncovered the decision is `wait` with `awaiting_claim`
  and a `launch_count` of `0`, and no launch intent, reservation or instance is
  created. `slot_busy`, `no_runnable_demand` and `queue_wait_not_reached` keep
  precedence and still report `recent_launches`.
- Every decision that admission computes reports `recent_launches`, the number it
  counted. A result that ends before admission computes a decision (an owned-state
  discrepancy, an invalid state, a changed scope or a refused observation), and a
  deadline deferral that holds no decision, need not carry one.
- After the grace, a job that is still waiting can get a new worker. That is the
  recovery path for a worker that failed its bootstrap or never registered; the
  replacement stays inside the slot limit and the allowance. When the three most
  recent finished workers all ended that way, the futile launch hold stops the
  replacement until their evidence ages out ([Futile launch hold](troubleshooting.md#futile-launch-hold)).

The grace does not change the slot limit, the allowance or the price checks, and it
matters only when `controller.max_instances` is above `1`: one slot already stops a
second launch while a worker is outstanding. It is an estimate, not proof that a
worker is healthy. A launch that has already taken its own job still covers one
waiting job until the grace ends, so a job that becomes runnable in that time can
wait up to the grace for its own worker. The grace starts when the ledger row is
created and the worker's claim window starts at registration, so the grace ends
earlier by the boot time, and a job that a slow-booting worker was about to claim
can get a second worker, which ends at its own claim deadline. That costs one
extra short-lived worker per lost race, bounded by the slot limit and the
allowance.

`plan` reads the ledger and the current queue and, when a launch is still possible
after the waits and the hold, the launch template and Spot prices. It reads no
instance inventory and does not resume or reconcile. It can show a
launch for a job that `apply` holds back while an operation has no instance, and
it counts a stored `starting` or `running` operation that reconciliation would
turn into `terminating`, until the next `apply` reconciles the row.

## Launch decision and capacity fallback

`plan` reports every configured candidate in order, each with the zone, subnet,
template version, eligibility and the Spot quote used for it when one was read,
plus the `selected` candidate. A candidate is `skipped` with a stable reason
(`spot_price_unavailable`, `spot_price_stale`, `spot_price_wrong_scope`,
`spot_price_above_cap`, `template_placement_mismatch` or
`template_bootstrap_missing`); when none is eligible the decision is `refused`
with those reasons and `no_eligible_candidate`. A definite provider refusal of a
price read skips only that candidate: it carries `spot_price_unavailable` and the
provider's answer as `refusal`. When no candidate is eligible, the result carries
the first of these answers as its own `refusal`. An unclear answer (expired
credentials, throttling, a timeout) refuses the whole plan with
`spot_price_unavailable`, because a launch could lose its response in the same
way. A configured template version that
cannot be read or is unusable refuses the plan with `template_unusable` and
`template_error` rather than dropping that candidate.

A futile launch hold ([Futile launch hold](troubleshooting.md#futile-launch-hold)) is decided before the first template
read. A held decision therefore carries no candidates, no `selected` candidate
and no budget.

`apply` admits each worker of a batch on its own
([Fleet size and fan-out](#fleet-size-and-fan-out)). Within one worker, if the
provider definitely rejects the selected pool for insufficient capacity
(`InsufficientInstanceCapacity`), that rejection proves no instance was created,
so that admission advances to the next eligible pool in order — at most once per
pool — and a success ends the walk. Every attempt sends `MinCount = MaxCount = 1`,
so no fallback and no batch can produce a second instance for one worker. Before
each worker and each advance the controller re-reads the clock: the pool's Spot
quote must still be within `price_max_age_seconds` and the pass deadline must
not have passed. A pool whose evidence expired is recorded as `skipped`
(`spot_price_stale`), not frozen or sent, and the next remaining pool is
considered. The result reports a `launches` array with one entry per admitted
worker (`operation`, `instance_id`, `zone`, `instance_type`, `reservation`,
`decision`, `attempts`). Each entry's `zone` and `instance_type` are the pool
that actually accepted that worker, so a capacity fallback is not reported under
the original choice, and its `attempts` carries that worker's own ordered
outcomes (`capacity_rejected`, `accepted`, `rejected`, `uncertain` or
`skipped`). The
top-level `operation`, `instance_id`, `expires_at` and `reservation` are the
first launch's values, so a one-worker deployment reads the shape it did before;
the top-level `attempts` is the ordered outcome list of the first launch, or of
the step that stopped the batch. `selected` remains the batch's first choice, so
the accepted attempt is the placement that actually launched.

No other failure falls through: a non-capacity definite rejection keeps today's
`launch_failed` behaviour, and an uncertain response keeps the operation
outstanding. If every pool is rejected for capacity the operation is
`failed` — its slot is free again — the queue stays unserved, and the result
carries the stable `capacity_exhausted` reason plus the final provider refusal.
If the remaining pools' price evidence expires during the attempt, the
operation is also `failed` with its slot free and the stable `spot_price_stale`
reason, and no new admission or reservation is created. Nothing is reported as
launched.
