## Context

`export` already reads the remaining allowance and the state of the router once in each run, and it
holds the lock of its state directory.

## Decisions

- Messages go out after the metrics, event and record files are written. A failure changes no file
  of them and not the exit status.
- `budget_used_up` compares the exporter's remaining allowance with the reservation of one launch
  from `CostModel`, as admission does. An unknown value changes nothing.
- The delivered events of each channel are in `notify.json`, not in `observed.json`: the record is
  saved before a message goes out, is validated field by field and dates the launch hold.
- Addresses are secrets and come from files, under the checks of a Forgejo token file.
- A run waits at most 3 seconds for a request, which runs in a daemon thread: the socket timeout
  does not cover name resolution or a slow answer.
- The configuration digest omits an absent `notify`, so an update records no change.

## Risks / Trade-offs

- Delivery is best effort: each run compares the current state with the last saved delivered state.
  A change back before a delivery sends nothing, and an unsaved delivery can repeat a message or
  omit a start or an end. A log of pending messages would close this gap, but a rare lost hint does
  not justify a second state machine.
- Channels are tried in turn. Three channels that do not answer add up to 9 seconds to a run, which
  also delays the unit's copy of the metrics file. The start timeout of the unit covers that.
- The budget event follows the current commitment and can start and end again as workers end.
- No live service is exercised. Tests replace the HTTPS handler.
