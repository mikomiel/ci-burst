# Tasks

- [x] 1.1 Filter the ledger reads of `apply` and `export`, and add the index.
- [x] 1.2 Test: no settled row is read; a settled operation with a living instance and a row with
      an unknown state still block a launch; a failed lookup stops the pass; an earlier file gets
      the index without a new schema version.
- [x] 1.3 Correct `docs/troubleshooting.md` and `docs/scheduling.md`.
