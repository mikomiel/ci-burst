# Tasks

These are product-source tasks. They authorize no deployment, no credential, no
template publication and no cloud change. Fixtures are synthetic: made-up
instance identifiers and 32-character hexadecimal operation identifiers.

## 1. Reader

- [x] 1.1 Add one helper that returns the default record path,
  `<dirname(state.database)>/export/observed.json`, and use it in `_export` in
  `ci_burst/cli.py` and in the gate, so the path has one owner. `--state-file`
  keeps overriding only the export run.
- [x] 1.2 Add one named constant beside `STEP_NAMES` in `ci_burst/export.py` that
  lists the steps the shipped first-boot script prints only after the register
  step. Do not copy the step names into a second list.
- [x] 1.3 Add `ci_burst/launch_evidence.py` with one function that takes the
  record path, the controller clock reading and the ledger operations of this
  deployment (see 1.9) and returns the evidence state, the considered count and
  the futile count. It imports the record version, the final provider states, the
  operation pattern and the constant from 1.2 from `ci_burst/export.py`.
- [x] 1.4 Open the file once, without blocking and without following a link,
  take the type, the modification time and the size from the open descriptor, and
  decide before it reads any content. Read the file only when it is a regular
  file, is fresh and is at most 16 MiB, and then read the descriptor itself, in
  chunks that the bound still allows and through no buffered stream, until it
  holds 16 MiB plus one byte. A file above 16 MiB, or one that grows past it
  after its size was taken, is `malformed`, and the reader fetches no more than
  16 MiB plus one byte from it. A FIFO with no writer would block a plain open
  while `apply` holds the ledger writer lock. Test the states in the order
  `missing`, `unreadable`, `stale`, `malformed`. Decode the JSON with hooks that
  refuse `NaN`, `Infinity` and `-Infinity`, and a JSON object that names a member
  twice at any level, so a file that holds one is `malformed`. The hooks belong to
  `ci_burst/export.py` and the reader imports them (see 1.8). `export` cannot
  write a repeated member, because it serialises dictionaries with text keys. The
  function never raises, never writes, repairs, locks or deletes, and maps a path
  that is not a regular file, a link and any failure it did not foresee to
  `unreadable`.
- [x] 1.5 Define the fixed values as named constants: 3 workers, a window of 3600
  seconds and a staleness bound of 600 seconds. Offer no configuration key and no
  off switch for them.
- [x] 1.6 Validate the file shape and the fields the gate reads in every record.
  `seen` is a finite number. `state`, `operation`, `exit_code`, `job_process` and
  `spot_interruption` may be null, and `exit_code` is otherwise an integer from 0
  to 255. `steps` is a list of text, and `registered` is true or false. Each key
  of `instances` passes the pattern that `export` applies to an instance
  identifier. `job_process` and `spot_interruption` are null or exactly the value
  that `export` stores: the reader and `export` share one rule for each, so the
  reader accepts no empty list and no other shape that `export` cannot write. A
  record that fails, or whose `seen` is after the clock, makes the whole file
  `malformed`; `export` keeps a record with such a date (see 1.12). A record
  whose provider state is null, or text outside the known six, is valid and has
  not ended.
- [x] 1.7 Classify each record as registered, futile or no evidence, order by
  `seen`, keep the window edge inside, and build the considered set with the tie
  rule from the spec. Skip a record that the ledger does not hold for this
  deployment (see 1.9) before the newest three are chosen.
- [x] 1.8 Decode the record in `load_state` in `ci_burst/export.py` with the same
  two hooks. A file that holds a refused constant or a repeated member takes the
  branch of a file that does not decode: the loader drops it whole, notes
  `state_rebuilt` and starts from an empty record, so the emitted history and the
  cumulative counters start again, as when the record is deleted. Add no other
  behaviour here. A loader that kept the last value of a repeat would keep a
  record that the reader calls `malformed`, skip its finished console and rewrite
  the file with a fresh heartbeat. The same reasoning applies to the exit marker of a
  record whose registration evidence is damaged (see 1.10).
