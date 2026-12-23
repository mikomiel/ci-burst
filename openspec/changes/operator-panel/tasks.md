# Tasks

Product source only; no deployment, credential or cloud change. Parts 2 and 3
add their requirements to this change before their code.

## 1. Configuration history

- [x] State the changed non-goal and the agent rule in `AGENTS.md`.
- [x] Record configuration changes in `export`, under its directory locks.
- [x] Update the one-writer requirement and the operator documentation.

## 2. Report and page

- [ ] Add `report` with JSON and HTML output and the page file. All values are escaped; the page has no script and no form.
- [ ] Label every cost as an estimate. Count as unsettled only an ended or failed row that has an instance.
- [ ] Treat the history as untrusted input: a command on the page holds only values that pass the settings parser and formatter, and names the value it expects to replace.
- [ ] Say when the current settings are not in the history.
- [ ] Show the full stop procedure of `docs/container.md`, not the timer command alone.

## 3. Settings command and host script

- [ ] Add `settings`: a preview that validates a candidate file with the existing `load`.
- [ ] Refuse a raise of the allowance or of the worst-case hourly rate without `--allow-raise`, and a value that differs from the expected one.
- [ ] Add the host script: lock the file, confirm that the path still names the locked file, record its checksum, then render, check the checksum again and rename.
- [ ] On a held lock, say that an image command holds it and name the stop procedure. On a failed run, print its output to stderr and write nothing.
- [ ] State when a change applies: the next pass, normally after about a minute and up to about six minutes while a pass runs.
- [ ] Sync the delta into `openspec/specs/` and archive this change.
