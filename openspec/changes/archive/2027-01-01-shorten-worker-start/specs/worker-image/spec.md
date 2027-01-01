## ADDED Requirements

### Requirement: Worker start does not wait for unused work
The image recipe MUST disable and mask the service of every server that it installs only for its binaries. The runner bootstrap MUST NOT walk the files of the cache before the job starts: it MUST change the owner of only the runner home and the registration file. A cache in the image MUST already belong to the job account.

#### Scenario: A server package is installed for its binaries
- **WHEN** a worker boots from the image
- **THEN** no PostgreSQL or nginx server starts
- **AND** the binaries of both are present

#### Scenario: The image holds a warm cache
- **WHEN** the bootstrap has registered the runner
- **THEN** it changes the owner of the runner home and the registration file
- **AND** it does not change the owner of the cache files
