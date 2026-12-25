## ADDED Requirements

### Requirement: An invalid token is refused before a request
A queue or registration list read MUST refuse with `FORGEJO_TOKEN_INVALID`, and send no request, when the token holds a character that is not printable ASCII or is a space. The refusal MUST name the token variable and MUST NOT hold the token.

#### Scenario: The token ends with a line break
- **WHEN** the token variable holds a value that ends with a line break
- **THEN** the read is refused and no request is sent
