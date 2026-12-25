#!/usr/bin/python3
"""Refresh the warm worker image when the inputs file changes, within limits.

ci-burst-image-refresh.service runs it on the host of the controller. It runs
worker_image.py in the controller image on a copy of the deployment TOML, and
moves the live pin itself, only after that moved the pin of the copy.
docs/warm-image.md, "Scheduled refresh", owns the steps.
"""

import argparse
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
import tomllib
from pathlib import Path

CONTAINER = "ci-burst-image-refresh"
#: The user of the controller image.
CONTAINER_UID = 10001
IMAGE = "localhost/ci-burst:latest"
SCRIPT = "/srv/ci-burst/deploy/runner/image/worker_image.py"
MAX_BUILDS = 2
MAX_COPY_BYTES = 1024 * 1024
#: The same pattern as in worker_image.py: the pin, and the record of the last promotion above it.
PIN_LINE = re.compile(rb"^(?:# worker_image\.py promoted [0-9]+ to [0-9]+\n)?([ \t]*launch_template_version[ \t]*=[ \t]*)[0-9]+(?=[ \t\r]*(?:#.*)?$)", re.MULTILINE)
#: Time for worker_image.py to terminate its builder. TimeoutStopSec of the unit is longer.
STOP_SECONDS = 180
EMPTY = {"digest": None, "builds": 0, "last_build": None, "promoted_digest": None,
         "last_check": None, "mismatch_since": None, "result": None}


class RefreshError(Exception):
    """Why a run failed, for the journal."""


def stage(path, data, mode, owner=None):
    """Write ``data`` to a file beside ``path`` and to the disk; the caller renames it into place."""
    staged = path.with_name(f".{path.name}.new")
    staged.unlink(missing_ok=True)
    with open(staged, "xb") as output:
        if owner:
            os.fchown(output.fileno(), *owner)
        os.fchmod(output.fileno(), mode)
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
    return staged


def write(path, data, mode):
    os.replace(stage(path, data, mode), path)


def load_state(path):
    """Without a file, the empty state. Anything unreadable refuses: a guess would reset the limits."""
    try:
        state = json.loads(path.read_bytes())
    except FileNotFoundError:
        return dict(EMPTY)
    if not isinstance(state, dict) or set(state) != set(EMPTY):
        raise ValueError(f"{path}: not a state file")
    return state


def render(deployment, state):
    """The textfile. A series without a value yet is left out, so it raises no alert."""
    checked = state["last_check"] is not None
    series = (
        ("last_result", "Result of the last run; the value is always 1.", 1, f',result="{state["result"]}"'),
        ("builds", "Builds started for the current inputs digest.", state["builds"], ""),
        ("last_check_timestamp_seconds", "Unix time of the last completed check.", state["last_check"], ""),
        ("matches", "1 when the pinned image has the inputs of the last check.",
         int(state["mismatch_since"] is None) if checked else None, ""),
        ("mismatch_since_timestamp_seconds", "Unix time since which the pinned image does not match.",
         state["mismatch_since"], ""),
    )
    text = ""
    for short, help_text, value, labels in series:
        if value is not None:
            name = f"ci_burst_image_refresh_{short}"
            text += f"# HELP {name} {help_text}\n# TYPE {name} gauge\n"
            text += f'{name}{{deployment="{deployment}"{labels}}} {value}\n'
    return text


def save(args, deployment, state):
    write(args.state_dir / "state.json", json.dumps(state).encode(), 0o600)
    write(args.metrics, render(deployment, state).encode(), 0o644)


def pin_of(data):
    return tomllib.loads(data.decode())["aws"]["launch_template_version"]


