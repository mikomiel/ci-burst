## ADDED Requirements

### Requirement: Notification channels are optional and take their secrets from files
Configuration MAY hold `notify.apprise` (`url_file`), `notify.ntfy` (`url_file`, optional `token_file`) and `notify.pushover` (`token_file`, `user_file`). Each value MUST be an absolute path, read under the rules of a Forgejo token file. An address MUST use `https` without user information, and a redirect MUST be refused. Without a `notify` table nothing MUST change.

#### Scenario: The address is not https
- **WHEN** an address file holds an `http` address
- **THEN** no request is sent and the run result names the channel and `NOTIFY_URL_REFUSED`

### Requirement: Export sends one message for each change of state
Only `export` MUST send, after it published its files. It MUST report `budget_used_up` while the remaining allowance is below the reservation of one launch, and `router_down` while a configured router is not running. For each channel, a run MUST compare this state with the last saved delivered state and send one message for all differences. An unknown state MUST change nothing.

#### Scenario: The router stays stopped
- **WHEN** two runs in a row see a stopped router
- **THEN** each channel gets one message

#### Scenario: The budget allows a launch again
- **WHEN** a channel got the start of `budget_used_up` and the remaining allowance covers a launch
- **THEN** that channel gets one message of the end

### Requirement: A failed channel affects neither the run nor other channels
A run MUST wait at most 3 seconds for a request, with at most one for each channel. A failure MUST NOT change the exit status or the published files, and MUST be reported as channel and reason code only. Delivery is best effort: a later run MUST compare again with the last saved delivered state, so a message MAY repeat, and a start or an end MAY be omitted when the state changed back. Damaged state MUST count as empty.

#### Scenario: One of two channels answers with an error
- **WHEN** one channel fails and the other succeeds, and the next run sees the same state
- **THEN** only the failed channel gets the message again

#### Scenario: The state changes back before a delivery
- **WHEN** the message of a start failed and the event is over in the next run
- **THEN** no message is sent

### Requirement: A message holds no identifying detail beyond the deployment name
A message MUST hold only fixed sentences and the deployment name. It MUST NOT hold an amount, repository name, address or identifier. An address or token MUST NOT appear in an output of ci-burst.

#### Scenario: The budget is used up
- **WHEN** the message for `budget_used_up` is sent
- **THEN** it holds the deployment name and the sentence, and no amount
