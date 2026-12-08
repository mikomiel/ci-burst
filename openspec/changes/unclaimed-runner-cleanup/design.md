# Design

## Decision

`apply` deletes the Forgejo registration of a worker that it knows has ended. It
does so in one new step after the fleet snapshot. The step matches on a runner
name that the controller recorded for that worker while the provider still
listed the instance. It never matches on age.

The step can only remove a registration that this controller created for an
instance that is gone. It cannot launch, extend, or spend.

## Terms

| Term | Meaning |
|---|---|
| Recorded name | The runner name `burst-` plus the first label of the instance's private DNS name, stored in the ledger row of the operation while the provider lists the instance. |
| Ended | The ledger operation is terminal and the provider reported a final state (`terminated`) for its instance. |
| Candidate | A registration whose name equals the recorded name of an ended operation and of no live one. |
| Cleanup credential | The second Forgejo token, read from its own environment variable. |
| Cap | The maximum number of delete attempts in one pass. |

## Why the name is the key

The bootstrap registers with `--name "burst-$(hostname)"`. The EC2 default
hostname derives from the private address. No stored key links a registration
to an ended instance today. The ledger and the export record keep the instance
identifier only.

The registration rows carry no timestamp. An ephemeral and offline row can be a
registration that was just created and has not connected. Only an exact match to
an instance that is known to have ended separates the two.

The derivation covers both EC2 hostname types. With `ip-name` the first label of
the private DNS name is `ip-<a>-<b>-<c>-<d>`. With `resource-name` it is the
instance identifier. Both equal what `hostname` returns on the worker. The code
stage checks the rule against one real instance.

The name must be captured while the provider still lists the instance. The
provider drops a terminated instance from its listing after a while. This is a
prerequisite and is the first source task.

## Where the name comes from

| Source | Verdict |
|---|---|
| The private DNS name from the provider read that `apply` already makes for owned instances | Taken. It is trusted provider data. |
| The hostname in a console line (the Spot interruption marker) | Declined. The console is untrusted after a worker accepts job code. |
| The registration list itself | Declined as a source. A name there is attacker-influenced input and is only compared, never trusted. |
| A name derived from the instance identifier | Declined. The private DNS name's first label covers both hostname types without a branch. |

## The flow

One pass, after the decision and the fleet snapshot:

1. Skip the whole step unless the cleanup credential is configured and the
   pass has time left (see `bounded-operation`: the pass deadline).
2. Take the registration list that the snapshot read returned. It now carries
   `id`, `name`, status and the ephemeral flag.
3. Build candidates: ephemeral, `offline`, and a name equal to the recorded name
   of an ended operation. A name that appears twice in the list, that a live
   operation recorded, or that derives from any instance that is not in a final
   state, is skipped. Several ended operations may share a name, because private
   addresses are reused; each of them ended, so that is no doubt.
4. Order candidates by id and take at most the cap. The default cap is 20. The
   configuration refuses a cap above 100.
5. For each, re-read the registration with one `GET
   /repos/{owner}/{repo}/actions/runners/{runner_id}`. It sits beside the DELETE
   behind the same token check. Delete only when the re-read still shows
   the same id, the same name, ephemeral and `offline`.
6. Count `deleted`, `skipped` and `failed`. A `404` on the re-read or the delete
   is `deleted` (already removed).

An `active` or `idle` re-read is a skip. A registration of an ended worker can
look connected for a short time after the instance ends. The next pass tries
again.

## Why a private-address name is dangerous

Private addresses are reused. A new instance can get the address, and so the
hostname, of an ended one. Its runner then carries the same name. A delete by
name could remove the live registration. Four rules together prevent that:

- The re-read must show `offline`. A live runner is `active` or `idle`.
- A name that derives from any non-final owned instance is skipped.
- A name that appears twice in the list is skipped.
- While any listed instance that is not final derives no runner name, no
  registration is deleted (`identity_unknown`). That instance may have reused an
  ended worker's address and registered, and its name is not known yet.

