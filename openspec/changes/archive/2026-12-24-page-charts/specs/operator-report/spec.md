## ADDED Requirements

### Requirement: The report shows when workers were in use
The report MUST give the largest number of workers in use at the same time for each of the last 96 quarters of an hour in UTC, the current one included, from the start and end times in the ledger. A row that ended without an instance MUST NOT count. The page MUST draw these values, the workers of each day and the estimated cost of each day as charts without a script, and MUST mark the limit in the first chart as the current one.

#### Scenario: One worker replaces another
- **WHEN** a worker starts at the moment at which another one ends
- **THEN** the quarter of an hour shows one worker and not two

#### Scenario: A worker ends on the boundary
- **WHEN** a worker ends at the first moment of a quarter of an hour
- **THEN** it does not count in that quarter

#### Scenario: A time in the ledger is after the report
- **WHEN** the clock stepped back and the start of a worker in use is later than the time of the report
- **THEN** the worker counts in the current quarter of an hour
