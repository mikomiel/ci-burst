# Design

- The bootstrap without its two placeholders leaves 328 bytes. The bound is 256, so the
  script can grow by 72 bytes before a new bound is necessary. A test fills the script
  with values at the bound and compares the result with 16384.
- One bound covers both values, because they share the same room.
- The bootstrap does not change, so no new template version is necessary.