A new worker that has not connected yet looks `offline` too. Its instance is in
the provider listing in a non-final state, so the second rule skips it. If the
provider read is incomplete, the pass refuses and the step does not run.

Several ended operations may record one name, because the ledger keeps every
operation and a small worker subnet hands addresses out again within days. That
is no doubt: each of them ended, and a live worker with the name is skipped by
the second rule. Requiring exactly one ended operation would strand more
registrations every week.

Three residuals stay, all accepted:

- **One deployment per runner list.** The provider read is scoped to this
  deployment's tags. A second deployment that registers workers in the same
  repository from the same subnet is not in that read, so its new worker could
  carry an ended name and look `offline` before it connects. Run at most one
  deployment with the cleanup on per repository, or keep the cleanup off.
- **A slow proxy handshake.** The wall-clock watchdog attaches to the socket
  once it is connected. A proxy that drips its `CONNECT` answer is bounded only
  by the socket timeout, as the observer's reads already are.
- **A body cut at the deadline.** A `200` answer without `Content-Length` or
  chunking that the watchdog cuts can be counted `unparseable` instead of
  `deferred`. Either way nothing is deleted and the next pass tries again.

A pass that sent a launch request runs no cleanup at all. A worker it started
is in neither the inventory nor the recorded names the step judges with, and
launches are serial, so an early worker could register under a reused name
before the list is read. The next pass lists it.

## Credential

Forgejo has no runner-only token scope. `DELETE
/repos/{owner}/{repo}/actions/runners/{runner_id}` returns `204`, `400` or `404`.
It needs a token with `write:repository` whose owner is an administrator of the
repository. A token limited to "Specific repositories" cannot perform
administrative operations in a repository, so it cannot delete a runner.

The least scope is a dedicated Forgejo user that is an administrator of the one
CI repository only, with a token that holds `write:repository` only.

The config follows the existing separate-token pattern. The image path refuses a
`token_env` that equals `forgejo.token_env`. The cleanup variable does the same,
and it also refuses the image token variable. The read client and the delete
client share no token and no header builder.

## Threat model

### Assets

The CI repository's runner list and settings, the controller host's runtime
environment file, and the fleet's availability.

### The new write credential

- **Location.** The token lives in the runtime-rendered environment file on the
  controller host, as the read token does. It never enters the repository, a
  configuration file in the repository, the ledger, a log, a result, an argument
  list or user data. The worker never receives it.
- **Who can read it.** Whoever can read the controller's environment file: root
  and the controller's service account. The operator owns the file permissions.
  The change adds no mount and no new reader.
- **Rotation.** The operator rotates it by creating a new token for the dedicated
  user and rendering it, then revoking the old one. Each `apply` run is a new
  oneshot container, so the next pass reads the new value without a restart. A
  rotation needs no source change. A revoked or expired token makes the delete
  return `401` or `403`. That is counted as `failed`, never retried in the same
  pass, and never changes the decision.
- **Blast radius if it leaks.** The holder can delete any runner of that
  repository, including a persistent one, and can change repository settings,
  because the token owner is a repository administrator. It cannot reach other
  repositories because the user administers one only. The code does not narrow
  what a stolen token can do. It narrows what the controller does with it: it
  refuses persistent runners, refuses names it did not generate and caps the
  deletes.

### Spoofing

An attacker who controls a worker, a job or a registration name must not cause
the deletion of another runner.

- Matching uses only names that the controller recorded from the provider. A
  registration name an attacker chooses matches nothing unless it equals a
  recorded name of an ended instance.
- The recorded name has the exact `burst-` prefix. A foreign name is skipped even
  if a bug recorded it.
- A console line never supplies a name. A worker that prints a forged hostname
  changes nothing.
- A name that is not unique in the list is skipped.
- A persistent runner is never deleted. The re-read must show `ephemeral: true`.

An attacker who can register a runner with the recorded name of an ended instance
can cause that one registration to be deleted. It is the attacker's own
registration and the delete is the intended action.

### Stale list and races

