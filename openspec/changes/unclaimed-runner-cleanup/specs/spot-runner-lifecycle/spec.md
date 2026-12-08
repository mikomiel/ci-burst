# Spec Delta

## ADDED Requirements

### Requirement: The runner name is recorded from the provider
While the provider lists an owned instance, `apply` MUST record the runner name that the worker registers with: the exact prefix `burst-` plus the first label of the instance's private DNS name. It MUST take the name from the provider read only. It MUST NOT take it from console text or from the registration list.

#### Scenario: Instance is listed with a private DNS name
- **WHEN** the provider lists an owned instance that has a private DNS name
- **THEN** the ledger row of its operation holds the derived runner name
- **AND** a later pass does not overwrite a recorded name with a different one

#### Scenario: Instance has no usable name
- **WHEN** the private DNS name is absent, empty or has an unexpected shape
- **THEN** no name is recorded
- **AND** that worker is never a cleanup match

#### Scenario: Console reports a hostname
- **WHEN** a console line carries a hostname
- **THEN** it is not recorded as a runner name
- **AND** it cannot make a registration a cleanup match

### Requirement: Only an ended worker's own registration is deleted
`apply` MUST delete a registration only when its name equals the recorded name of an operation that is terminal with a final provider state and of no live operation, and it is ephemeral and offline. It MUST NOT delete by age. It MUST NOT delete a non-ephemeral runner or a name outside the exact `burst-` prefix plus a recorded name. Any doubt MUST skip.

#### Scenario: Exact match to an ended worker
- **WHEN** an ephemeral offline registration has the recorded name of a terminated worker
- **THEN** the controller re-reads it by identifier and deletes it by identifier
- **AND** the result counts one deleted

#### Scenario: Old registration without a recorded name
- **WHEN** an ephemeral offline registration matches no recorded name
- **THEN** it is skipped whatever its age
- **AND** it stays registered

#### Scenario: Persistent runner has a recorded name
- **WHEN** a registration with a recorded name is not ephemeral
- **THEN** it is skipped and never deleted

#### Scenario: Name matches only by prefix
- **WHEN** a registration name starts with `burst-` and does not equal a recorded name
- **THEN** it is skipped

#### Scenario: A live worker derives the same name
- **WHEN** the same derived name belongs to an instance that is not in a final provider state
- **THEN** the registration is skipped
- **AND** the result reports the reason `name_in_use`

#### Scenario: A live worker has no usable name
- **WHEN** a listed instance that is not terminated derives no runner name
- **THEN** no registration is deleted in that pass
- **AND** the result reports the reason `identity_unknown`

#### Scenario: The name is not unique
- **WHEN** two registrations carry the same name
- **THEN** neither is deleted
- **AND** the result reports the reason `ambiguous_name`

#### Scenario: Provider state is not final
- **WHEN** the recorded operation is not terminal or its provider state is not final
- **THEN** the registration is skipped

### Requirement: The registration is re-read before the delete
Before each delete the controller MUST re-read the registration. It MUST delete only when the re-read shows the same identifier and name, ephemeral true and status `offline`. A `404` on the re-read or the delete MUST count as already removed. A re-read that cannot be parsed MUST skip.

#### Scenario: Registration is already gone
- **WHEN** the re-read or the delete returns `404`
- **THEN** the result counts one deleted
- **AND** no error is reported

#### Scenario: Registration has reconnected
- **WHEN** the re-read shows `active` or `idle`
- **THEN** no delete is sent
- **AND** the result counts one skipped with the reason `not_offline`

#### Scenario: Registration changed
- **WHEN** the re-read shows another name, another identifier or a non-ephemeral runner
- **THEN** no delete is sent
- **AND** the result counts one skipped with the reason `changed`

#### Scenario: Re-read cannot be parsed
- **WHEN** the re-read response is malformed or has an unknown status
- **THEN** no delete is sent
- **AND** the result counts one skipped

### Requirement: Existing leftovers are not removed automatically
The controller MUST NOT delete a registration whose worker has no recorded name. Registrations that predate recorded names MUST stay until an operator removes them by the documented procedure.

#### Scenario: Registration from before names were recorded
- **WHEN** an ephemeral offline registration has no recorded name in the ledger
- **THEN** the controller leaves it
- **AND** the operator guide describes how to remove it by hand
