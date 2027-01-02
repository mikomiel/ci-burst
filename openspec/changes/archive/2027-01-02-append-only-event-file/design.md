## Context

`_append_events` reads the event file, adds the new lines and replaces the file
whole through `_write_atomic`. The replacement gives the file a new inode on
every run, also when `events` is empty, so a collector that follows the path
reads the whole history again each time.

## Goals / Non-Goals

Keep the inode stable while new lines arrive and keep the file bounded. Leave
the file name, the read validation and the at-least-once identity of events
unchanged. No daily rotation, no collector change.

## Decisions

- A run with no new events returns after the read validation. It writes
  nothing, so the bytes, the modification time and the inode stay as they are.
- A run with new events opens the existing file once more with `O_WRONLY`,
  `O_APPEND`, `O_NONBLOCK` and `O_NOFOLLOW`, refuses a descriptor that is not a
  regular file, writes the lines and syncs them to the file. The earlier bytes
  are not rewritten.
- When the file plus the new lines would pass `MAX_EVENTS_BYTES`, the file is
  replaced whole through `_write_atomic` with the newest whole lines up to
  `EVENT_TRIM_BYTES`, half the bound. A new file is created the same way.
- A crash in the middle of an append can leave an incomplete last line. The
  next run that appends drops that tail before it writes and reports the
  `event_tail_dropped` note. A run with no new events leaves the file as it is.
- A read failure, a link, a FIFO or a directory at the path still fails the run
  before any file is written or replaced, with or without new events.

## Risks / Trade-offs

An append is not atomic, so a crash can leave a torn line until the next run
with new events; a collector may read that partial line in between. The single
writer contract already forbids a second writer of the set of export files.
