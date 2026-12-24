## ADDED Requirements

### Requirement: A Spot notice first signals only the runner process
After the interruption marker, the bootstrap MUST send `SIGTERM` to the one-job runner process that the poll started, and to no other process. It MUST select it by its account, its exact program path, its mode and its parent. While no such process exists, it MUST look again until the notice window of 120 seconds ends, and MUST NOT signal any process.

#### Scenario: The path of the job contains the name of the runner
- **WHEN** the notice arrives while a job runs in a work directory whose path contains the name of the runner
- **THEN** the runner process gets `SIGTERM`, and the job's processes and the wrappers of the poll do not

#### Scenario: The runner starts after the notice
- **WHEN** no runner process exists at the notice and one starts inside the window
- **THEN** that runner gets the signal

### Requirement: Leftover processes of the job cannot hold back the result
When the signalled runner still runs 5 seconds after the signal, the bootstrap MUST send `SIGKILL` to every other process of the job account, and MUST do so again each second until the runner ended or the watch ends. It MUST read the account of a process directly before it signals it. It MUST NOT signal the runner, process 1, its own process or a process of another account.

#### Scenario: A process left the process group of its step
- **WHEN** the runner waits for a process that holds the output of a step
- **THEN** that process is ended and the runner can report the result

#### Scenario: The runner ends in time
- **WHEN** the runner ends in the first 5 seconds after the signal
- **THEN** no other process is signalled

### Requirement: The console shows if the signalled runner ended
After a delivered signal the bootstrap MUST print exactly one marker, `bootstrap spot-runner outcome=ended` or `bootstrap spot-runner outcome=running`, and MUST NOT watch the runner after the notice window. The marker MUST NOT state a job result. The exit trap MUST let the watcher print it before the shutdown.

#### Scenario: The runner ends at once
- **WHEN** the runner ends and the bootstrap exits before the next check of the watcher
- **THEN** the console shows `outcome=ended` before the shutdown

#### Scenario: The runner does not end
- **WHEN** the runner still runs near the end of the window
- **THEN** the console shows `outcome=running` and the watcher ends
