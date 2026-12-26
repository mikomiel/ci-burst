# Design

## Decisions

| Decision | Reason | Rejected |
|---|---|---|
| The timer runs on the host of the controller. | The pin is there. No remote access to the controller. | A timer elsewhere that copies the TOML back. |
| The consumer delivers its inputs as one JSON data file, replaced atomically by its deployment of the main branch. | No consumer code, checkout or forge credential on the host. | The hook command of the issue. |
| The controller image carries `deploy/runner/image`. | Script, recipe and package come from one commit and update with the normal image deployment. | A mount of the host checkout, whose working tree does not advance. |
| One host program, `deploy/ci-burst-image-refresh.py`, standard library only. | Locks, TOML reading and state in one testable file. | A shell script with a helper. |
| The run works on a copy of the TOML. It locks the live file for the decision and the prune, and again to publish, not during the build. | The prune sees the live pins, and settings can change during a build of several hours. | Holding the live lock for the whole run, or a second lock file, which does not reach a manual run on another host. |
| At least 6 h between builds, at most 2 builds for one digest. | Bounds cost. One retry covers a passing package-host error. | No retry, as the issue says, or no bound. |
| A rollback of the last scheduled promotion holds. | A schedule must not undo an operator decision. | A rebuild on every mismatch, or a history of digests that also holds a revert of the inputs. |
| A flat JSON state file and one textfile. | Enough for limits and alerts. | A ledger or a stage machine. |
| A separate AWS identity with the image policy. | The controller identity gets no image rights. | Reuse of the scaling credential. |
| Optional and off by default. | Many installations have no warm image. | Enabled on installation. |

## Inputs file and check

The file is one JSON object with string values. The only keys are `WARM_SRC_URL`,
`WARM_SRC_SHA256`, `WARM_COMMANDS`, `WARM_GATE_COMMAND`, `WARM_SRC_STRIP_COMPONENTS`,
`WARM_LIFETIME_SECONDS` and `WARM_CANARY_COMMAND`.

`refresh --inputs` refuses a missing or invalid file, another key, and a URL with a query
string or user information (it can be a credential). The presigned URL of the manual runbook
therefore does not work here. The commands run only on the builder and the canary. Who can
write the file decides the content of the image, so it needs the protection of the consumer
main branch.

`refresh --check` changes nothing. It prints the digest and whether the pinned image carries
it. When the image does not match, it also runs the checks that `refresh` makes before its
first change: the inputs, a movable pin, the network settings and a builder at work. A
configuration error therefore uses no attempt.

## Controller image

The Dockerfile copies `deploy/runner/image` to `/srv/ci-burst/deploy/runner/image`.
`.dockerignore` denies by default and must allow that path.

## One run

1. Take a lock in the state directory. A second run ends and changes nothing.
2. Without an inputs file, end (see "Turned off").
3. Lock the live file as `ci-burst-settings.sh` does (`flock` and the same-inode check) with
   a bounded wait. Copy the inputs file and the live TOML into a new work directory that the
   container user owns. Read the pin of the copy.
4. Run `refresh --check`. When the image matches, record `current` and end.
5. When the digest is the last promoted one, record `held` and end. When a limit applies,
   record `waiting` and end.
6. Run `prune --keep 1 --apply` on the copy. A snapshot that stays does not stop the run.
   Record the attempt with the result `unfinished`, release the lock and run
   `refresh --no-prune` on the copy. The attempt counts, however it ends.
7. The new version is the pin of the copy, the only value that the host reads from it. An
   unmoved pin means `failed`. A moved pin is published even when `refresh` ended with 1, as it
   does when a snapshot stayed.
8. Lock the live file again and compare its pin with the pin of step 3. Run `promote N` on a copy of
   the current live file as a check. The host makes the new file from the live bytes: it moves
   the pin and writes the record as `worker_image.py` does. It keeps owner and mode, checks that
   the live file did not change, and renames the new file into place. A rollback does the same.
9. Print the rollback command with host paths.

A manual command can run during the build. A `prune` keeps the new image: it skips an image
that is still being created, and after that the image is the newest. A `build` or `refresh`
stops at the builder at work. A `promote` or a rollback moves the live pin.

When the pin moved during the build or the lock stays busy, the live pin does not change and
the run is `failed`. The new image stays. `prune --keep 1` keeps the newest image, so a later prune
deletes it only after a newer image exists.

The container runs `localhost/ci-burst:latest` with `python` as entry point. It gets the
work directory and the image-build credential directory at `/etc/ci-burst/aws`. It gets no
scaling credential, no Forgejo token and no ledger directory. The service is a oneshot with a
start timeout of 10 h. On stop, the program stops the container and waits, so
`worker_image.py` can terminate its builder. A tool that renders the TOML must get the new
pin in its source, else it moves the pin back and the run reports `held`.

## State, limits and hold

The state directory is `/var/lib/ci-burst-image-refresh`. The state has these fields:
`digest`, `builds`, `last_build`, `promoted_digest`, `last_check`, `mismatch_since`,
`result`. `builds` counts for `digest` and restarts when the digest changes. So the minimum
time between builds is the only bound when inputs alternate.

Only the last promoted digest holds: inputs from A to B and back to A build again, and a
rollback from B still holds. The program records `promoted_digest` before the rename and
restores it when the rename fails. A kill between the two can cause a false `held`.

To reset, the operator deletes the state file. This also ends a hold. An unreadable state
file stops the run before any build.

Results: `current`, `promoted`, `held`, `waiting` (time or count limit), `no_inputs`,
`failed`, `unfinished`. The reason of `failed` goes to the journal. The exit status is 1 for
`failed`, else 0.

The state and the textfile are written with a rename, after the check and at the end of
every run. The textfile has the time of the last completed check, the last result, the match,
the time since which it does not match, and the builds for the digest. Example alerts: no
match for more than 24 h; no completed check for more than 12 h. The timer starts
a run 1 h after the last one ended. The second limit must be longer than the start timeout
plus that hour, because no check runs during a build.

## Turned off

Without an inputs file, a host that never completed a check records `no_inputs`, with exit 0
and no check time. When the file disappears after a check, the run is `failed`. To turn the
schedule off, disable the timer, stop the service, which also ends a build, and delete the
textfile, else the check alert fires.

## Identity

Read from `deploy/iam/image-build-policy.json`. It allows these: describe calls on `*`
(`DescribeLaunchTemplateVersions` returns template user data); launches from any AMI of the
Region in the named subnet and security group, with the builder tag and no instance profile;
console, image and termination for tagged builders; any new version of the one worker
template; deletion of tagged images, the pinned one included. It allows nothing outside EC2,
so no read of the runner token parameter, and no change of the default template version.

A separate pull request adds `ForAllValues:StringEquals` on `aws:TagKeys` with the three tag
keys of a builder to `LaunchOnlyTaggedBuilders` and `TagOnlyOnCreation`, beside the existing
`RequestTag` condition. The identity then cannot add the ownership tags of the controller.
An operator must have this condition before the schedule is enabled. The pilot proved it:
a launch with a controller tag was denied. The policy does not limit the instance type or
the instance count, so it is not a cost bound.

## Failure behavior and evidence gaps

Every failure before the rename leaves the live file unchanged. A failed build or canary
removes its image. A killed run can leave an image and a builder; the lifetime timer ends the
builder, and until then a run is `failed`. The pilot stopped a run during a build through
systemd and Podman: the builder ended at once and the result was `failed`.