def built_version(path):
    """The version in the copy. The container wrote that file, so nothing else of it is used."""
    def opener(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", opener=opener) as copy:
        if not stat.S_ISREG(os.fstat(copy.fileno()).st_mode):
            raise RefreshError("the copy is not a regular file")
        data = copy.read(MAX_COPY_BYTES + 1)
    if len(data) > MAX_COPY_BYTES:
        raise RefreshError("the copy is too large")
    version = pin_of(data)
    if type(version) is not int or version < 1:
        raise RefreshError("the pin of the copy is not a version number")
    return version


def with_pin(data, version, record):
    """``data`` with the pin moved as worker_image.py does it: ``record`` replaces the last one."""
    text, count = PIN_LINE.subn(rb"%s\g<1>%d" % (record, version), data)
    wanted = tomllib.loads(data.decode())
    wanted["aws"]["launch_template_version"] = version
    if count != 1 or tomllib.loads(text.decode()) != wanted:
        raise RefreshError("the live pin is not one plain line: edit by hand")
    return text


def fresh_work(args, name, files):
    """A new work directory with these files, owned by the container user."""
    work = args.state_dir / name
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(mode=0o700)
    for name, data in files.items():
        (work / name).write_bytes(data)
        os.chown(work / name, CONTAINER_UID, CONTAINER_UID)
    os.chown(work, CONTAINER_UID, CONTAINER_UID)
    return work


def worker_image(args, run, work, command, **options):
    container = CONTAINER if work.name == "work" else f"{CONTAINER}-{work.name}"
    return run(
        ["podman", "run", "--rm", "--replace", "--init", "--network", "ci-burst", "--name", container,
         "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=64m",
         "--volume", f"{work}:/work:rw",
         "--volume", f"{args.credentials}:/etc/ci-burst/aws:ro",
         "--entrypoint", "python", IMAGE, SCRIPT, "--config", "/work/deployment.toml", *command],
        **options,
    )


def lock_live(path, wait):
    """The lock of worker_image.py and ci-burst-settings, on the file that holds the name."""
    deadline = time.monotonic() + wait
    while True:
        handle = open(path, "rb")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Every writer replaces the file, so a lock on a file that lost its name protects nothing.
            if os.path.samestat(os.fstat(handle.fileno()), path.stat()):
                return handle
        except BlockingIOError:
            pass
        handle.close()
        if time.monotonic() >= deadline:
            raise RefreshError(f"the lock on {path} stays busy")
        time.sleep(1)


def replace_live(args, run, name, version, before_rename=lambda: None, start_pin=None):
    """Move the live pin after ``promote`` accepted it on a copy. Without ``start_pin`` it is a rollback."""
    with lock_live(args.config, args.lock_wait):
        before = args.config.read_bytes()
        if start_pin is not None and pin_of(before) != start_pin:
            raise RefreshError(f"the live pin is no longer {start_pin}")
        work = fresh_work(args, name, {"deployment.toml": before})
        # Its output names a rollback command with the paths of the container.
        command = ["promote", str(version), *(["--rollback"] if start_pin is None else [])]
        done = worker_image(args, run, work, command, stdout=subprocess.PIPE, text=True)
        if done.returncode:
            raise RefreshError(f"promote failed: {done.stdout}")
        record = b"" if start_pin is None else b"# worker_image.py promoted %d to %d\n" % (start_pin, version)
        like = args.config.stat()
        staged = stage(args.config, with_pin(before, version, record), stat.S_IMODE(like.st_mode),
                       (like.st_uid, like.st_gid))
        # For a writer that takes no lock, such as an editor.
        if args.config.read_bytes() != before:
            raise RefreshError(f"{args.config} changed during the publish")
        before_rename()
        os.replace(staged, args.config)


def publish(args, run, deployment, state, start_pin, version):
    previous = state["promoted_digest"]

    def record():
        state["promoted_digest"] = state["digest"]
        save(args, deployment, state)

    try:
        replace_live(args, run, "work", version, record, start_pin)
    except OSError:
        state["promoted_digest"] = previous
        raise


def rollback(args, run):
    """Pin an older version. It has its own work directory and container, so it can run beside a build."""
    try:
        replace_live(args, run, "rollback", args.rollback)
    except (OSError, ValueError, KeyError, RefreshError) as error:
        print(f"failed: {error}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(args.state_dir / "rollback", ignore_errors=True)
    print(f"{args.config} pins version {args.rollback}")
    return 0


def refresh(args, run, now, deployment, state):
    """One run under the schedule lock. Return its result, or raise when it failed."""
    if not args.inputs.exists():
        if state["last_check"] is not None:
            raise RefreshError(f"{args.inputs} is gone")
        return "no_inputs"
    # Held from the copy to the end of the prune, so the prune reads the live pins.
    with lock_live(args.config, args.lock_wait):
        live = args.config.read_bytes()
        pin = pin_of(live)
        work = fresh_work(args, "work", {"deployment.toml": live, "inputs.json": args.inputs.read_bytes()})
        inputs = ["--inputs", "/work/inputs.json"]
        done = worker_image(args, run, work, ["refresh", *inputs, "--check"], stdout=subprocess.PIPE, text=True)
        print(done.stdout, end="", flush=True)
        if done.returncode:
            raise RefreshError("the check failed")
        report = json.loads(done.stdout.splitlines()[-1])
        checked = int(now())
        if report["inputs_sha256"] != state["digest"]:
            state.update(digest=report["inputs_sha256"], builds=0)
        state.update(last_check=checked, mismatch_since=None if report["matches"] else state["mismatch_since"] or checked)
        save(args, deployment, state)
        if report["matches"]:
            return "current"
        if state["digest"] == state["promoted_digest"]:
            return "held"
        recent = state["last_build"] is not None and checked - state["last_build"] < args.min_hours * 3600
        if recent or state["builds"] >= MAX_BUILDS:
            return "waiting"
        # On disk before the first change, so a killed run counts.
        state.update(builds=state["builds"] + 1, last_build=checked, result="unfinished")
        save(args, deployment, state)
        code = worker_image(args, run, work, ["prune", "--keep", "1", "--apply"]).returncode
        if code == 1:
            print("prune ended with 1, see above; the run goes on", file=sys.stderr)
        elif code:
            raise RefreshError(f"prune ended with {code}")
    code = worker_image(args, run, work, ["refresh", "--no-prune", *inputs]).returncode
    version = built_version(work / "deployment.toml")
    # A moved pin means a tested image, also after exit 1 for a snapshot that stayed.
    if version == pin:
        raise RefreshError(f"refresh ended with {code} and did not move the pin")
    publish(args, run, deployment, state, pin, version)
    state["mismatch_since"] = None
    print(f"promoted version {version}. To go back, on this host:\n{args.command} --rollback {pin}")
    return "promoted"


def mark_failed(metrics):
    """Keep the series of the last run, its check time included, and change only the result."""
    if metrics.exists():
        write(metrics, re.sub(rb'result="[a-z_]+"', b'result="failed"', metrics.read_bytes()), 0o644)


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default="/etc/ci-burst/deployment.toml")
    parser.add_argument("--inputs", type=Path, default="/etc/ci-burst/image-inputs.json")
    parser.add_argument("--credentials", type=Path, default="/etc/ci-burst/aws-image")
    parser.add_argument("--state-dir", type=Path, default="/var/lib/ci-burst-image-refresh")
    parser.add_argument("--metrics", type=Path, default="/var/lib/prometheus/node-exporter/ci-burst-image-refresh.prom")
    parser.add_argument("--min-hours", type=float, default=6, help="least time between two builds")
    parser.add_argument("--lock-wait", type=float, default=300, help="seconds to wait for the lock on the TOML")
    parser.add_argument("--rollback", type=int, metavar="VERSION", help="pin this older version and end")
    argv = sys.argv[1:] if argv is None else argv
    args = parser.parse_args(argv)
    args.command = shlex.join([sys.argv[0], *argv])
    args.config = args.config.resolve()
    return args


def main(argv=None, run=subprocess.run, now=time.time):
    args = parse(argv)
    args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.rollback is not None:
        return rollback(args, run)
    with open(args.state_dir / "lock", "ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another run is at work; nothing was changed")
            return 0
        state = None
        try:
            state = load_state(args.state_dir / "state.json")
            deployment = tomllib.loads(args.config.read_bytes().decode())["deployment"]
        except (OSError, ValueError, KeyError) as error:
            print(f"failed before any build: {error}", file=sys.stderr)
            if state:
                write(args.state_dir / "state.json", json.dumps({**state, "result": "failed"}).encode(), 0o600)
            mark_failed(args.metrics)
            return 1

        def stop(*_):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            run(["podman", "stop", "--ignore", "--time", str(STOP_SECONDS), CONTAINER], check=False)
            raise RefreshError("stopped by SIGTERM")

        signal.signal(signal.SIGTERM, stop)
        try:
            state["result"] = refresh(args, run, now, deployment, state)
        except Exception as error:  # every failure must reach the state and the textfile
            state["result"] = "failed"
            print(f"failed: {error}", file=sys.stderr)
        shutil.rmtree(args.state_dir / "work", ignore_errors=True)
        save(args, deployment, state)
        return 1 if state["result"] == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
