# Proposal

## Why

Two `refresh` runs at the same time destroyed each other. Each run terminated every
builder of its deployment, before its launch and in its clean-up. The runs can come from
different hosts or checkouts, so the lock on the configuration file does not stop them.

## What Changes

- A build refuses before its launch while another builder of the deployment is at work.
  A refresh that has to build refuses before it deletes an image.
- At work means pending or running and younger than 14400 seconds, the longest lifetime
  that the warm recipe accepts.
- A stopping, stopped or older builder is a leftover, and a build still terminates it.
- The clean-up terminates only the builders that the run launched.
- When two runs launch at the same time, the one that launched later yields.

## Impact

- After a killed run, the next run refuses until the lifetime timer of the builder has
  ended it. Before, the next run terminated it at once.
- A launch whose answer is lost is not found by the clean-up. Its lifetime timer ends it.
- No new option, tag or permission.