- [x] 1.9 Count a worker only when the ledger holds its operation for this
  deployment. The reader takes the operations as a required argument: a mapping
  from each operation identifier that the ledger holds for this deployment to the
  instance identifier that it holds for it, or to null while it holds none. A
  record counts when its operation is in the mapping and the mapped instance is
  null or the instance that the record is filed under. The reader makes no ledger
  call of its own. `export` persists any well-shaped operation tag, and
  reconciliation ignores a terminated instance that no ledger operation names, so
  the tag alone does not show a launch that the ledger holds.
- [x] 1.10 In `load_state`, keep a record that lacks `registered`, `steps`,
  `job_process` or `spot_interruption`, or that holds a value of one of them that
  `export` cannot keep: a `job_process` or `spot_interruption` that it does not
  write, a `steps` list with an element that is not text, or a `registered` flag
  that is not true or false. Keep its valid values, its emitted markers and its
  counted flags, as before this change. Clear its exit marker, if it has one, and
  note `state_rebuilt` when the kept record shows no registration evidence, because a
  worker that has ended is not read again and the record would be a futile launch
  that nobody observed. Use one rule for registration evidence in the loader and
  in the reader (`_shows_registration`), and the value rules for `job_process` and
  `spot_interruption` that the reader imports. A Spot notice that the loader
  normalises and a `steps` list from which it removes an unknown name are no
  damage. Keep the `state`, `operation` and `exit_code` repair, which replaces a
  bad value by null.
- [x] 1.11 In the controller, build the mapping of 1.9 from the operation rows of
  the ledger, and leave out a row whose frozen request names another deployment,
  a row of another Region and, in `apply`, a row of another account than the one
  the pass resolved. `plan` makes no provider call for it and compares the Region
  only.
  Use the rule of the scope check (`_deployment_changed`): the deployment is the
  `ci-burst:deployment` tag of the frozen request, and a row with no readable tag
  is unbound and stays in. Add no ledger column and no record field. A rename
  leaves the old rows behind as history (the drain-and-retain rule of the
  lifecycle capability), and their workers are no evidence for the new name. A
  drained move to another Region or account does the same.
- [x] 1.12 Keep a record whose `seen` is after the clock, with its registration
  and its emitted markers, as before this change: a drop would lose a registration
  that the console no longer shows. The reader calls the file `malformed`, so the
  gate is open, until the clock reaches that date or a console read dates the
  record again. Drop its exit marker, so it is no futile launch at that date.
- [x] 1.13 In `_recorded_operations`, the reader of the rows for the launch
  evidence, treat a frozen request nested past the decoder's limit
  (`RecursionError`) as unbound, so its row stays in the mapping. It is the only
  new reader of terminal rows, and one old row must not stop a pass. Do not catch
  `MemoryError`. Do not change `_frozen_deployment`: reconciliation and pricing
  keep the behaviour they had before this change, so the pass stops when either
  meets such a request.
- [x] 1.14 In `export`, save the record before the textfile, so that no textfile
  carries a total that the record lacks, and advance the record's modification
  time last. Save the record under the modification time of the record that the
  run read (the epoch when it read none: no file, or one that it could not read).
  When the textfile cannot be replaced, leave the record as saved: do not put it
  back. The run published its events before it saved the record, so the next run
  does not emit them again.
- [x] 1.15 In `export`, read the record once per run, through the launch evidence
  reader's opener (`_open_for_reading`, now in `export`), without blocking and
  without following a link. Parse the state and take the times for the save from
  that one read. Treat a link, a FIFO, another entry that is not a regular file
  and a read that fails as a record that does not decode: note `state_rebuilt`
  and restart the counters. As a guard with no guarantee, take a blocking
  `flock` on the directory of each of the three files (each once, in the order
  of its device and inode numbers) before the clock and the reads, and hold it
  until the last write. Create no lock file. Only an open that finds no file is
  an absent record or event file; an error after the open is a failed read.
