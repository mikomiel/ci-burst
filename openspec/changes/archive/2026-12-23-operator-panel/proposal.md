# Proposal

## Why

The operator cannot see the settings, their changes and the estimated cost in
one place, for example on a phone. A change of the deployment TOML is a hand
edit that leaves no history.

"A dashboard" was a non-goal. It now excludes a web service in the product and
not a generated page: a run writes one self-contained HTML file, and something
outside the product serves it. The page is read-only. It has no button and no
form. Settings change only by a validated command on the controller host, and
the deployment TOML stays their only owner.

## What Changes

- Part 1: `export` keeps a bounded history of configuration changes.
- Part 2: a read-only `report` command writes JSON, or HTML for the page file.
- Part 3: a `settings` command previews a change of four settings
  (`controller.max_instances`, `controller.min_queue_wait_seconds`,
  `budget.allowance`, `aws.max_spot_price`), and a host script applies it.

## Failure behaviour

- A history that cannot be read or written never stops `export`. The result
  carries the note `config_history_failed`.
- A report that cannot be built writes no page and changes nothing else.
- A refused or failed settings change leaves the deployment TOML untouched.

## Impact

- Non-goals: a listener or daemon in the product, forms or buttons, a settings
  overlay or a second owner of a setting, and any cost claim beyond an estimate.
- Credentials: the report and the settings preview need no cloud or queue
  credential. Serving the page and its access control belong to the deployment.
- The history is an operating record, not an audit. It does not see a change
  that is undone between two runs, and it holds no name and no reason.
