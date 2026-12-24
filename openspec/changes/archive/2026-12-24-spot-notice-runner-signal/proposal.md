# Proposal

## Why

On a Spot notice the worker signalled every process of the job account with the name
of the runner in its command line. That includes processes of the job, because the
path of the work directory has the same name. The console did not show whether the
runner ended. In one observed case two jobs got no result from the worker.

## What Changes

- Only the one-job runner process gets `SIGTERM`.
- When it still runs after 5 seconds, every other process of the job account is killed.
- The watcher prints one marker that says if the runner ended inside the notice window.
- The guide describes what the pinned runner does on the signal.

## Impact

- The cause of the observed case is not proven. A local run of the pinned runner shows
  one possible cause: a process that left the process group of its step holds the
  output of the step, and the runner reports only after that process ended.
- The leftover step ends such a process, so the runner can report inside the window.
- The bootstrap changes, so an operator must publish a new launch template version.
