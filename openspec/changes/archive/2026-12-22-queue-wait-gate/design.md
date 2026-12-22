# Design

## Decision

`controller.min_queue_wait_seconds` (0 to 3600, default 0, which is off) makes demand
count only jobs the controller has seen for that long, so a persistent runner can
take a short wait first. A held job starts later than it would have; that delay is
the cost of the setting. The operator chooses N; 300 is a suggestion, not a measurement.

## State and failure behaviour

Forgejo's job record has no queued-at time, so first sight stands in for it. `apply`
keeps `{"version": 1, "seen": {"<job_id>:<attempt>": <epoch seconds>}}` in
`queue-seen.json` beside the ledger, under the writer lock, replaced atomically and
only when its content changes: jobs still waiting stay, new jobs start at now, the
rest drop, so a job that leaves and returns starts over. `plan` only reads. The
resolution is one apply interval (about 60 seconds).

- Missing, unreadable or invalid file (one bad entry spoils it): empty, so every job
  counts as just seen, and the pass reports `queue_seen_reset`. It only delays.
- A stored time after the clock counts as now, so a hold never outlasts N.
- A failed write refuses `apply` with `QUEUE_SEEN_UNWRITABLE` (exit 2) before any
  launch; otherwise every pass would see every job as new and never launch.
- Only held jobs: `wait` with `queue_wait_not_reached`, after `slot_busy`; a job first
  seen while the slot is busy still starts its wait.
- A ledger named `queue-seen.json` is refused at load while N is above 0; `plan` and
  `apply` refuse a ledger path that resolves to it before they open or write anything.
- With N above 0, one clock reading per pass ages held jobs and claim grace; a slow write moves neither.
  A first sight is stored rounded up and aged rounded down, so no job waits less than N.

## Trust, alternatives and gaps

Trusts the operator (the value), Forgejo (job ids) and files ci-burst writes. A forged
file can only end a hold early or restart it; no credential is added.
Rejected: a Forgejo queued-at field (absent); a delay in the workflow (wastes persistent
slots); a separate daemon (a second owner for one timestamp per job).
Gap: no runtime evidence yet that N lowers launches; tasks 2.2 is that evidence.
