# Design

## Evidence

The bootstrap output reaches the serial console on two paths: `tee` writes it directly, and
cloud-init writes a copy with a prefix. In a sample of 20 workers, all 124 marker lines had one of
two shapes: 100 had the prefix `[   10.7] cloud-init[400]: ` and 24 had no prefix. None started in
the middle of a line. The sample had no `bootstrap spot-interruption` and no `bootstrap one-job
failed` line. Their shape comes from the bootstrap.

## Decisions

- Text of another writer may stand before the timestamp of the cloud-init prefix, for example the
  login prompt. The image build command accepts the same shape.
- A `|` before the timestamp is refused, because it is the frame of consumer output.
- The end of a marker is not anchored. A `STEP` line without `up=` stays valid for older images.

## Risk

These real shapes are lost. The sample had none of them, but it is small and does not prove that
they cannot occur:

- A direct copy after unfinished text or the login prompt. The cloud-init copy can still count.
- Any marker after runner output that has no newline at its end. Both copies are then lost.
- The first line of a console whose start was cut inside the prefix.

A lost marker makes the evidence incomplete. A lost registration marker can count a worker as
unregistered, and that can hold launches back.
