# Tasks

Archived 2026-12-22. The open live and operator tasks are tracked in
https://github.com/mikomiel/ci-burst/issues/273.

Sections 1 and 2 are product-source tasks. Section 3 is operator work: it needs its own
approval, and no source task stands in for it.

## 1. Prune job

- [x] 1.1 Add `ForgejoObserver.registrations()` (the list with `id` and `uuid`) and
  `ForgejoRegistrations` (read and delete by id, with its own token variable). Let
  `UrllibTransport` send a `DELETE` that accepts only a 204.
- [x] 1.2 Add the optional `[registration_cleanup]` table (`token_env`, `cap`,
  `margin_seconds`) and refuse a `token_env` equal to `forgejo.token_env`.
- [x] 1.3 Add `ci_burst/registration_prune.py` and the `prune-registrations` command: a dry
  run by default, exit 1 on `prune_failed`, exit 2 on a refused list.
- [x] 1.4 Add tests for the identity and age rules, the selection, the cap, the dry run, the
  second read, the refusals, an unusable state file and the write token.

## 2. Units and docs

- [x] 2.1 Add `deploy/ci-burst-prune.service` (dry run, both env-files, no AWS credential)
  and `deploy/ci-burst-prune.timer`, and add both to the refresh unit list.
- [x] 2.2 Document the rule in `docs/operations.md` and the install in `docs/deployment.md`.

## 3. Operator (live)

- [ ] 3.1 The first production dry run shows that the list carries `id` and `uuid`.
- [ ] 3.2 The operator creates the dedicated bot token and enables `--apply` with a drop-in.
- [ ] 3.3 The offline ephemeral registrations of ended workers fall over one week.
