# Cost tracking and the allowance

Part of the [operator contract](operations.md).

Tracked cost is an estimate of what the fleet will be billed, in exact
micro-units, not a provider invoice. Each operation records the Spot price of the
request that was accepted, the incidental hourly rate and the non-compute buffer
it was admitted under, the `MaxPrice` frozen in its request and, on the first
reconcile that observes the instance, the provider's launch time. Its cost is
computed per second:

```
cost = ceil(price * billable_seconds / 3600)
     + ceil(incidental * billable_seconds / 3600)
billable_seconds = clamp(max(60, end - launch_time), 0, lifetime_seconds)
```

`price` is the accepted quote. A row without one — created before this ledger
schema, or whose write was lost — uses the higher of `max_spot_price` and the
`MaxPrice` frozen in its request, which over-states but never under-states.
`incidental` is the rate recorded on the operation at admission, falling back to
the configured `incidental_per_hour` for a row that predates schema 3; it covers
public IPv4 and EBS and defaults to zero. The 60-second floor is the provider's
per-instance minimum, and it is counted once: it starts `billable_seconds`, so
the same interval is not priced again as remaining life. A 60-second worker
therefore commits one billed minute, not two.

Admission does not use accrued cost alone. For every non-terminal operation the
controller commits:

```
commitment = accrued cost
           + ceil(remaining_price * remaining_seconds / 3600)
           + ceil(incidental * remaining_seconds / 3600)
           + buffer
remaining_seconds = max(0, lifetime_seconds - billable_seconds)
remaining_price = max(max_spot_price, admitted MaxPrice, accepted_price or 0)
lifetime_seconds = max(60, ceil(expires_at - created_at))
```

so a newly admitted worker commits `max_spot_price * max_lifetime +
incidental_per_hour * max_lifetime + non_compute_allowance` — the earlier
reservation plus the incidental term, which is zero unless configured — and that
commitment shrinks every second it lives.

`incidental`, `buffer` and `remaining_price` are the inputs the operation was
admitted under, not the current configuration. Admission records the configured
incidental rate and buffer on the operation, and the ceiling is the highest of
the configured maximum, the `MaxPrice` frozen in the operation's request and its
accepted price. Editing `max_spot_price`, `incidental_per_hour`,
`non_compute_allowance` or `max_lifetime_seconds` cannot lower the ceiling of a
request already sent, erase cost already accrued, or release a commitment an
outstanding worker still carries. A raised `max_spot_price` is the one edit that
can raise an outstanding operation's forward commitment, because unlived time is
priced at the higher ceiling; that is conservative and can only hold allowance
back. A lowered ceiling cannot reprice an operation already admitted, and no cost
edit can release one. The lifetime comes from the operation's own durable expiry
window for the same reason.

The schema-3 upgrade marks every non-terminal row whose admitted inputs it
backfilled with `admitted_inputs_backfilled = 1`; a terminal row keeps `0` and
its stored settled cost. That stored mark makes the row's reservation the
commitment floor. The floor is not inferred from a whole-life estimate, because
such an estimate includes the current configured ceiling: raising
`max_spot_price` could then reach the reservation, switch the floor off and
release allowance admission had committed. A row admitted normally carries a
zero mark, no floor, and keeps only the commitment its own recorded basis
reproduces. One damage has the same floor: a non-terminal row whose stored
request does not have its stored hash, because its `MaxPrice` is then no
evidence of what admission committed. Terminal rows are never repriced.

A batch is affordable while the window's `spend` plus the forward commitment
plus one new worker's worst case stays inside `allowance`:

```
affordable = (allowance - committed) // per_launch
```

`spend` is the settled cost of completed operations plus the accrued cost of
operations still running; `committed` is `spend` plus the forward commitment.

The launch decision reports `budget.remaining` as the allowance minus
`committed`, and `budget.remaining_after` as the allowance left after the
reported batch is admitted:

```
remaining_after = allowance - committed - launch_count * per_launch
```

A zero-worker decision therefore reports `remaining_after` equal to
`remaining`, and a budget-capped batch subtracts only the workers it admitted.
The field is planned headroom for the decision, not evidence that those launches
completed or that the provider billed that amount.

An operation settles once, when a reconcile observes its instance `terminated`.
An instance that disappears before the provider retention window settles at a
full stored lifetime at the price the launch was accepted at, or at the
`MaxPrice` frozen in its request when no price was recorded (the configured
maximum only for a row whose request carries none). That bound keeps the
settlement inside the commitment the operation carried while unresolved; a raised
configuration never settles above it. A definite pre-launch rejection settles
zero, and a settled or failed operation is never charged again: `settle` writes
only a row that has no settled cost yet, so a later reconcile or configuration
edit cannot rewrite it. A restart does not reset the window.

