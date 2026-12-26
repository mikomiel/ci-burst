# Tasks

## 1. Pull request A: controller (under about 400 net lines)

- [x] 1.1 Add `ci_burst/pause.py`: the bounded read of the state file, with no provider import.
- [x] 1.2 Check the pause in `Controller._send`, `_apply_pass` and `_decide`, and handle the
      outcome in `_send_candidates` and `_launch`. Add the `pause` block to `plan` and `apply`.
- [x] 1.3 Add the pause texts and both reason codes to `ci_burst/explain.py`, and add
      `pause.py` to the sources of `tests/test_explain.py`.
- [x] 1.4 Add the label `ci-burst.pause-file=1` to the Dockerfile.
- [x] 1.5 Test: waiting jobs write no intent; a pause in a batch and before a fallback sends
      nothing more and holds no cost; an unresolved intent is not sent, keeps its row and does
      not block expiry; an ended pause and an absent directory change nothing; each unreadable
      case pauses; `explain` shows the pause over an unresolved launch.

## 2. Pull request B: program and units (after A, under about 400 net lines)

- [x] 2.1 Add `deploy/ci-burst-pause.py` with `pause` and `resume`.
- [x] 2.2 Add `StateDirectory` to `ci-burst-apply.service`, `ci-burst-export.service` and
      `ci-burst-page.service`, and the read-only directory mount to each.
- [x] 2.3 Test: each refused time and reason; the reader accepts what the program writes;
      replace and repair; resume without a pause; pause and resume without the state directory; an old unit and an old image refuse; each
      report of a pass in progress; units mount the directory read-only.
- [x] 2.4 Document in `docs/container.md` install, use, the mount in the manual command, what
      a pause does not stop, the image rollback note and that "Rollback" stays the emergency
      stop. Add the program to `docs/operations.md`.

## 3. Pull request C: display (after A, under about 400 net lines)

- [x] 3.1 Add the two pause series to `export`.
- [x] 3.2 Add the pause block and warning to `report` and the page, and refuse an `--output` path
      in the pause directory.
- [x] 3.3 Change the sample alert in `docs/observation.md` and describe the page in
      `docs/panel.md`.
- [x] 3.4 Test: series for none, readable, ended and unreadable pause; the page shows and
      escapes the reason; an unreadable state warns without a refusal; the sample alert names
      only published series and excludes a readable pause from both parts of its condition.
- [x] 3.5 `npm run check:lint`, `npm run check:policy` and `npm run check:spec` pass, also
      for each earlier pull request.

## 4. Operator pilot (separate approval; billable; not product source work)

- [x] 4.1 Install the program and the three units. Confirm that the directory is root-owned
      and that `pause` refused before the new `apply` unit was installed. The refusal was not
      observed: the program and the units were installed together. Unit tests cover it.
- [x] 4.2 Pause and queue a job. Confirm no launch, `paused` in `explain`, page and metrics,
      a quiet "no finished pass" alert and no "jobs wait" alert after 15 minutes.
- [x] 4.3 Confirm that the job gets a worker after the end time, without a command.
- [x] 4.4 Pause and resume. Confirm that the next pass launches.
- [x] 4.5 Pause while a worker runs. Confirm that it ends and that `reap` still works.
- [x] 4.6 Damage the file. Confirm no launch and the warnings, then repair with `resume`.
