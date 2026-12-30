# Proposal

## Why

`[worker].labels` is copied into the runner registration labels, but its loader
pattern excludes `@` and caps a label at 100 characters. A Docker executor label
that pins its default image by digest (image reference plus `@sha256:<64 hex>`)
is longer than 100 characters and contains `@`, so configuration load refuses it.

## What Changes

- Allow `@` in `worker.labels` and raise the per-label character bound from 100 to
  200 characters. The existing 256-byte combined `base_url` + joined-labels bound
  is unchanged.
- Keep refusing whitespace and shell metacharacters, and keep mapping the query
  filter and `runs_on` comparison to the part before the first `:`.

## Impact

- A digest-pinned Docker label such as
  `docker-build:docker://docker.io/library/node:24-trixie@sha256:<64 hex>` loads
  when the combined user-data budget allows it.
- `forgejo-17.0.1-runners-jobs` and default labels are unchanged.
