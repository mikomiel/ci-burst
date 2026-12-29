## MODIFIED Requirements

### Requirement: An invalid token is refused before a request
A queue, registration list or registration delete request MUST refuse with `FORGEJO_TOKEN_MISSING` or `FORGEJO_TOKEN_INVALID`, and send no request, when its configured token source is missing, unreadable or unsafe, or the token holds a character that is not printable ASCII or is a space. The refusal MUST name the configuration source and MUST NOT hold the token.

#### Scenario: The token ends with a line break
- **WHEN** the token variable holds a value that ends with a line break
- **THEN** the read is refused and no request is sent

#### Scenario: The token file is not a safe regular file
- **WHEN** a configured token file is a link, a FIFO, larger than 4096 bytes, not regular or has a world-access bit
- **THEN** the read is refused with `FORGEJO_TOKEN_INVALID` and no request is sent

#### Scenario: The token file carries one trailing newline
- **WHEN** a `0600` or `0640` token file holds a printable-ASCII token followed by one newline
- **THEN** the request uses the token without that newline

## ADDED Requirements

### Requirement: A Forgejo token comes from one configured environment variable or file
Configuration MUST accept exactly one of `forgejo.token_env` or `forgejo.token_file`. A relative `token_file` path MUST resolve against the configuration file directory. A token file MUST be opened without blocking and without following a link, be a regular file of at most 4096 bytes, have no world-access bits (`st_mode & 0o007 == 0`), contain UTF-8 text with at most one trailing newline, and hold a non-empty printable-ASCII token without a space. Its value MUST NOT appear in a refusal.

#### Scenario: Both or neither source is configured
- **WHEN** `[forgejo]` sets both `token_env` and `token_file`, or sets neither
- **THEN** configuration loading refuses with `CONFIG_INVALID`

#### Scenario: A relative token path is resolved beside the configuration file
- **WHEN** `forgejo.token_file` is relative
- **THEN** the loader resolves it against the directory of the configuration file
