## Context

`forgejo.token_env` and `registration_cleanup.token_env` read token values from
the process environment. A container started with `--env-file` exposes those
values in `podman inspect`. `ForgejoObserver` and `ForgejoRegistrations` also
validated tokens separately.

## Goals / Non-Goals

Goal: one shared token source and loader for both clients, with mounted files
preferred in the shipped deployment units. Keep `token_env` compatible.

Non-goal: removing `token_env`, integrating an external secret manager or using
KMS SDKs. Existing state-file behavior and the audit's out-of-scope findings stay
unchanged.

## Decisions

- Configuration accepts exactly one of `token_env` or `token_file` per section.
  A relative `token_file` is normalized against the configuration file directory
  without resolving a final symbolic link, so the loader's `O_NOFOLLOW` check
  still sees it.
- `ForgejoConfig` and `RegistrationCleanupConfig` carry `token_env: str | None`
  and `token_file: Path | None`. Equal configured token paths are refused at load
  time; equal token values from distinct sources are refused before an `--apply`
  request. Error details name the configuration source and never the value.
- One loader in `ci_burst/forgejo.py` reads environment variables or token files.
  The file path is opened with `O_RDONLY | O_NOFOLLOW | O_NONBLOCK`, must be a
  regular file of at most 4096 bytes with `st_mode & 0o007 == 0`, is decoded as
  UTF-8, strips at most one trailing `\r\n` or `\n`, and must match the existing
  printable-ASCII-without-space token shape. The same shape check applies to
  environment values.
- The shipped units mount token files read-only with mode `0640 root:10001` on
  the host. The image-refresh smoke mounts the optional controller token file and
  still drops the mount on cleanup-only hosts.
- `token_env` remains supported for backward compatibility.

## Risks / Trade-offs

- Operators must rotate existing env-file credentials into mounted files to get
  the inspect-visibility benefit. Rollback is the previous image and units.
- The loader refuses a symlink at the final token path, consistent with state-file
  readers. Group-readable `0640` is accepted as required; world-access bits are
  refused.
- No live Forgejo or host deployment is exercised. Tests use synthetic files and
  fake transports only.
