#!/usr/bin/python3
"""Pause or resume the launches of ci-burst from the host of the controller.

The controller sends no launch request while the state file says so;
ci_burst/pause.py reads it and owns its rules. The host has no ci_burst
package, so this program repeats the limits, and a test compares them.
docs/container.md, "Pause and resume", owns the steps.

Installed from the checkout:
  install -m 0755 deploy/ci-burst-pause.py /usr/local/sbin/ci-burst-pause
"""

import argparse
import contextlib
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

STATE_DIR = Path("/var/lib/ci-burst-pause")
STATE_NAME = "pause.json"
STATE_VERSION = 1
MAX_STATE_BYTES = 4096
MAX_PAUSE_SECONDS = 7 * 24 * 60 * 60
MAX_REASON_LENGTH = 200

IMAGE = "localhost/ci-burst:latest"
LABEL = "ci-burst.pause-file"
APPLY_UNIT = "ci-burst-apply.service"
OTHER_UNITS = ("ci-burst-export.service", "ci-burst-page.service")
#: The apply container of the unit and of a manual run (docs/container.md).
APPLY_CONTAINERS = {"ci-burst-apply", "ci-burst-manual"}
#: The read-only mount of the directory, also with an SELinux relabel option.
MOUNT = re.compile(r"(?<![^\s=])/var/lib/ci-burst-pause:/var/lib/ci-burst-pause:ro(,[zZ])?(?!\S)")


class Refusal(Exception):
    """Why nothing was changed."""


