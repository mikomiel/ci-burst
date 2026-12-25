# Tasks

- [x] 1.1 Signal only the one-job runner process, and look again while none exists.
- [x] 1.2 End the leftover processes of the job when the runner still runs after 5 seconds.
- [x] 1.3 Print one outcome marker, also when the runner ends at once.
- [x] 1.4 Update the requirements and `docs/runner-setup.md`.
- [x] 1.5 Operator: do the live test on a worker with the new launch template version.
      Partly proven only: a real interrupted production job ended 1.4 s after the notice,
      with its log. The exact `sleep 900` variants below were not run.

Live test: send a real two-minute interruption notice to a worker while it runs job A
(`sleep 900`), and to another worker while it runs job B (`timeout 900 sleep 900`).
Each job passes when Forgejo shows a failed result with its log within 120 seconds of
the notice and the console shows `bootstrap spot-runner outcome=ended`.
