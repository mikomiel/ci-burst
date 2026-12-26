# Proposal

## Why

`[forgejo].base_url` and `[worker].labels` are filled into the worker bootstrap. The
loader did not limit the characters of the URL, and it did not limit the total size. EC2
takes 16384 bytes of user data, so a long label list failed only at AWS.

## What Changes

- `forgejo.base_url` is `https`, a host, an optional port and an optional path from a
  fixed character set.
- The URL and the comma-joined labels have at most 256 bytes together.

## Impact

- A configuration outside these limits is refused at load.
- A URL with user info, a query, a fragment, a percent escape or a non-ASCII host name
  is refused. Write a non-ASCII host name in its `xn--` form.
- The published user data of an accepted configuration does not change.
