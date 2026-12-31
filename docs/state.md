# Durable state and ownership

Part of the [operator contract](operations.md).

One SQLite ledger records operation identity, frozen request, request hash,
client token, expiry, reservation, the instance id, the verified AWS scope
(Region and account) and the deployment carried by the frozen request's
`ci-burst:deployment` tag. A process-wide file lock
admits exactly one writer; a second writer refuses before any cloud mutation.
The supported topology is one deployment, one controller host and one ledger
copy. Tags are ownership metadata, not a distributed lock.

Versions up to 0.26.0 could leave a new ledger half created when its first
initialization was interrupted, and `apply` then refuses with
`STATE_UNREADABLE`. If the file has schema version 0 and `operations` holds no
row, stop `apply` and move the file away.

The lifecycle is `intent -> starting -> running -> terminating -> terminal`,
with `uncertain` for a lost launch response and `failed` for a definite first
refusal. Intent is committed before the launch request. A lost response is
resolved by discovering instances tagged with the operation id, never by
allocating a replacement operation. While an intent has no confirmed instance,
the next apply resumes that **same** frozen request and client token; EC2
idempotency makes the retry safe. A rejected **retry** keeps the operation
uncertain, because rejecting the retry does not prove the original request
created nothing. Only a definite rejection of the first attempt may release that
worker's slot, and ambiguous provider errors stay uncertain.

The frozen intent names the candidate currently being attempted. A definite
capacity rejection is the one case that may replace it: the same operation
advances to the next ordered candidate, replacing the frozen request, its hash
and its own client token while keeping the operation id, admission window and
reservation. A changed placement needs its own idempotency token because one
token cannot describe two requests. A resumed intent is retried exactly as
frozen and never falls through, because a rejected retry cannot prove the
earlier request created nothing.

