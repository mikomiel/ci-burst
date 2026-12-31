# Operator panel

A read-only page shows the settings, their history and the estimated cost. A
command on the controller host changes four of the settings.

## The report

```sh
python -m ci_burst report --config deployment.toml [--format json|html] [--output PATH]
```

`report` reads the deployment TOML, the ledger, the directory of `export`
beside it and the [operator pause](container.md#pause-and-resume) file in
`/var/lib/ci-burst-pause`. It makes no cloud or queue call and needs no
credential and no network. The default format is JSON. The page shows, in this order:

1. When it was made, the workers in use out of the limit, and warnings. Workers
   in use are the ledger rows that have not ended, unresolved launches included.
   While new workers are paused, the first warning says so, with the reason and
   the end in UTC, or that the pause state cannot be read. An unreadable state
   does not refuse the report. The JSON format also has a `pause` block.
2. A chart of the last 24 hours: the most workers at the same time in each 15
   minutes, by UTC time. The dashed line is the current limit, not an earlier one.
3. The estimated cost of today, the budget window against the allowance, the last
   7 and 30 days, and each of the last 30 UTC days with its number of workers, as
   two charts and a table that opens.
4. The four settings that [a command](#change-a-setting) changes, the template version, the instance
   types and the Region.
5. The newest 40 changes of settings, as old value and new value. A change of one of
   the four that is still in force has the command that restores the old value.
6. Where to change a setting, and the commands that stop new workers.

Limits:

- Every cost is an estimate from the ledger and not the AWS bill
  ([Cost tracking](costs.md)). A worker's
  whole cost belongs to the UTC day on which it was requested. The two periods
  include today.
- A chart shows the number of a column under the pointer. The JSON format has
  every number, the 15-minute values in `running`.
- The page has no script, so it cannot calculate its own age. It states its time
  and says when it is old. It is made again only while its timer runs.
- It warns when `export/observed.json` was last saved more than 15 minutes
  before the page was made, or when the last fleet snapshot in the ledger is that
  old. Without a fleet snapshot, it cannot tell that `apply` has stopped.
- A zone with its own template version is not shown, only that it is possible.
  For a setting that is not on the page, the history says only that it changed.
- It holds no token, account, address or repository name, but it shows the
  deployment name, settings, costs and the reason of a pause. Treat it as private.
- More than 100,000 launches in 30 days refuse the report.

A configuration or ledger that cannot be read exits `2` and leaves the old file as
it was. `--output` replaces the file by a rename and gives it mode `0644`. It
refuses (`OUTPUT_REFUSED`) a link, a target that is not a regular file, a missing
directory, the configuration file and any path in the directory of the ledger,
of `export` or of the pause file.

The ledger uses SQLite's rollback journal and not WAL, so a read-only mount is
enough. After a crash of `apply` in the middle of a write, the journal needs a
writer: the report then refuses with `STATE_UNREADABLE` until the next `apply`.

### Install the page units

On the scaler host, from the checkout, after the image has the `report` command:

```sh
install -d -o 10001 -g 10001 -m 0755 /var/lib/ci-burst-page
install -m 0644 deploy/ci-burst-page.service deploy/ci-burst-page.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now ci-burst-page.timer
```

`ci-burst-page.service` replaces `/var/lib/ci-burst-page/index.html` about every
five minutes. Its container has no network and no credential, and it can write
only that directory. A failed run leaves the old page and a failed unit.

The refresh does not compare these two units: they are not in its
`CI_BURST_UNITS` list, because a host that has not installed them would then
report `units_drift`. After an update, compare them by hand.

The product does not serve the page. The deployment serves that one file with a
web server of its own, and it owns the address, the encryption and the access
control. Do not serve `/var/lib/ci-burst`. A compromised container can leave a link
in the page directory: configure the web server not to follow links there, and do
not copy the page as root. To remove the page, disable the timer and delete the
two units and the directory.

## Change a setting

The deployment TOML stays the only owner of every setting. One command changes
`controller.max_instances`, `controller.min_queue_wait_seconds`, `budget.allowance`
and `aws.max_spot_price`; edit every other setting by hand.

Install it on the scaler host, from the checkout, after the image has the
`settings` command. After an update, compare it by hand: the refresh does not.

```sh
install -m 0755 deploy/ci-burst-settings.sh /usr/local/sbin/ci-burst-settings
```

Run it there, as root. Without `--apply` it only shows the effect:

```sh
ci-burst-settings controller.max_instances=4
ci-burst-settings controller.max_instances=4 --apply
```

1. Read the preview: the old and new values, the old and new hourly ceiling (all
   workers at the highest price plus `budget.incidental_per_hour`) and the `undo`
   command. Keep that command.
2. A change that raises the allowance or the hourly ceiling is refused
   (`RAISE_REFUSED`). Add `--allow-raise` only when the operator intends it.
   The `undo` command and the restore command of the page do not contain it. Add
   it when the higher old value raises the allowance or the hourly ceiling.
3. Run it again with `--apply`.
4. Copy the changed file to the cleanup host. It has its own copy, and both must stay
   [identical](deployment.md#5-write-the-deployment-toml).

- `--expect SETTING=VALUE` refuses when the file has another value. The page and
  `undo` print it.
- The next `apply` pass uses the new value: normally after about a minute, and up
  to about six minutes while a pass runs. A lower value ends no running worker. In
  an urgent case, [stop new workers](container.md#rollback) first.
- Only the value changes. Comments, owner and mode stay. A setting that is absent or
  is not on one plain `name = value` line is refused (`SETTING_REFUSED`): edit it by
  hand. The loader checks the new file before it is installed.
- `--apply` takes the lock that `worker_image.py` takes. An image command holds it
  until it ends, a build for up to hours. The command then changes nothing and
  names the stop procedure.
- A refused or failed run changes nothing. An editor does not take the lock: do not
  edit the file by hand during `--apply`.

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
- `aws.prefer_cheaper_by_percent`, only when it is above `0`;
- `aws.watch_instance_types` and `aws.watch_saving_percent`, only with a watch list;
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