- [x] 1.16 In `_append_events`, read the event file on every run, with or without
  new events, through `_open_for_reading` and an `fstat` regular-file check.
  Treat only a missing file as an empty stream. Let a link, a FIFO, a directory
  and any other error fail the run before it replaces the event file, the record
  or the textfile.
- [x] 1.17 In the reader, read the controller clock after the `fstat` of the open
  descriptor and before the content, and judge the age, the record dates and the
  window against that one reading. The controller passes its clock, not a time.
- [x] 1.18 State once in `docs/operations.md`, in the `design.md` shared-files
  row and in the worker-observation spec that a set of export files has one
  writer, the shipped unit.

## 2. Gate

- [x] 2.1 In `Controller._decide`, call the reader after the `awaiting_claim`
  branch and before `_templates`. Call it only there, so a decision that ends
  earlier reads nothing and carries no `launch_evidence`.
- [x] 2.2 When at least three workers are considered and all are futile, set
  `decision` to `refused`, add the single reason `recent_launches_futile`, keep
  `launch_count` at 0 and return before any template, price or budget work.
- [x] 2.3 Put `launch_evidence` with `state`, `considered` and `futile` on every
  decision that reaches the gate. The counts are 0 unless the state is `fresh`.
- [x] 2.4 Leave `status` unchanged. Leave `plan` read-only: it calls the same
  `_decide`, so it reports the same hold.
- [x] 2.5 Correct the `ci_burst/export.py` module docstring, which says the
  record never influences admission, so that it names the one read-only brake and
  the duty to advance the record's modification time last, on every successful
  run.
- [x] 2.6 Give `_decide` the ledger operations of this deployment and pass them
  to the reader (see 1.11). `plan` reads them beside its state block, before its
  queue call. `apply` reads them at the end of `_reconcile`, in the same
  transaction. The gate adds no provider call and no schema change, and one more
  read of the operation rows on the ledger connection that the pass has open.

## 3. Tests

- [x] 3.1 Reader tests cover each of the five states and their order; the file at
  exactly 600 seconds (fresh) and over it (stale); a file dated in the future; a
  file that is not UTF-8 JSON; a wrong version; `instances` that is not an object;
  one invalid record that makes the whole file `malformed`; a `seen` in the
  future; and a provider state that is null or text outside the known six. A path
  that is a FIFO with no writer, a directory or a link is `unreadable`, and the
  FIFO read runs under a time bound so that a regression fails the test and does
  not hang the run. A key that `export` rejects and each marker value that
  `export` cannot write make the file `malformed`, including values that are not
  hashable. The staleness cases set the file's modification time explicitly with
  `os.utime`, because the fake clock is not wall time. A file above 16 MiB is
  `malformed` when it is fresh and `stale` when it is not, and neither is read.
  A file at exactly 16 MiB is read in full. A file that grows past the bound after
  its size was taken is `malformed`, and the reader fetches exactly 16 MiB plus
  one byte from it, for a file that was at the bound and for a small one alike.
  The tests count the bytes fetched at the descriptor, from the offset of a
  duplicate of the reader's descriptor, so the count holds whatever API reads
  the file and a buffered stream that fetches a whole block more fails it. A
  `NaN`, `Infinity` or `-Infinity` constant in a field that the gate does not read
  makes the file `malformed`. So does a JSON object that names a member twice, at
  the top level, in `instances`, in a record and in a nested object, whatever the
  values: an invalid `steps` followed by a valid one in a record of three
  otherwise futile records, the same instance key twice (registered, then
  futile), and the same records with no repeat, which hold. Each such file is
  checked to hold the repeat that its test names.
- [x] 3.2 Classification tests cover futile; registered by the registration step;
  registered by a later marker with the registration line lost; no exit marker;
  an instance that has not ended, including a registered one that still runs; no
  operation identifier; a window edge at exactly 3600 seconds and past it; a tie
  at the third place; fewer than three workers; and a registered worker older than
  the newest three. A test shows that `first_seen` does not move a record in or
  out of the window.
