# Proposal

## Why

A fallback type had to have exactly the memory of the launch template type. So a
memory-optimized type with the same vCPU count was not a valid Spot fallback (#335).

## What Changes

- A configured type needs the vCPU count of the template type and at least its memory.
  The architecture rule stays.
- The prerequisite check names the value that is wrong. The reason codes do not change.

## Impact

- A list that passed the check still passes.
- The price cap applies to every type, so a larger type cannot raise the hourly cap.
- The controller does not change: it reads no instance-type metadata.
