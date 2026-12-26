# Design

## Decisions

| Decision | Reason | Rejected |
|---|---|---|
| `pause` is a host program, `deploy/ci-burst-pause.py`, installed as `/usr/local/sbin/ci-burst-pause`, standard library only. | It must see the running containers and write a root-owned file. A container that runs as uid 10001 can do neither. It works when the image is broken. | A subcommand of the image, which needs a writable root mount. A shell script like `ci-burst-settings`, which would have to escape free text into JSON and parse times. |
| State in `/var/lib/ci-burst-pause/pause.json`, directory `0755`, file `0644`, owner root. | Run-time state, outside the ledger directory that `apply` can write. uid 10001 can read it. | The ledger directory, where the controller could remove its own pause. The deployment TOML, where a pause would be a settings change. |
| The containers mount the directory read-only. | A rename replaces the inode. A mount of the file alone would keep the old one. | A file mount. |
| The units create the directory with `StateDirectory=ci-burst-pause` and `StateDirectoryMode=0755`. | `podman` fails when a mount source is missing. No extra install step. | A manual `install -d`. |
| The path is fixed. Tests can pass another one to the reader. | One installation has one controller. | A configuration key. |
| A new module `ci_burst/pause.py` reads the file. It imports no provider module. | One reader for the controller, `export` and `report`. The Azure work (#322, #325) moves request code and does not touch it. | A check in the AWS adapter, once for each provider. |
| The maximum length of a pause is 7 days. | Long enough for a long weekend of maintenance. A longer stop is the "Rollback" procedure. | No maximum, which permits a forgotten pause. |

## Launch paths and the check

`Aws.run_spot` has one caller, `Controller._send`. Each launch request passes there:

| Path | Function chain |
|---|---|
| Resume of an unresolved intent | `_apply_pass`, `_resume`, `_send` |
| First request of each worker of a batch | `_apply_pass`, `_launch`, `_send_candidates`, `_send` |
| Capacity fallback to the next pool | `_send_candidates`, `_send` |

The guarantee is in `_send`: it reads the pause directly before `run_spot`. When paused, it
sends nothing and reports `wait` with the reason. For a first attempt it releases the
operation with `fail_without_reservation`, because only a definite capacity rejection can
come before it. For a resume it changes nothing in the ledger. It returns the outcome
`paused`. `_send_candidates` returns on that outcome without an attempt record. `_launch`
reports `launched` when an earlier worker of the batch was launched.

Two earlier reads of the same function prevent useless ledger writes and give the reason:

- `_apply_pass` skips `_resume` while paused. This is necessary: `_resume` returns from the
  pass, so an unresolved intent would otherwise block expiry for the whole pause.
- `_decide` returns `wait` with `paused` or `pause_unreadable` after the discrepancy check
  and before every other check. No price or template is read and no intent is written.

A pause that a pass has seen holds until that pass ends, also when the end time passes in
between. The pass skipped `_resume`, so a new worker could otherwise replace an unresolved
intent.

The pass still reconciles, expires, reads the queue, writes `queue-seen.json`, takes the
fleet snapshot and records its outcome. So the alerts for a finished pass and for the fleet
snapshot keep working. The recorded unmet demand is the real one. The `apply` exit status is
0, unless another cause refuses the pass.

`plan` sets the pause in its result before every early return. `explain` gets its text from
that result. The pause summary replaces the `UNRESOLVED_LAUNCH` text of
`ci_burst/explain.py`, which says that `apply` sends the launch again. `REASONS` gets
`paused` and `pause_unreadable`, so the metrics keep the codes.

A pause does not extend a limit of an unresolved intent. After more than 900 seconds, the
resume refuses it with the code of the first limit that passed
(`unresolved_intent_lifetime_short`, `unresolved_intent_lifetime_elapsed` or
`unresolved_intent_expired`) and the operator closes it with `close-intent`. A resend could leave a worker that expires during its job.

## State file

```json
{"version": 1, "since": 1800000000, "until": 1800003600, "reason": "router maintenance"}
```

| The reader finds | Result |
|---|---|
| No file or no directory | Not paused |
| A valid file with `until` in the future | Paused until that time |
| A valid file with `until` now or in the past | Not paused; the file stays |
| Anything else | Paused, `pause_unreadable`, no end time |

"Anything else" is: no permission, another open or read error, not a regular file, a link,
more than 4 KiB, invalid JSON, a wrong key set or type, `until` not after `since`, more than
7 days between them, or a reason that the writer would refuse.

Absent means not paused, so an installation without the mount keeps working. The cost: a
unit or a manual run without the mount does not see a pause. See "Old units and images".

## Time

`--until` is an ISO 8601 time with `Z` or a numeric offset, for example
`2027-01-05T18:00:00+01:00`. A time without a zone is refused, because the host zone is not
visible to the reader. The program stores whole epoch seconds and prints UTC. The end must
be in the future and at most 7 days ahead. The host clock decides. Containers use the same
clock. A clock that steps back makes a pause longer.

## The program

`--reason` is 1 to 200 printable characters on one line. It is published on the page and in
the metrics, so it must not hold a secret. The program says this in its help.

`pause` creates the state directory (owner root, mode `0755`) when no unit has started since
the install. `pause` and `resume` take a lock (`flock`) on the directory. `resume` without a
directory reports `not paused`. A write goes to a
temporary file in the same directory, then `fsync`, mode `0644`, rename and `fsync` of the
directory.

After the write, `pause` asks `podman` for a container named `ci-burst-apply` or
`ci-burst-manual`, and prints one of these:

- No pass is in progress.
- A pass is in progress. A request that it already sent can still start a worker. Each
  later request sees the pause.
- It cannot tell, with the same warning.

It always says that workers that run keep running. It does not wait and does not stop a
pass. It does not take the writer lock of the ledger, which could make a pass fail.

- `pause` during a pause replaces the reason and the end, shorter or longer, and prints the
  old ones. It also replaces an unreadable file.
- `resume` removes the file, also an unreadable one. Without a file it prints
  `not paused` and exits 0.
- A refusal exits 2 and changes nothing.

## Old units and images

The image follows `main` by itself and the units are installed by hand. So a new program can
meet an old unit or an old image, and then a pause would do nothing. Before it writes,
`pause` refuses when:

- the effective `ExecStart` of `ci-burst-apply.service` (`systemctl show`) lacks the
  read-only mount of the state directory, or the unit is not installed;
- the image `localhost/ci-burst:latest` lacks the label `ci-burst.pause-file=1`, which the
  Dockerfile sets.

It warns, and still pauses, when an installed `export` or `page` unit lacks the mount.
`resume` makes no such check.

Not covered: a later image rollback to a version without the label, and a manual `apply`
without the mount. `docs/container.md` gets the mount in the manual command and a note on
the rollback.

## Display

- `plan`, `apply` and `explain`: a `pause` block with `until` and `reason`, or
  `unreadable`.
- `report`: the same block, and a warning at the top of the page. The reason is escaped. The
  page stays without a form and keeps the "Rollback" commands. `report --output` refuses a
  path in the pause directory, as it does for the ledger and export directories.
- `export`: `ci_burst_pause_active` is always 0 or 1.
  `ci_burst_pause_until_timestamp_seconds` with the label `reason` exists only for a
  readable pause in force. The label is operator text, one series at most.
- The sample alert "Jobs wait and no worker comes" puts its whole condition in parentheses and
  adds `unless on(deployment) ci_burst_pause_until_timestamp_seconds` after them. Without the
  parentheses, `unless` binds only to the part after `or`. An unreadable pause has no
  such series, so the alert still fires for it.

The display can be late by one timer period of `export` (1 minute) or `page` (5 minutes).

## Credential boundary and evidence gaps

No container gets a new credential or a writable path. Root on the host can pause and
resume. A compromised `apply` container cannot change the state.

The pilot on one host proved the `StateDirectory` creation, the read-only mount and that
`pause` accepts a unit with the mount. It did not prove the refusal for an old unit, because
the program and the units were installed together; only unit tests cover that refusal. On a host with SELinux enforcing, the mount needs the
shared label, as the deployment TOML does.

## Open questions

None.