def utc(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def valid_reason(text):
    return 1 <= len(text) <= MAX_REASON_LENGTH and text.isprintable() and bool(text.strip())


def end_time(text, now):
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise Refusal("--until is not an ISO 8601 time") from None
    if parsed.tzinfo is None:
        raise Refusal("--until needs Z or a numeric offset, for example 2027-01-05T18:00:00+01:00")
    until = int(parsed.timestamp() // 1)
    if not now < until <= now + MAX_PAUSE_SECONDS:
        raise Refusal("--until must be in the future and at most 7 days ahead")
    return until


def output_of(run, argv):
    """The standard output of a command, or ``None`` when it failed."""
    try:
        done = run(argv, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def exec_start(run, unit):
    """The effective ``ExecStart``: empty without the unit, ``None`` when systemd did not answer."""
    return output_of(run, ["systemctl", "show", "-p", "ExecStart", unit])


def check_host(run):
    """Refuse a pause that the installed unit or the image would not see."""
    if not MOUNT.search(exec_start(run, APPLY_UNIT) or ""):
        raise Refusal(f"{APPLY_UNIT} is not installed or does not mount {STATE_DIR} read-only: "
                      "install the current unit and run systemctl daemon-reload")
    label = output_of(run, ["podman", "image", "inspect", "--format",
                            f'{{{{index .Config.Labels "{LABEL}"}}}}', IMAGE])
    if label is None or label.strip() != "1":
        raise Refusal(f"the image {IMAGE} is missing or does not declare {LABEL}=1: update the image, "
                      "and run ci-burst-pause as root: another user's podman does not see the images of root")


def read_old(path):
    """Return ``(until, reason)`` of the state file, ``None`` without one; raise ``ValueError`` when unreadable."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("not a regular file")
            raw = os.read(descriptor, MAX_STATE_BYTES + 1)
        finally:
            os.close(descriptor)
        if len(raw) > MAX_STATE_BYTES:
            raise ValueError("too large")
        state = json.loads(raw.decode("utf-8"))
        since, until, reason = state["since"], state["until"], state["reason"]
        if state["version"] != STATE_VERSION or not 0 < until - since <= MAX_PAUSE_SECONDS or not valid_reason(reason):
            raise ValueError("not valid")
        utc(until)
    except FileNotFoundError:
        return None
    except Exception as error:  # noqa: BLE001 - whatever the fault is, the file gets replaced
        raise ValueError("unreadable") from error
    return until, reason


def sync(directory):
    """Make the committed change durable. Its failure is a warning, because the change is already in force."""
    try:
        os.fsync(directory)
    except OSError as error:
        print(f"ci-burst-pause: warning: the change is made but may not survive a power loss: {error}",
              file=sys.stderr)


@contextlib.contextmanager
def locked_directory():
    """Open the state directory and hold the lock of ``pause`` and ``resume`` on it."""
    directory = os.open(STATE_DIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        yield directory
    finally:
        os.close(directory)


def write_state(reason, end):
    """Replace the state file whole. Return its end and the line about the pause that it replaced, or ``None``."""
    path = STATE_DIR / STATE_NAME
    staged = STATE_DIR / f".{STATE_NAME}.new"
    try:
        STATE_DIR.mkdir(exist_ok=True)
        with locked_directory() as directory:
            # The controller runs as another user and must reach the file, whatever the umask is.
            os.fchmod(directory, 0o755)
            # The checks of the host and the lock take time, and an end in the past would be no pause. One reading
            # checks the end and becomes ``since``.
            now = int(time.time())
            until = end_time(end, now)
            state = {"version": STATE_VERSION, "since": now, "until": until, "reason": reason}
            try:
                old = read_old(path)
                replaced = f"Replaced the pause until {utc(old[0])}: {old[1]}" if old and now < old[0] else None
            except ValueError:
                replaced = "Replaced an unreadable pause state."
            try:
                staged.unlink(missing_ok=True)
                with open(staged, "xb") as output:
                    os.fchmod(output.fileno(), 0o644)
                    output.write(json.dumps(state).encode())
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(staged, path)
            except OSError:
                with contextlib.suppress(OSError):
                    staged.unlink()
                raise
            sync(directory)
    except OSError as error:
        raise Refusal(f"cannot write {path}: {error}") from error
    return until, replaced


def pass_report(run):
    names = output_of(run, ["podman", "ps", "--format", "{{.Names}}"])
    warning = "A request that it already sent can still start a worker. Each later request sees the pause."
    if names is None:
        return f"Cannot tell whether a pass is in progress. {warning}"
    if APPLY_CONTAINERS & set(names.split()):
        return f"A pass is in progress. {warning}"
    return "No pass is in progress."


def pause(args, run):
    if not valid_reason(args.reason):
        raise Refusal(f"--reason must be 1 to {MAX_REASON_LENGTH} printable characters on one line, not only spaces")
    end_time(args.until, int(time.time()))
    check_host(run)
    until, replaced = write_state(args.reason, args.until)
    if replaced:
        print(replaced)
    print(f"Paused until {utc(until)}: {args.reason}")
    print(pass_report(run))
    print("Workers that run keep running.")
    for unit in OTHER_UNITS:
        text = exec_start(run, unit)
        if text and text.strip() not in ("", "ExecStart=") and not MOUNT.search(text):
            print(f"ci-burst-pause: warning: {unit} does not mount {STATE_DIR} read-only, so it does not show "
                  "the pause", file=sys.stderr)


def resume(_args, _run):
    path = STATE_DIR / STATE_NAME
    try:
        with locked_directory() as directory:
            path.unlink()
            sync(directory)
    except FileNotFoundError:
        print("not paused")
        return
    except OSError as error:
        raise Refusal(f"cannot remove {path}: {error}") from error
    print("The pause was removed.")


def main(argv=None, run=subprocess.run):
    parser = argparse.ArgumentParser(prog="ci-burst-pause", description="Pause or resume the launches of ci-burst.")
    commands = parser.add_subparsers(required=True)
    command = commands.add_parser("pause", help="send no launch request until a time")
    command.add_argument("--reason", required=True,
                         help="1 to 200 characters; it is published on the page and in the metrics, so no secret")
    command.add_argument("--until", required=True,
                         help="end, ISO 8601 with Z or an offset, at most 7 days ahead")
    command.set_defaults(handler=pause)
    commands.add_parser("resume", help="remove the pause").set_defaults(handler=resume)
    args = parser.parse_args(argv)
    try:
        args.handler(args, run)
    except Refusal as refusal:
        print(f"ci-burst-pause: {refusal}; nothing was changed", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"ci-burst-pause: {error}; check {STATE_DIR / STATE_NAME}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