- [x] 3.3 Add a contract test in `tests/test_export.py` that runs the real
  exporter over fake consoles (a worker that ends before registering, a worker
  that registered, a worker that registered and was killed with no exit marker,
  an empty console, and an instance whose provider state the exporter cannot
  label, run twice so the record carries first the text `unknown` and then null)
  and classifies the file it wrote. It fails when the record version, a field name
  or the write cadence drifts, and it keeps the file `fresh` and the unlabelled
  record unclassified. Further contract tests run the exporter over every marker
  shape it writes (a one-job outcome, a Spot notice with a registration id and
  one without) and require a `fresh` file, and ask the exporter's loader and the
  reader about the same keys and marker values, so that the reader is no stricter
  and no looser than the writer, and show that a value which the loader drops
  from `state`, `operation` or `steps` never makes the reader hold where the
  record that `export` rewrites would not. Further tests show that the loader
  drops a record file whole (`state_rebuilt`) when a JSON object in it names a
  member twice, at the top level, in `instances` and in a record, or when it holds
  `NaN`, `Infinity` or `-Infinity`; that the same records without a repeat are
  kept; and that a run over three finished workers, with one instance key repeated
  (registered first, futile last) and two other futile records, writes a record
  that the reader does not hold on. Add a test that the constant from 1.2 is a
  subset of `STEP_NAMES` and excludes the registration step. Further tests show
  that the loader keeps a record with each damaged registration value and without
  each registration key (see 1.10), with its bookkeeping, and that no such record
  is futile after an export run, whether or not the provider lists the instance;
  that each kind of registration evidence that survives a damage keeps the worker
  registered, with no new count and no event; that an ended worker whose record
  shows only a job outcome and lacks `spot_interruption` does not let three older
  futile workers hold, with its counts and events unchanged; that an exit marker
  in the emitted history is not published again when a live record learns it
  again; that the reader calls each damaged file `malformed`; that a Spot notice
  that the loader normalises, an unknown step name and a `state`, `operation` or
  `exit_code` that it replaces by null are no damage; that the run fills an absent
  key from the console of a worker that has not ended; that no field that the
  reader requires can be missing from a record that the loader keeps as futile;
  that three other futile workers hold when the damaged value was the only
  registration marker; and that a run reads at most `MAX_CONSOLE_READS` consoles of
  damaged records that the provider now lists as terminated, notes
  `console_read_deferred` and keeps the others as no evidence.
- [x] 3.4 Exporter tests show that a successful run with nothing new still
  rewrites the record and advances its modification time, that a refused run
  leaves it unrewritten, that a run that cannot write its textfile keeps the
  record that it saved under its old modification time and that the next run
  does not emit the failed run's events again, and that a deleted record is
  rebuilt with the rebuilding run's time.
- [x] 3.5 Controller tests add one class beside `ClaimGraceTests` in
  `tests/test_controller.py`. They cover the hold with its single reason and its
  `launch_evidence`; no template read and no price read on a hold, checked
  against the fake provider's calls; no launch intent, reservation or instance;
  each fail-open state launching as before and reporting its state; a hold ending
  when the fake clock passes the window; earlier reasons keeping precedence with
  no `launch_evidence`; the later reasons unchanged when the gate is open; `plan`
  and `apply` agreeing on the same record; `plan` reporting the state it found
  when it cannot read the record; and the record's bytes and modification time
  unchanged after `plan` and `apply`. The class's fixture writes the terminal
  ledger row of each operation that a record names, as reconciliation leaves it
  for an ended instance, because a worker counts only when the ledger holds its
  operation.
- [x] 3.6 Update any existing assertion that compares a whole decision document
  for the new key, and weaken no existing assertion. The two assertions that the
  ledger holds no operation after a hold now assert that it holds exactly the
  rows that the fixture wrote, so a hold still creates no operation.
