# Operator panel

`openspec/changes/operator-panel/` owns the plan. The configuration history is
the part that exists; there is no report or settings command yet.

## Configuration history

Each `export` run compares the configuration that it loaded with the last line
of `config-history.ndjson` and appends one line when they differ. The file is in
the directory of the state file: `<ledger directory>/export/` for the shipped
unit, which needs no new mount or permission. All state files of one directory
share that history. A run outside the unit must therefore put its `--state-file`
in a directory of its own, or it records its configuration in the history of the
other runs. Only a host that runs `export` has one.

A line is one JSON object:

- `ts`: when `export` saw the change (UTC);
- `controller.max_instances`, `controller.min_queue_wait_seconds`,
  `budget.allowance`, `aws.max_spot_price`, `aws.launch_template_version` and
  `aws.instance_types`;
- `other_settings_sha256`: one digest of all other settings. No other value is
  stored. A zone candidate's own `launch_template_version` is part of the
  digest, so the line shows that something changed and not which version.

Limits:

- The time is when `export` saw the change, not when the file was edited.
- The order of the lines is the order of the changes. `ts` can step back with
  the host clock.
- A change that is undone between two runs is not seen. Nothing is recorded
  while `export` does not run or the file does not load.
- There is no name and no reason.
- It is not a tamper-proof audit: whoever can write the state directory can
  change it.
- A new release that adds a setting or changes a default can add a line in which
  only the digest differs.
- The file is bounded at 256 KiB, several hundred changes. The oldest lines go.

A history that cannot be read or written never stops the export. The result
carries the note `config_history_failed`, and stderr names the error type. A
link, a FIFO, a directory or a file above 256 KiB at that path is such a
failure; remove it, and the next run starts a new history.
