# Design

The order in the forwarding script is: accept rules, `DROP` policy, `ip_forward=1`. The kernel
starts with forwarding off. A failure at any earlier step thus leaves a booting router that
forwards nothing, and the unit shows as failed.

A second run on a working router changes nothing: existing rules are found with `-C`, and the
policy and the sysctl are set to the value that they have.

The `ESTABLISHED,RELATED` rule comes first and has no interface, so it covers replies from the
internet and from the tunnel.
