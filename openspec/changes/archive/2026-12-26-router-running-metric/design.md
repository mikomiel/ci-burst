# Design

- `export` uses the existing read by id, which separates an unknown id from a failed read.
- The read is inside the time limit of the first console reads, so the longest run stays as long as before and fits the start timeout of the unit.
- An answer with an unknown state, another instance or more than one instance is not trusted, as a failed read.
- The digest of the configuration history leaves the key out while it is absent. Otherwise the update of the program would look like a change by the operator.
