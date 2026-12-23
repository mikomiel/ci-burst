# Tasks

Product source only; no deployment, credential or cloud change. Parts 2 and 3
add their requirements to this change before their code.

## 1. Configuration history

- [x] State the changed non-goal and the agent rule in `AGENTS.md`.
- [x] Record configuration changes in `export`, under its directory locks.
- [x] Update the one-writer requirement and the operator documentation.

## 2. Report and page

- [x] Add `report` with JSON and HTML output and the page file. All values are escaped; the page has no script and no form.
- [x] Label every cost as an estimate. Count as unsettled only an ended or failed row that has an instance.
- [x] Treat the history as untrusted input: show only values that pass the validators, and print no command that holds one of them.
- [x] Say when the current settings are not in the history.
- [x] Show the full stop procedure of `docs/container.md`, not the timer command alone.

## 3. Settings command and host script

- [x] Add `settings`: a preview that validates a candidate file with the existing `load`.
- [x] Refuse a raise of the allowance or of the worst-case hourly rate without `--allow-raise`, and a value that differs from the expected one.
- [x] A command that the page prints from the history holds only values that pass the settings parser and formatter, and names the value it expects to replace.
- [x] Add the host script: lock the file, confirm that the path still names the locked file, record its checksum, then render, check the checksum again and rename.
- [x] On a held lock, say that an image command holds it and name the stop procedure. On a failed run, print its output to stderr and write nothing.
- [x] State when a change applies: the next pass, normally after about a minute and up to about six minutes while a pass runs.
- [x] Sync the delta into `openspec/specs/` and archive this change.
