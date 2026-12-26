## Context

The CLI supplies all three destinations, including defaults, before it
constructs the exporter. Atomic replacement protects each write separately.

## Goals / Non-Goals

Protect each output from the other two. Leave the writer and recovery of
previously lost counters outside this change.

## Decisions

After checking directories and protected inputs, compare each unordered
pair with `_same_file`. String equality misses aliases. Resolved paths work
even for new files and file identity covers existing hard links. Refuse
with `OUTPUT_REFUSED` (exit 2) and both option names before any export
work. The operator can change one path and retry.

## Risks / Trade-offs

A concurrent path substitution after validation remains possible. The
single-writer assumption still applies. Temporary files and a fake provider
exercise the CLI without credentials. No live API or provisioning change
is involved.
