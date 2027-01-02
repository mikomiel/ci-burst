# Design

## Decision

After the pools are priced and judged, the controller takes the lowest eligible
price of each listed type. The reference is the first listed type that has one.
The cheapest other type with `price * 100 <= reference * (100 - percent)`, in
integer micros, moves to the front as one block. A stable sort keeps every other
order, so `_launch` keeps its rules.

## State and failure behaviour

- A type without an eligible pool gives no price and blocks no other type.
- The reservation follows `aws.max_spot_price`, so it also covers a fallback to a
  more expensive type. It is an estimate, not a cap on the AWS bill.
- The history and page name the key only when it is above 0, so an update of the
  program records no change.
- No new credential, permission or provider call.

## Alternatives and evidence gaps

- A sort of all types by price was not chosen: the listed order also carries
  speed, which the price does not show.
- The rule compares the hourly price, not the cost of a job.
- No live evidence exists.