- [x] 3.7 Ledger tests. Reader tests show that the ledger argument is required;
  that workers whose operations the ledger holds hold, and that an empty ledger
  leaves no evidence; that a worker whose operation the ledger does not hold is
  no evidence; that the instance that the ledger names must be the one in the
  record, and that a ledger which names none accepts the operation alone; that an
  unrecorded worker takes no place among the newest three, in both directions; and
  that the evidence state does not depend on the ledger. Controller tests show
  that three futile workers whose operations the ledger does not hold do not hold
  admission, that the same workers hold once the ledger names their operations,
  that `plan` and `apply` agree, and that the ledger must name the instance that
  the record is filed under.
- [x] 3.8 Exporter-to-controller tests. Write the record of three ended workers
  (one registered, two futile) with a damaged `job_process`, or without one
  registration key, on the registered one. Show that the reader calls the file
  `malformed`, that an export run keeps the record without a console read, whether
  or not the provider lists the instance, and that the next `apply` is not held.
  Show that a damaged record of a worker that had not ended takes what its console
  shows, registered or futile, and, as the control, that three futile workers that
  nothing damaged still hold after an export run.
- [x] 3.9 Rename tests in `tests/test_controller.py`. Keep the old rows and the
  old record through a change of the deployment name. `plan` and `apply` do not
  hold under the new name, `apply` launches, and the old rows stay in the ledger.
  As the control, the same ledger and record still hold under the old name. A
  further test fixes the rule on the row: the gate counts rows whose frozen
  request names this deployment, leaves out a row that names another, counts every
  row that names none, and counts none when every row names another deployment.
  Move tests: the same ledger and record hold in the old Region or account and do
  not hold `apply` in another one, nor `plan` in another Region; `plan` still
  reports the hold for another account and makes no provider call.
- [x] 3.10 Clock tests. In `tests/test_export.py`, a live worker whose stored
  record is registered and dated after the clock, and whose final console holds
  only the exit marker, stays registered, with no new count and no repeated event;
  finished records dated after the clock keep the file `malformed` until the clock
  reaches that date, and do not hold then. In `tests/test_controller.py`, that worker and two futile
  workers do not hold the next `apply`.
- [x] 3.11 Decoder tests in `tests/test_controller.py`. A value that is not text
  and bytes that are not UTF-8 are unbound. An old terminal row whose request is
  nested past the decoder's limit, with no record, does not stop `plan` or
  `apply`: both decide as they do without the row. Terminal rows of that kind
  whose workers the record names still count. Two tests fix behaviour that this
  change keeps: a live row of that kind with no accepted price stops `apply`,
  which sends nothing and settles nothing, and a row with no accepted price
  settles at the `MaxPrice` frozen in its request under a lowered configured
  maximum.
- [x] 3.12 Counter tests in `tests/test_export.py`, in `PublishedCounterTests`.
  After every run, including one that fails, no counter in the textfile is above
  the record's total, for the three totals and for console reads, and no series
  falls over a sequence of runs in which a worker leaves the provider's
  inventory. The sequences are a record that cannot be saved, a run that stops
  after the textfile, a run that cannot write its textfile, and an interrupt.
  Before the textfile is replaced the record holds the new totals under its old
  modification time, and the time advances after it. A first run that cannot
  write its textfile leaves a record under the epoch, which the reader reads as
  `stale`.
- [x] 3.13 Lock mechanism tests in `tests/test_export.py`: a run waits while its
  directory is held, creates no lock file, and an output at the former lock path
  cannot replace the lock. A read that fails after its open fails the run (event
  file) or notes `state_rebuilt` (record). A record whose
  first read fails notes `state_rebuilt` and restarts the counters, and after a
  failed textfile write it carries the epoch, not a fresh heartbeat. A link at the
  record path to a fresh record of three futile workers is replaced by a regular
  file that carries neither the target's records nor its modification time, and
  the reader reports no hold after a failed textfile write.
