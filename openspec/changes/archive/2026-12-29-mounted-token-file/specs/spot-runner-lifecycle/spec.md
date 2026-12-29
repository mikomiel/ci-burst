## ADDED Requirements

### Requirement: The registration prune uses its own token source
Configuration MUST accept exactly one of `registration_cleanup.token_env` or `registration_cleanup.token_file`, resolved and loaded as the queue token is. The loader MUST refuse when both sections configure the same resolved token file. An `--apply` run MUST refuse with `CONFIG_INVALID` before any request or write when both configured sources yield the same non-empty token value.

#### Scenario: Both sections name the same token file
- **WHEN** `[forgejo].token_file` and `[registration_cleanup].token_file` resolve to the same path
- **THEN** configuration loading refuses with `CONFIG_INVALID`

#### Scenario: Distinct token files hold the same value
- **WHEN** `--apply` runs and the queue and prune token sources yield the same non-empty token value
- **THEN** the run refuses before listing or writing and the refusal does not contain the token
