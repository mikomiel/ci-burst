# Proposal

## Why

The optional router accepts forwarded traffic that no rule names, because the `FORWARD`
policy stays `ACCEPT`. It also skips the tunnel rules when `wg0` does not exist at that
moment. This change answers issue #394.

## What Changes

- The router always adds the `wg0` rules.
- The router sets the `FORWARD` policy to `DROP` after the accept rules.
- Only the forwarding script turns IPv4 forwarding on, as its last step. The file in
  `/etc/sysctl.d` goes away, because it turned forwarding on at boot before the rules.
- The documentation says that destinations behind the tunnel are limited at the WireGuard peer.

## Impact

- A new connection from the tunnel to a worker is dropped. Replies still pass.
- Traffic from a subnet that is not in `worker_cidrs` is dropped.
- An existing router gets this change only when it is replaced.

## Non-goals

- A destination list in the router.
- `Requires=` on the tunnel unit. A tunnel failure would then also stop the internet
  traffic of the workers.
