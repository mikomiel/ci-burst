# Tasks

Stage 1 is this change. Stage 2 is product source. Stages 3 and 4 are operator
tasks and authorize nothing in source. Fixtures are synthetic: made-up runner
names, instance identifiers and operation identifiers.

## 1. Spec (this change)

- [ ] 1.1 Review and merge this change. It adds no code and no documentation
  outside `openspec/`.

## 2. Code, tests and documentation

- [x] 2.1 Capture the private DNS name of each owned instance in the provider
  read, check on one real instance that the first label equals `hostname`, and derive the runner name `burst-<first label of the name>` in one
  helper. Record the derived name in a new ledger column while the provider
  still lists the instance. Never take the name from a console line.
  Checked on 2026-12-08 on two running workers (`ip-name` hostname type): the
  name the runner declared equals `burst-` plus the first label of the
  instance's `PrivateDnsName`.
- [x] 2.2 Keep `id` and `name` in `_runner_record` and in the reduced runner
  read. Keep the existing refusal for a non-object, a non-string name, an
  unknown status, a bad `labels` array and a non-boolean `ephemeral`. Add the
  `id` check: a positive integer, else the row is unusable for a delete.
- [x] 2.3 Add the re-read of one registration before a delete, as one `GET
  /repos/{owner}/{repo}/actions/runners/{runner_id}` (404 means already
  removed), and the delete call, behind a
  separate client that takes its own token. The delete client MUST NOT share a
  header builder or token with the read client.
- [x] 2.4 Add the config key that names the cleanup token environment variable,
  its cap per pass (default 20, refused above 100), and the refusal when it equals `forgejo.token_env` or the
  image token variable. An absent key means the cleanup is off.
- [x] 2.5 Add the cleanup step to `apply` after the fleet snapshot: select
  candidates by exact match, apply the cap, re-read, delete, and report
  `deleted`, `skipped` and `failed` with a reason per skip. Guard it so that no
  exception and no refusal changes the pass decision or the exit code.
- [x] 2.6 Make `plan` report the candidates it would delete and call no delete
  and no re-read that mutates.
- [x] 2.7 Report the counts in the apply result only (the journal carries them to
  the log store). Add no ledger row, no `export` change and no metric for them.
- [x] 2.8 Add tests for each scenario in the three spec deltas. Include: no
  token configured; equal-token refusal; exact-name match; a prefix-only match
  skipped; a non-ephemeral runner skipped; an `active` or `idle` re-read skipped;
  `404` on delete and on re-read; a duplicate name skipped; a live instance with
  the same derived name skipped; the cap; a `5xx` delete counted as failed and
  the pass unchanged; `plan` makes no write call.
- [x] 2.9 Update the operator guide, the configuration reference and the
  security notes: the new credential, its least scope, its rotation and the
  procedure for removing it. Update `README.md` if it lists the credentials.
- [x] 2.10 Run the checks that `CONTRIBUTING.md` names and the repository
  test suite. Record the result as PASS, FAIL or NOT RUN.
  PASS on 2026-12-08: `check:policy` (2997 tests), `check:spec`, the unit
  suite with the pinned SDK, and `git diff --check`.

## 3. Operator: enable the cleanup

These tasks are Not a source task. Each needs the operator.

- [ ] 3.1 Not a source task. Create a dedicated Forgejo user that is an
  administrator of the one CI repository only and of no other repository or
  organization.
- [ ] 3.2 Not a source task. Create a token for that user with `write:repository`
  and no other scope. Do not use a token limited to specific repositories: it
  cannot delete runners.
- [ ] 3.3 Not a source task. Render the token into the controller host's runtime
  environment file, with the permissions of the existing read token, and set the
  cleanup variable name in the configuration. Never put it in the repository.
- [ ] 3.4 Not a source task. Run `plan` and read the reported candidates. Enable
  the cleanup with a small cap. Observe two or more passes: the counts, the
  absence of persistent runners in the deleted set and an unchanged admission.
- [ ] 3.5 Not a source task. Record the rotation date of the token.

## 4. Operator: existing leftovers

- [ ] 4.1 Not a source task. Document and run the procedure for registrations
  from before names were recorded: list the repository's runners, keep only rows
  that are ephemeral and offline, review the list by hand, and delete each by
  id with the dedicated token. Never use `[cron.cleanup_offline_runners]`.