The unspent part of a commitment is released as the operation ages and fully
released when it settles, so a one-job worker that exits after ten minutes stops
reserving its full lifetime. That is the only release this accounting makes:
money already spent stays counted, and a completed operation is charged to the
window it started in. An accepted launch stays charged even if the instance
never reaches `running`, and an uncertain outcome keeps its commitment until the
intent is resolved.

Tracked cost does not bound EBS, data transfer, public IPv4 beyond the configured
rate, AMI and snapshot storage, log delivery, billing increments longer than the
60-second minimum, Spot price changes after launch, or resources left by failed
cleanup. Tracked cost is an estimate and not a guaranteed cap on the AWS bill, and
no status, lifetime or alert in this project should be described as one.

Burstable CPU credits are a separate residual. A burstable instance in
`unlimited` CPU-credit mode can keep bursting after its earned credits are spent
and accrue surplus CPU credits, which the provider bills on top of the instance
price; a short, immediately busy worker is exactly the shape that incurs them.
T3, T3a, T4g and T8i launch in `unlimited` mode by default and T2 in `standard`
mode, unless the launch template's `CreditSpecification` or the account-level
default says otherwise. Every plan candidate therefore carries a `credit`
object: whether the family is burstable, the observed or default mode, whether
that mode came from the template or the AWS family default, and that surplus
credits are unquantified. The plan does not query the account-level default
credit specification: where the template sets none it reports the family
default, not the account's effective default. A family outside the product's
explicit table reports `unknown` rather than a guessed mode, and a non-burstable
family reports the question as not applicable. A template value that is present
but not `standard` or `unlimited` is reported as unknown evidence, never as the
default mode: the plan reports no mode with a `template-unrecognized` source,
and a launch carrying it would fail provider validation. A value the adapter
cannot represent -- empty, over-long or non-printable -- is still present and
takes that same unknown path; it is never reported as an absent specification.
`scripts/check_prerequisites.py` reports the template's
`CreditSpecification` value when it is representable, and whether the template
and each configured pool type is burstable; an unrecognized or unrepresentable
value is `credit_specification_invalid` drift, while an absent specification
stays absent and is not drift. The
estimate does not bound surplus credits in either mode: choosing the instance
family, setting the credit mode and any billable comparison are operator
decisions, and the product only reports the exposure.

## Reconciling with the provider bill

The provider's cost report is the billing reference, not this estimate. Compare
a completed day's final `ci_burst_spend_micros` (the last sample before the
window rolls) with the provider report for that day, grouped by usage type.
A difference is expected from price movement and from:

- data transfer between Availability Zones;
- EBS volumes and snapshots;
- the [optional router](router.md#cost-and-limits);
- public IPv4 addresses.

When workers have a public address, set `incidental_per_hour` to at least the
hourly price of one public IPv4 address. A large or persistent difference that
these causes do not explain means `incidental_per_hour` or `max_spot_price` does
not describe the deployment. The product carries no billing permission, so the
comparison is an operator read, not a controller call.

## Sizing the window

The window is anchored at a multiple of `window_seconds` from the epoch, not a
trailing period, so the end of one window and the start of the next are two
budgets that can be spent back to back. What carries between windows is the
forward commitment of every non-terminal operation: a worker that started before
the boundary and is still running keeps blocking admission in the new window
until it settles, while its spend stays charged to the window it started in.

After an edit of `window_seconds`, the controller counts every operation that
started inside the current window of the new length. A shorter length can start a
new window later on the same day; spend from before that start no longer counts.

The allowance admits roughly `allowance // per_launch` workers **at any
instant**, not per window: as workers settle, their unspent commitment returns
and later launches become affordable. A window can therefore settle far more
than `allowance // per_launch` operations while its `spend` stays under
`allowance`. "Per day" is the same statement only when `window_seconds` is 86400.

"Per dispatch" is not a safe unit either. The controller admits a launch whenever
eligible demand remains and a slot is free, so one dispatched workflow with
several eligible jobs can spend several launches as its one-job workers finish.

Worked example: a `0.1200` maximum price, a one-hour lifetime, a `0.0500`
non-compute allowance and a `0.0050` incidental rate commit `0.1750` per new
worker. A `5.00` window admits 28 workers at once (`28 * 0.175 = 4.90`); if each
lives about ten minutes it settles near `0.025` each, so the window can settle
far more than 28 launches while `spend` stays under `5.00`.