The list is not atomic with the delete. The step re-reads the registration
immediately before the delete and requires the same id, name, ephemeral flag and
`offline`. A `404` is success, so a second controller pass or a Forgejo-side
removal does not fail. The delete addresses one id, so a stale name cannot widen
it.

### Fail closed

Any doubt skips and never widens. Doubt includes: a parse error in the list or
the re-read, an unknown status, a missing id, an incomplete provider read, a
missing recorded name, a name collision, an expired pass budget and a missing
credential. A skipped candidate is retried on a later pass. The only effect of a
skip is that a leftover stays.

### Public repository hygiene

The repository is public. Specs, tests and docs use synthetic names. They carry
no hostname, address, account identifier, instance identifier or deployment
detail. The token value never appears in a fixture.

### Alternatives rejected

| Alternative | Why rejected |
|---|---|
| Forgejo `[cron.cleanup_offline_runners]` | In 17.0.1 it ignores the ephemeral flag. It deletes every runner that is offline longer than `OLDER_THAN`, including persistent runners that are switched off on purpose. It is also server-wide. |
| Delete by age or by `ephemeral` and `offline` alone | The rows carry no timestamp. A just-created registration that has not connected looks the same as an abandoned one. An age rule needs two observations and extra state. |
| Reuse the read-only token | It cannot delete. Widening it would give the queue read and the observation path write power, and would break the rule that the image path never uses the token of `apply`. |
| A token limited to specific repositories | Forgejo refuses administrative operations to it, so the delete fails. |
| Move the delete into `export` | `export` observes consoles and is read-only toward the forge. A forge write there would break that boundary. |

## Failure behaviour

| Failure | Behaviour |
|---|---|
| Cleanup credential absent | The step does not run. Behaviour is today's. No request is made. |
| Cleanup token variable equals another token variable | Configuration is refused at load. |
| Cleanup token variable set but empty or malformed | The step is skipped and reported as `skipped` with a stable reason. Admission is unchanged. |
| Registration list unavailable | No candidates. The snapshot already reports the refusal. |
| Re-read returns `404` | Counted `deleted`. No delete call. |
| Re-read differs from the list row | Skipped. |
| Delete returns `204` or `404` | Counted `deleted`. |
| Delete returns `400`, `401`, `403`, `5xx` or a transport error | Counted `failed`. Not retried in the pass. The pass decision and exit code are unchanged. |
| Pass budget below the Forgejo timeout | Step skipped. Reported as deferred. |
| Cap reached | Remaining candidates wait for the next pass. |

## Observability

The apply result carries one `registration_cleanup` object: `enabled`, `cap`,
`deleted`, `skipped`, `failed`, and a `reasons` map that counts the skips and
failures per reason code. The judged set is not bounded by the cap, so the
result keeps counts, not one row per registration. The
object never carries a token or a response body. `plan` reports the candidates
it would delete under the same key with `enabled` and no counts of mutation.

The apply result is the only record of the counts: the apply journal carries it
to the log store, where a query can count and alert on it, and the fleet snapshot
already reports `offline_registrations`, which shows the effect. No ledger row,
no `export` change and no new metric: the counts describe one pass, and a second
store would add state with no reader that the journal does not serve.

## Rollback

Remove `[registration_cleanup] token_env` from the configuration, or the
variable from the controller environment. The next `apply` run stops the step
(an absent variable counts every candidate as `token_missing` and sends
nothing), and behaviour is today's. Registrations that were deleted
cannot be restored, and they were unusable leftovers. The ledger column stays and
is unused. Revoke the token and remove the dedicated user.

## Evidence gaps

- The behaviour of the delete call on Forgejo versions other than 17.0.1.
- Whether a terminated instance's private DNS name is returned by the provider
  read for the full window in which a registration can be left. The provider
  documents that a terminated instance stays visible for a short time only.
- The hostname rule is checked against one real instance only at the code stage
  (task 2.1). The deployment under study uses the `ip-name` type everywhere.

## Open questions

None remain from the draft. The code stage verifies the hostname rule against one
real instance (task 2.1).
