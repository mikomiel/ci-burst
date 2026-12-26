# Spec Delta

## ADDED Requirements

### Requirement: A batch leaves out a pool that was rejected for capacity
After a definite capacity rejection, later workers of the same `apply` pass MUST NOT send a request to that pool. The controller MUST NOT persist this: a later pass MUST evaluate the pool again. No other outcome removes a pool.

#### Scenario: A later worker of the batch
- **WHEN** a pool rejects the first worker for capacity and another pool accepts it
- **THEN** the later workers of the batch are placed without a request to the rejected pool

#### Scenario: The next pass
- **WHEN** a later `apply` pass admits a worker
- **THEN** the previously rejected pool is tried in its normal order

#### Scenario: The remaining pools are exhausted
- **WHEN** every remaining pool rejects a later worker for capacity
- **THEN** the batch stops with `capacity_exhausted` and the started workers stay in place
