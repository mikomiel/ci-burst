# Design

## Decision

`export` reads all listed and watched types over the configured zones in one paged
`DescribeSpotPriceHistory` request per run. The export timer is the interval. The
reference is the lowest price of the listed types. A watched type is cheaper when
`price * 100 <= reference * (100 - percent)`, in integer micros. `RunSummary` holds
the cheaper types for a later notification (#493).

## State and failure behaviour

- A missing or stale price gives no series. Without a price of every listed type
  there is no comparison.
- The read comes after the console reads and gets only what is left of their time.
- A failed read adds `spot_prices_omitted` and keeps every other series.
- Without a watch list there is no request, no series and no new history key.
- The page shows the two settings but no comparison: `report` makes no provider call and
  reads no price, and no new state file is added.
- No new credential or permission. `apply` does not read the watch list. It can still
  send a launch that it recorded before the type left `aws.instance_types`, as for each removed type.

## Alternatives and evidence gaps

- One request for each type and zone was not chosen: up to twelve types would multiply it.
- The history requirement builds on the change `prefer-cheaper-type`, which archives first.
- No live evidence exists.
