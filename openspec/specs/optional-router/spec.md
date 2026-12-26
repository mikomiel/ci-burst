# optional-router Specification

## Purpose

Give private worker subnets an outgoing path through one optional router that forwards only their
traffic, and that forwards nothing when its setup fails.

## Requirements

### Requirement: The router forwards only worker traffic
The router MUST accept new forwarded connections only from the configured worker CIDRs, to the default interface or the tunnel, and MUST accept their replies. It MUST drop all other forwarded traffic. The tunnel rules MUST NOT depend on whether the tunnel exists when they are added.

#### Scenario: The tunnel starts after the rules
- **WHEN** the tunnel interface is absent while the rules are added
- **THEN** the rules for the tunnel exist and apply when it starts

#### Scenario: New connection from the tunnel
- **WHEN** a host behind the tunnel opens a connection to a worker
- **THEN** the router drops it

### Requirement: The router does not forward before its rules exist
At each boot, the router MUST turn IPv4 forwarding on only after all accept rules and the drop policy are in place.

#### Scenario: A rule fails at boot
- **WHEN** a rule or the policy cannot be set
- **THEN** the forwarding unit fails and the router forwards nothing
