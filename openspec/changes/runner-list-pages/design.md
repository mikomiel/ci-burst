# Design

## Decision

One read requests pages of 50 entries until it has as many as `X-Total-Count` says. An id that an
earlier page held is skipped. After an empty page a list that is still too short starts again at
page one and keeps what it has. Without the header, an empty page ends the list.

## State and failure behaviour

- A refused page refuses the read. So does a list that is not complete within
  `forgejo.timeout_seconds`, checked after each page, the last one too: a read lasts at most twice that time.
- Forgejo sorts by the last contact of each runner, so a runner can move to a page that was
  already read. The next round finds it.
- A runner that ends during the read can hide one other runner until the next read. The snapshot
  is an estimate, and the prune command deletes only what it listed.
- Launch admission does not use this list. No new credential or permission.

## Alternatives and evidence gaps

- The source of Forgejo 17.0.1 shows the pages, the header and the order (`ListRunners`,
  `FindRunnerOptions`). No live list of more than one page was read.
