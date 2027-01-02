## 1. Acceptance

- [x] 1.1 Fail the new tests on the old code: no write for a run without new events, the same inode and unchanged earlier bytes for a run with new events, and the dropped incomplete last line.
- [x] 1.2 Validate the changed requirement in strict mode.

## 2. Implementation and verification

- [x] 2.1 Append new lines in place, rotate at the bound to half the bound, drop an incomplete tail before the next append.
- [x] 2.2 Update the observation guide and run the repository checks.
