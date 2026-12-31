# Design

## Decision

The event is active while the list of cheaper types is not empty, inactive while it is empty and
unknown while there is no list. One event covers all watched types, as the other events do. The
start sentence has one place for the type names. They are names from `aws.watch_instance_types`.

## State and failure behaviour

- No watch list, a failed price read or a listed type without a price changes nothing.
- A watched type without a price does not count as cheaper.
- There is no hysteresis. A price that moves around the limit can send a message on each change of
  side. The documentation says so.
- A release without this event reads a `notify.json` that names it as damaged, so after a rollback
  it can send an active event again.

## Alternatives and evidence gaps

- Pointing to the report was not chosen: the report page shows no price comparison.
- The requirements build on the changes `optional-notifications` and `watch-cheaper-types`, which
  archive first.
- No live evidence exists.