Five checks refuse rather than launch: an unresolved intent older than the
24-hour client-token validity, an intent whose configured lifetime has already
elapsed, an intent whose recorded admitted lifetime differs from the
configured `aws.max_lifetime_seconds`, or that records none because the row
predates ledger schema 5 (#138), an intent written more than 900 seconds
ago (#222), and an intent whose stored request text does not have its stored
hash (#238). Each intent stores the lifetime it was admitted under, so the
mismatch refusal does not infer it from `expires_at` and `created_at`. All five keep the unresolved
ownership and block admission while they remain unresolved: a later reconciliation that finds the instance settles the row, and otherwise an operator closes it with [`close-intent`](troubleshooting.md#close-an-unresolved-launch). When more than one launch intent is unresolved,
`apply` retries them in creation order and stops at the first intent whose age
exceeds the client-token window or the 900-second bound, whose lifetime elapsed or differs, whose
request does not have its hash, or whose retry is not accepted. Intents after the deciding one are not sent and retain their existing
ledger state for the next apply.

The fourth bound exists because the expiry tag and the worker's own lifetime
start at different times. The tag is frozen when the intent is admitted, and
the same client token must carry the same request, so a resume cannot
recompute it. The worker arms its lifetime when it boots. A late send
therefore leaves a tag that ends before the worker's own deadline, and
`reap --apply` could terminate the worker while a job still runs (#222). The
bound caps the intent's age: the time from the write of its row (`created_at`)
to the moment that `apply` checks it. The bound leaves room for a resume
in a later pass after an uncertain send (one timer interval plus a full pass
deadline, under six minutes). An intent exactly 900 seconds old is still
sent; only a greater age is refused, with `unresolved_intent_lifetime_short`.

The bound is not a hard cap on the lifetime that a late tag takes from the
worker. `apply` computes the expiry once, when it admits a batch of launches,
and every row of the batch freezes that value, but each row is written later,
after the requests of the workers before it. The tag therefore ends before the
worker's own deadline by the sum of three times: the intent's age at the resume
check (at most 900 seconds), the time from the batch's expiry basis to the
row's write, and the time from that check until the worker boots, which
includes the send itself. Only the first of them is bounded by this check, so
the loss can exceed 900 seconds.

No controller outage is needed to reach the fourth bound: each later pass that
ends uncertain leaves the intent unresolved, so its age keeps growing.
Reconciliation runs before the resume on every pass. `apply` refuses every pass
on its own; keep cleanup running and do not edit or delete the row.

The fifth check protects the budget, not the idempotency: EC2 itself refuses a
changed request under a client token that it has already seen, but it accepts one
under a token that it has not seen, at whatever `MaxPrice` the text now holds.
The check runs last, so an intent that an earlier check refuses keeps that
reason. It does not find an edit that changes the request and the hash
together. A row with an instance and such a mismatch is not refused; it commits
no less than [its stored reservation](costs.md).

Every attempted intent produces one `resumes` record in creation order. A
record's `expires_at` and `reservation` always come from the durable operation,
whatever the outcome; `instance_id` is `null` until a launch is confirmed, and
`refusal` appears only for an uncertain retry:

| `decision` | `reasons` | `instance_id` | `refusal` | `expires_at` / `reservation` | `attempts` |
| --- | --- | --- | --- | --- | --- |
| `resumed` | `[]` | confirmed instance | absent | from the operation | `[]` |
| `uncertain` | `[]` | `null` | provider refusal | from the operation | `[]` |
| `refused` | `["unresolved_intent_expired"]` | `null` | absent | from the operation | `[]` |
| `refused` | `["unresolved_intent_lifetime_elapsed"]` | `null` | absent | from the operation | `[]` |
| `refused` | `["unresolved_intent_lifetime_mismatch"]` | `null` | absent | from the operation | `[]` |
| `refused` | `["unresolved_intent_lifetime_short"]` | `null` | absent | from the operation | `[]` |
| `refused` | `["unresolved_intent_request_damaged"]` | `null` | absent | from the operation | `[]` |
| `wait` | `["paused"]` or `["pause_unreadable"]` | `null` | absent | from the operation | `[]` |

Every record also carries `operation`. The top level carries the deciding
intent's `operation`, `decision`, `expires_at` and `reservation`; its
`instance_id` appears only when that intent was confirmed, its `reasons` only for
the five refusals and the pause above, and its `refusal` only for an uncertain retry. The top
level carries no `attempts` field, and a resume sends one frozen request, so a
record's `attempts` is always empty.

The EC2 client is built without the SDK's transparent retries, so one recorded
provider call is one HTTP attempt; the controller's own resume is the only
retry of a launch. Admission, quote freshness and the lifetime are evaluated
against the clock **after** the synchronous Spot-price read, so a slow provider
call cannot commit an already-expired intent or extend stale price evidence.

Termination is confirmed only by the provider reporting `terminated` (or by the
instance record disappearing after the provider's visibility window).
`shutting-down`, `stopping` and `stopped` keep the operation outstanding and its
slot occupied. Expiry cleanup terminates only an instance that is both
present in the current owned inventory and carries a valid, expired expiry tag;
a ledger id alone is not permission to terminate.

If a confirmed instance disappears from a by-id read, the operation stays
outstanding until EC2's retained-visibility window has elapsed; a recent
`InvalidInstanceID.NotFound` is not treated as immediate proof of termination.

The scope is part of ownership. `apply` resolves the account with
`sts:GetCallerIdentity` over the **same SDK session** that reads and launches
EC2, so identity and inventory cannot resolve different credentials; it refuses
with `SCOPE_CHANGED` while any outstanding operation belongs to another Region,
another account or another deployment; an inventory from a different scope can
never establish that such an operation terminated. The deployment is read from
the frozen request's `ci-burst:deployment` tag, so changing `deployment` in the
configuration while any operation is nonterminal is an explicit refusal, not a
resume: the frozen request, its hash, its token and its tags stay untouched, the
operation keeps its recorded state, and the discrepancy payload names the
recorded `deployment` without printing the frozen payload or a secret. A row
with no readable deployment tag is unbound, because the controller never writes
one. `plan` performs the same Region and deployment checks without an AWS call.
Resolve or clean up the outstanding operation in its original scope before
changing the credential route or the deployment name.

Terminal and failed rows are history and settled cost, not a scope claim. A
ledger may serve a new deployment once every row is terminal or failed
(drain-and-retain): the new deployment's operations append their own rows while
the old rows keep their state, request, hash and reservation. Do not delete a
ledger or its rows to change the name.
An unclassified provider or response-parsing exception is uncertain, never a
definite failure, because it can occur after the service accepted a request.

The owned inventory is read across every `DescribeInstances` page. An inventory
that cannot be completed, an instance whose operation is not in the ledger, a
terminal operation that still owns a live resource, and two live instances for
one operation all block new admission. Lingering `terminated` records are not
ownership claims and do not block.

Observation opens the ledger read-only. It never creates, initializes or
migrates the file; an existing but uninitialized, unsupported or corrupt ledger
makes `plan` refuse instead of computing free slots from zero consumption. The
ledger uses a rollback journal so a read-only observation creates no
`-wal`/`-shm` side files. The state path is converted to an escaped file URI
before it is opened read-only, so a filename containing URI metacharacters
cannot select another file.

Every launch carries `ci-burst:managed`, `ci-burst:deployment`,
`ci-burst:operation` and `ci-burst:expires-at` tags. Discovery and cleanup
select only that scope; an instance with missing, foreign or contradictory
ownership is reported, never terminated. A **live** owned instance whose
`ci-burst:operation` tag names no ledger operation blocks new launches: it may
be spending money nothing accounts for, and an operator has to look. A
**terminated** instance in that same position — a real operation id the ledger
never recorded — is reported under `slot.ignored_discrepancies` and blocks
nothing: EC2 keeps listing a terminated instance for about an hour, and
refusing launches until then would disable the burst after every legitimate
termination the ledger did not record. An instance whose operation tag is
missing or `pending` is a different case and still blocks, terminated or not,
because nothing says which operation owned it.
