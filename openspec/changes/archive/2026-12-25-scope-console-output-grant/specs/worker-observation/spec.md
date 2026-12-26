## ADDED Requirements

### Requirement: Console grant covers owned instances only
The shipped example scaler policy MUST allow `ec2:GetConsoleOutput` only on an instance whose `ci-burst:managed` tag is `true` and whose `ci-burst:deployment` tag equals the deployment name.

#### Scenario: An instance without the deployment's tags
- **WHEN** the scaler identity asks for the console of an instance that lacks either tag value
- **THEN** the shipped policy does not allow the read
