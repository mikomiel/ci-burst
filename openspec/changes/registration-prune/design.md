# Design

## Decision

`prune-registrations` deletes the registrations that ended ephemeral workers leave offline.
It is its own command, unit and timer, so the pass that launches workers never holds a token
that can delete a runner. `docs/operations.md` owns the keys and the report; `docs/deployment.md`
owns the install.

A registration is its `id` and `uuid`. For each registration that is ephemeral and named
`burst-...`, the job records when, after the list, it first saw that id with its uuid in `registrations.json`
beside the ledger, in a dry run too; that time starts the age. The name is a filter only: the
bootstrap names this fleet's runners `burst-<hostname>`, and a worker on a reused address
registers under its predecessor's name. The job deletes a registration only when:

- it is ephemeral, offline now and named `burst-...`;
- its age is at least the worker lifetime (3600 s) plus `margin_seconds` (at least 300 s);
- a second read by id shows the same id and uuid and the first condition still holds.

It deletes at most `cap` registrations per run, oldest first. Without `--apply` it sends no
delete request and reports `would_delete`. The unit ships with an empty `CI_BURST_PRUNE_ARGS`;
a drop-in sets `--apply` after one reviewed report, and removing it returns the unit to a dry run.

## Why it is safe

A worker alive at first sight ends within the lifetime: its bootstrap arms a hard stop and `reap`
terminates expired instances. First sight is never earlier than registration, so the measured age
never exceeds the real age. A reused name registers a new id, which starts a new age. An id that
returns with another uuid does the same, and the second read refuses a uuid that changed since the list.

## Failure behaviour, credentials and threat model

- A refused list ends the run with exit 2 and leaves the state file as it was. A refused second
  read or delete is reported (`prune_failed`, exit 1) and the loop goes on, unless every request would meet the
  same refusal (token, HTTP 401 or 403, no connection). The run saves the state and leaves the retry to the next.
- A `state.database` named `registrations.json`, or a state file that resolves to it, is refused before any write.
- The queue token lists the registrations. A dedicated token, named by `token_env`, re-reads and
  deletes; the configuration refuses a `token_env` equal to `forgejo.token_env`. The unit holds
  no AWS credential. `--apply` also refuses a `token_env` that holds the same value as `forgejo.token_env`.
- The job trusts the operator's configuration, Forgejo's answers and the state file it writes. A
  missing or corrupt state file only restarts every age, which delays a deletion and never causes one.

## Alternatives

| Alternative | Why rejected |
|---|---|
| Delete by runner name in the controller (closed PR #254) | Names are reused, so a name can match a live registration. The delete token would also sit in the pass that launches workers. |
| Forgejo `[cron.cleanup_offline_runners]` | A server-wide setting with no ephemeral or repository selector: to reach this repository's registrations it must cover every scope, persistent runners included. |
| A bootstrap `trap` that deregisters on exit | There is no deregister call, so it needs a delete token on a worker that has accepted job code. |

## Known limits

- The list is read without a page parameter. Paging is unqualified. A registration that the
  server leaves off the response is never seen, so never deleted.
- The `id` and `uuid` fields of the live list are unqualified; the tests use synthetic records.
  A record without a usable id or uuid refuses the whole list, so a first dry run must qualify them.
- A dry run never reads by id or deletes, so those two calls stay unqualified until the first
  `--apply`. A refusal there ends that run as `prune_failed`.
- The job checks neither `forgejo.qualification` nor the lifetime check that `apply` makes. The
  dry-run default and the operator's drop-in are its only gates.
- The job assumes that a worker that has already started created every `burst-` registration. A
  credential created ahead of launch can age past the threshold before its worker starts, so do not
  enable `[registration_cleanup]` with pre-created credentials (`docs/runner-setup.md`).