- [x] 3.14 In `tests/test_export.py`, a run that cannot read an existing event
  file fails before it replaces the event file, the record or the textfile. In
  `tests/test_controller.py`, a heartbeat that `export` refreshes between the gate
  call and the reader's `fstat` still reads `fresh`, and the hold stays.
- [x] 3.15 In `tests/test_export.py`, a run with no new events fails without
  waiting when a FIFO is at the event path, and fails when the event file's
  status and content cannot be read; neither replaces the record or the
  textfile.

## 4. Documentation

- [x] 4.1 In `docs/operations.md`, add a section after "Claim grace" that states
  the rule, the three constants, the evidence states, the fail-open behaviour, the
  length of a hold, the steady state under a persistent fault, the residual cases
  from the design, the two levers and why deleting the record does not resume,
  that `status` does not report the gate, that `export` creates the record
  owner-only, so a `plan` run as another user reads `unreadable`, that `export`
  advances the record's modification time last so a failed run lets it age, and
  that a worker with registration evidence and no exit marker is counted as
  registered.
- [x] 4.2 In `docs/operations.md`, add `recent_launches_futile` to the list of
  zero-bound reasons in "Fleet size and fan-out", extend the "recovery path" line
  in "Claim grace" with the gate, correct the sentence in "Worker evidence" that
  says deleting the dedupe record never changes a decision, add that `export`
  saves the dedupe record before the textfile and keeps it when the textfile
  cannot be replaced, that a record that cannot be read restarts the counters,
  that a set of export files has one writer, that a run which cannot save
  the record exits 1 before it replaces the textfile and before the unit publishes it, so the collector's
  last-run time does not advance, that no textfile carries a total that the
  record lacks, in direct mode as well as in the shipped unit, and that a unit
  which fails at publication keeps the record fresh, and note in "Launch
  decision and
  capacity fallback" that a hold comes before the template read.
- [x] 4.3 In `docs/deployment.md` and `docs/container.md`, replace the wording
  that the observation unit is "independent of admission": it is optional and
  launches nothing, but where it runs, `apply` reads its record as a brake.
- [x] 4.4 In `docs/operations.md`, state in "Worker evidence" that `export` keeps
  a record whose registration evidence is damaged, that a published marker is evidence, when and
  why it clears the exit marker, what the run does next, which repairs are no damage, and the limit that
  lost evidence cannot be recovered. State in the
  hold section that a worker counts only when the ledger holds its operation for
  this deployment, how the pass reads the rows (see 2.6), and that a row that
  names another deployment is left out, and add the two residual cases that follow
  from these rules.
- [x] 4.5 In `docs/operations.md`, state in "Worker evidence" that `export` keeps
  a record dated after the clock and how long the hold is then open. State in the
  hold section that a rename, or a move to another Region or account, does not
  carry the hold over, and that `plan` compares the Region only.

## 5. Verification

- [x] 5.1 Run the focused tests:
  `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_launch_evidence.py'`
  and the same with `'test_export.py'` and `'test_controller.py'`.
- [x] 5.2 Run the full suite:
  `PYTHONDONTWRITEBYTECODE=1 timeout 1500 npm run -s check:policy`.
- [x] 5.3 Run `npm run -s check:spec`.

## 6. Operator

- [x] 6.1 Not a source task. Where the gate is wanted, run the new image and
  confirm that the export unit runs on its timer and writes the record where the
  apply unit reads it, so `launch_evidence` reports `fresh`, not `missing` or
  `unreadable`.
  Recorded on 2026-12-07: the export unit is started by its timer, which is
  active and is the unit's only trigger, and `apply` read the record it writes
  as `fresh`.
- [x] 6.2 Not a source task. Observe for 24 hours that `launch_evidence` stays
  `fresh` and the gate stays open on a healthy pool, then record the result.
  Recorded on 2026-12-07 on release 0.13.x: every apply pass of the preceding
  24 hours (180) read `launch_evidence` as `fresh`, none refused with
  `recent_launches_futile`, and the pool kept launching and registering
  workers.
