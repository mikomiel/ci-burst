## Why

Issue #392 required mounted `token_file` support for Forgejo credentials and
strict token-shape validation, but PR #414 implemented only the state-file and
token-shape parts and closed #392. The container units and documentation still
expose tokens through an `--env-file` that is visible in `podman inspect`. #454
records the remaining work.

## What Changes

- Add optional `token_file` to `[forgejo]` and `[registration_cleanup]`, and
  require exactly one of `token_env` or `token_file` in each section.
- Resolve relative `token_file` paths against the configuration file directory.
- Refuse a shared token file between the two sections, and when `--apply` resolves
  both configured sources to the same non-empty token value.
- Load both Forgejo clients' tokens through one secure loader: no-follow,
  non-blocking, regular file, at most 4096 bytes, no world-access bits, UTF-8,
  at most one trailing newline stripped, printable-ASCII token shape, and no
  token value in a refusal.
- Keep `token_env` for compatibility and update the units, image-refresh smoke,
  Dockerfile comments and operator documentation to show mounted token files.

## Capabilities

### Modified Capabilities

- `queue-observation`: token sources, secure file loading and refusal shape.
- `spot-runner-lifecycle`: the registration prune's own token source and
  same-value refusal.

## Impact

- `ci_burst/config.py`, `ci_burst/forgejo.py`, `ci_burst/registration_prune.py`
  and `ci_burst/explain.py`.
- `deploy/ci-burst-apply.service`, `deploy/ci-burst-prune.service`,
  `deploy/ci-burst-refresh.sh`, `deploy/ci-burst-refresh-cleanup.conf`,
  `Dockerfile` and operator documentation.
- Tests under `tests/`.
- Rollback: run the previous image and units with the previous configuration.
  No stored data changes; `token_env` remains supported.
