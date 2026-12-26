# Tasks

## 1. Pull request A: options and image content (under about 400 net lines)

- [x] 1.1 Add `refresh --inputs FILE` with the closed key set and each refusal.
- [x] 1.2 Add `refresh --check` with digest, match and every refusal before the first change.
- [x] 1.3 Copy `deploy/runner/image` in the Dockerfile and allow it in `.dockerignore`.
      Correct the script docstring that says the controller never runs it.
- [x] 1.4 Test each option and refusal, and that the image has the script and its recipe.
- [x] 1.5 Describe the inputs file in `docs/warm-image.md`.
- [x] 1.6 Add `refresh --no-prune`, and let `prune` skip an image that is being created.

## 2. Pull request B: schedule (after A, under about 400 net lines)

- [x] 2.1 Add `deploy/ci-burst-image-refresh.py`: lock, copies, container, publish, state,
      textfile.
- [x] 2.2 Add `ci-burst-image-refresh.service` and `.timer`; keep them out of the default
      unit list of `ci-burst-refresh`.
- [x] 2.3 Test the mounts: only the image-build credential, no token, no ledger.
- [x] 2.4 Test equal and changed inputs, failed canary, moved pin, busy lock, hold, A-B-A,
      both limits, killed run, missing inputs file, unreadable state, and that the prune
      runs under the live lock and the build without it.
- [x] 2.5 Document in `docs/warm-image.md` setup, inputs file permissions, identity, reset,
      rollback, the two alerts, what the policy does not limit and how to turn it off.
- [x] 2.6 `npm run check:lint`, `npm run check:policy` and `npm run check:spec` pass.
- [x] 2.7 Make the live file on the host and read only the version from the build copy. Test
      changed keys, link, FIFO, large file, rollback and equality with `worker_image.py`.

## 3. Pull request C: policy (maintainer merge)

- [x] 3.1 Add the `aws:TagKeys` condition to `LaunchOnlyTaggedBuilders` and
      `TagOnlyOnCreation`, with a test.

## 4. Operator pilot (separate approval; billable; not product source work)

- [x] 4.1 Create the image-build identity and install its credential directory. Confirm
      that it cannot read the runner token parameter.
- [x] 4.2 Confirm that a builder starts and images with the tag condition, and that a
      launch with a controller tag is denied.
- [x] 4.3 Make the consumer deployment replace the inputs file atomically.
- [x] 4.4 Run with inputs equal to the pinned image. Confirm that no machine starts.
- [x] 4.5 Change the inputs. Confirm a tested and pinned image without a manual step.
- [x] 4.6 Make the canary fail. Confirm an unchanged pin and the result in the metrics.
- [x] 4.7 Roll back a scheduled promotion. Confirm `held` and no build.
- [x] 4.8 Stop a run during a build. Confirm that the builder ends.
- [x] 4.9 Confirm both alerts, then confirm that turning it off raises none. Both rules
      evaluated live data without an error, and rule tests cover each limit. Neither fired
      in the pilot. Turning it off removes the series, so the two conditions have no result;
      a rule that also alerts on missing data must be paused first (`docs/warm-image.md`).
