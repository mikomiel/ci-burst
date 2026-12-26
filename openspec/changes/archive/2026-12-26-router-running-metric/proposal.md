# Proposal

## Why

Nothing shows that the optional router is down. Every worker behind it then loses its path out.

## What Changes

- The new optional key `aws.router_instance_id` names the router.
- `export` publishes `ci_burst_router_running`: 1 for the state `running`, 0 for every other state or an unknown id.
- When the state is not known, the run publishes no value and notes `router_state_omitted`.
- The documentation gives a sample alert.

## Impact

- An earlier release refuses the key. Add it only after every host that reads the file has the new release, and remove it before a rollback.
- Without the key, nothing changes: no provider call, no series and no new history record.
- Admission, the ledger and the IAM policies do not change.

## Non-goals

- A check of the forwarding or the tunnel on the router.
- A stop of admission while the router is down.
