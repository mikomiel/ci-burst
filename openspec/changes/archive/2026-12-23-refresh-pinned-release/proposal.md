# Proposal

## Why

Each release publishes a controller image, but a host with the refresh timer can only
build `main`. An operator who wants a released version has no supported way to run it:
the next refresh replaces an image that was tagged by hand (#293).

## What Changes

- A file on the host, `release` in the image state directory, selects one published
  image as `X.Y.Z@sha256:<digest>`. The refresh then fetches the tag instead of `main`
  and pulls that digest instead of building.
- The refresh refuses an unreadable file, and an image of another commit than the tag.
- Every step after the build stays the same for both sources.
- Retention also prunes the image of a replaced release.
- The state document reports `mode: pinned` and `channel: release` for such a host.

## Impact

- Without the file, a host builds `main` as before. No unit changes.
- The file is the only control. There is no option for another registry or a version range.
- A consumer that expects `mode: refresh` in the state document must change its
  expectation together with the file.
- The digest and the revision label tie the image to the tag. The refresh does not verify
  the build attestation; do that before you pin a digest.
