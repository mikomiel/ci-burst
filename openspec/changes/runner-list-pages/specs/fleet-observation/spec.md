## ADDED Requirements

### Requirement: Complete registration list
A read of the registration list MUST follow the pages of the server to the end and MUST count each registration id once. It MUST refuse the whole read when a page is refused, or when the list is not complete within the configured Forgejo timeout. `prune-registrations` MUST use the same read.

#### Scenario: The list has several pages
- **WHEN** 65 registrations are listed in pages of 30
- **THEN** the read returns 65 registrations

#### Scenario: A runner moves to the next page during the read
- **WHEN** two pages hold the same registration id
- **THEN** it counts once

#### Scenario: A page holds only known registrations
- **WHEN** every id on a page was on an earlier page and the list is shorter than the server's total
- **THEN** the read continues

#### Scenario: A later page is refused
- **WHEN** the server refuses the second page
- **THEN** the read is refused and no count is published
