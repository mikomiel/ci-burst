# Design

## Decision

The read budget of one `export` run is five reads for each four unfinished live
candidates, at least 20: the ratio of the former limits, 20 reads for 16 workers. The
120 seconds for first reads stay the bound of time.

## State and failure behaviour

- With 16 live workers or fewer, the selection and the order do not change.
- A run with more than 20 first reads makes them in a random order, seeded with the time
  of the run. A run that runs out of time notes `console_read_deferred`. No worker is left
  out each time, and consoles that hang cannot stop each run.
- An order by the oldest read was not chosen: a worker that never answers has no record,
  so it would be read first on each run.
- One request names at most 1000 instances, the limit of AWS. `DescribeInstances` is split.
  One `apply` pass or `reap` run sends one `TerminateInstances` request, so its answer covers
  all that it reports. The next run takes the rest.
- The allowance, the pause and each launch check are unchanged. No new credential or
  permission.

## Alternatives and evidence gaps

- A larger fixed limit was not chosen: the configuration already states the fleet size.
- No live evidence exists for a fleet above 16.
