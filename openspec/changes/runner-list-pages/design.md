# Design

## Decision

One read requests pages of 50 entries until it has as many as `X-Total-Count` says, or until a
page brings no new entry. An id that an earlier page held is skipped.

## State and failure behaviour

- A refused page refuses the read. So does a list that is not complete within
  `forgejo.timeout_seconds`, checked after each page: a read lasts at most twice that time.
- Forgejo sorts by the last contact of each runner. A runner that moves to an earlier page
  during the read is missing until the next read. The snapshot is an estimate, and the prune
  command deletes only what it listed.
- Launch admission does not use this list. No new credential or permission.

## Alternatives and evidence gaps

- The source of Forgejo 17.0.1 shows the pages, the header and the order (`ListRunners`,
  `FindRunnerOptions`). No live list of more than one page was read.
