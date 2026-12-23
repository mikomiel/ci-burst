#!/usr/bin/env python3
"""Build, promote and prune worker images. Run it from a checkout, never from a timer.

    uv run python deploy/runner/image/worker_image.py --config deployment.toml build warm ...
    uv run python deploy/runner/image/worker_image.py --config deployment.toml promote 7
    uv run python deploy/runner/image/worker_image.py --config deployment.toml prune

``build`` launches one builder, runs ``provision.sh`` (``base``) or
``warm-cache.sh`` (``warm``) on it, and turns a builder that passed its gate into
an image and a launch-template version that no deployment uses yet. The numeric
pin in the deployment TOML decides what workers launch. ``promote`` moves it to a
version that differs only in the image, and ``promote N --rollback`` moves it back.
``prune`` deletes images that this script built and that no pin needs.

docs/warm-image.md is the runbook and deploy/iam/image-build-policy.json the
example policy. The controller and the worker never run this script.
"""

import argparse
import dataclasses
import fcntl
import gzip
import os
import re
import shlex
import signal
import stat
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

IMAGE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(IMAGE_DIR.parents[2]))

from ci_burst.config import load  # noqa: E402
from ci_burst.errors import Refusal  # noqa: E402

#: Marks what this script made for one deployment. It must differ from the
#: controller's tags: the controller counts and terminates instances that carry those.
OWNER_TAG = "ci-burst:image-deployment"
SOURCE_TAG = "warm-source-sha256"
USER_DATA_LIMIT = 16384
POLL_SECONDS = 30
#: The line of the deployment TOML that ``promote`` may change.
PIN_LINE = re.compile(rb"^([ \t]*launch_template_version[ \t]*=[ \t]*)[0-9]+(?=[ \t\r]*(?:#.*)?$)", re.MULTILINE)
LIVE_STATES = ["pending", "running", "stopping", "stopped"]

#: What the kernel log and cloud-init may put in front of a line of the recipe.
CONSOLE_PREFIX = re.compile(r"^(?:\[ *[0-9.]+\] )?(?:cloud-init\[[0-9]+\]: )?")
FAILURE = re.compile(r"(?:warm|provision) exiting rc=")

#: Per recipe: the script, the inputs it needs, the inputs it may get, and the
#: console line that proves its gate passed.
RECIPES = {
    "base": ("provision.sh", ("RUFF_VERSION",), (), r"PROBE end have=[1-9][0-9]* miss=0"),
    "warm": (
        "warm-cache.sh",
        ("WARM_SRC_URL", "WARM_SRC_SHA256", "WARM_COMMANDS", "WARM_GATE_COMMAND"),
        ("WARM_LIFETIME_SECONDS", "WARM_SRC_STRIP_COMPONENTS"),
        r"WARM ok gate secs=[0-9]+",
    ),
}


class ImageError(Exception):
    """A refusal or a failed build, in words for the operator."""


def render_user_data(recipe, environ):
    """The recipe with its inputs after line 1, compressed; cloud-init unpacks gzip itself."""
    script, required, optional, _ = RECIPES[recipe]
    missing = [name for name in required if not environ.get(name)]
    if missing:
        raise ImageError(f"set in the environment: {', '.join(missing)}")
    shebang, body = (IMAGE_DIR / script).read_text(encoding="utf-8").split("\n", 1)
    exports = [
        f"export {name}={shlex.quote(environ[name])}" for name in (*required, *optional) if name in environ
    ]
    data = gzip.compress("\n".join([shebang, *exports, body]).encode(), mtime=0)
    if len(data) >= USER_DATA_LIMIT:
        raise ImageError(f"user data has {len(data)} bytes, limit {USER_DATA_LIMIT}: move commands into the archive")
    return data


def template_versions(ec2, config, versions):
    """Map each version number of the worker template to its data, or refuse."""
    response = ec2.describe_launch_template_versions(
        LaunchTemplateName=config.aws.launch_template_name, Versions=[str(version) for version in versions]
    )
    found = {entry["VersionNumber"]: entry["LaunchTemplateData"] for entry in response["LaunchTemplateVersions"]}
    for version in versions:
        if not found.get(version, {}).get("ImageId", "").startswith("ami-"):
            raise ImageError(f"launch-template version {version} is missing or names no literal image")
    return found


def terminate_builders(ec2, config, launched=()):
    """Terminate the given builders and every other live builder of the deployment."""
    response = ec2.describe_instances(
        Filters=[
            {"Name": f"tag:{OWNER_TAG}", "Values": [config.deployment]},
            {"Name": "instance-state-name", "Values": LIVE_STATES},
        ]
    )
    found = {i["InstanceId"] for r in response["Reservations"] for i in r["Instances"]}
    builders = sorted(found.union(launched))
    if builders:
        ec2.terminate_instances(InstanceIds=builders)
        print(f"terminated builder {', '.join(builders)}")


def remove_image(ec2, image_id):
    """Deregister an image and delete its snapshots; return the snapshots that remain."""
    response = ec2.deregister_image(ImageId=image_id, DeleteAssociatedSnapshots=True)
    left = [
        result["SnapshotId"]
        for result in response.get("DeleteSnapshotResults", [])
        if result["ReturnCode"] != "success"
    ]
    print(f"deleted {image_id}" + (f"; SNAPSHOTS NOT DELETED: {', '.join(left)}" if left else ""))
    return left


def wait_until_ready(ec2, builder, expected, deadline):
    """Return when the console shows every expected line; raise when the build failed."""
    while True:
        reservations = ec2.describe_instances(InstanceIds=[builder])["Reservations"]
        state = reservations[0]["Instances"][0]["State"]["Name"]
        output = ec2.get_console_output(InstanceId=builder, Latest=True).get("Output") or ""
        # Consumer output is framed with "  | ", so it cannot match a whole line here.
        lines = [CONSOLE_PREFIX.sub("", line.rstrip("\r")) for line in output.split("\n")]
        failed = any(FAILURE.match(line) for line in lines)
        if not failed and all(any(re.fullmatch(p, line) for line in lines) for p in expected):
            return
        if failed or state != "running" or time.monotonic() > deadline:
            for line in lines[-80:]:
                print("  " + re.sub(r"[^\t -~]", "?", line), file=sys.stderr)
            reason = "the recipe failed" if failed else f"no complete result, builder is {state}"
            raise ImageError(f"{reason}; the end of the console is above")
        time.sleep(POLL_SECONDS)


def build(ec2, config, args, environ):
    recipe = args.recipe
    user_data = render_user_data(recipe, environ)
    pin = config.aws.launch_template_version
    base_image = args.base_image
    if base_image is None:
        if recipe == "base":
            raise ImageError("build base needs --base-image, a Debian 13 arm64 image")
        base_image = template_versions(ec2, config, [pin])[pin]["ImageId"]
    images = ec2.describe_images(ImageIds=[base_image])["Images"]
    if not images:
        raise ImageError(f"base image {base_image} does not exist")
    volume = {"DeleteOnTermination": True, "VolumeType": "gp3"}
    if args.volume_gib:
        volume["VolumeSize"] = args.volume_gib

    tags = [{"Key": OWNER_TAG, "Value": config.deployment}]
    expected = ["IMAGE_READY", RECIPES[recipe][3]]
    if recipe == "warm":
        digest = environ["WARM_SRC_SHA256"].lower()
        tags.append({"Key": SOURCE_TAG, "Value": digest})
        expected.append(f"WARM_SOURCE_SHA256 {re.escape(digest)}")
    # The recipe's own timer ends the builder earlier; this bounds one that never armed it.
    lifetime = environ.get("WARM_LIFETIME_SECONDS") or "5400"
    if not re.fullmatch(r"[0-9]{3,5}", lifetime):
        raise ImageError("WARM_LIFETIME_SECONDS must be a whole number of seconds")
    deadline = time.monotonic() + int(lifetime) + 600

    # A killed run cannot clean up after itself, so the next one does.
    terminate_builders(ec2, config)
    launched, image_id = [], None
    try:
        response = ec2.run_instances(
            ImageId=base_image,
            InstanceType=args.instance_type,
            SubnetId=args.subnet_id,
            SecurityGroupIds=args.security_group_id,
            MinCount=1,
            MaxCount=1,
            UserData=user_data,
            InstanceInitiatedShutdownBehavior="terminate",
            BlockDeviceMappings=[{"DeviceName": images[0]["RootDeviceName"], "Ebs": volume}],
            MetadataOptions={"HttpTokens": "required", "HttpPutResponseHopLimit": 1},
            TagSpecifications=[{"ResourceType": kind, "Tags": tags} for kind in ("instance", "volume")],
        )
        launched.append(response["Instances"][0]["InstanceId"])
        print(f"builder {launched[0]} started from {base_image}")
        ec2.get_waiter("instance_running").wait(InstanceIds=launched)
        wait_until_ready(ec2, launched[0], expected, deadline)
        image_id = ec2.create_image(
            InstanceId=launched[0],
            Name=f"ci-burst-worker-{config.deployment}-{recipe}-{datetime.now(UTC):%Y%m%d-%H%M%S}",
            Description=f"ci-burst worker: {recipe} recipe on {base_image}",
            NoReboot=True,
            TagSpecifications=[{"ResourceType": kind, "Tags": tags} for kind in ("image", "snapshot")],
        )["ImageId"]
        print(f"image {image_id} is being created")
        ec2.get_waiter("image_available").wait(ImageIds=[image_id], WaiterConfig={"Delay": 15, "MaxAttempts": 240})
        version = ec2.create_launch_template_version(
            LaunchTemplateName=config.aws.launch_template_name,
            SourceVersion=str(pin),
            VersionDescription=f"{recipe} image {image_id}",
            LaunchTemplateData={"ImageId": image_id},
        )["LaunchTemplateVersion"]["VersionNumber"]
    except BaseException:
        if image_id:
            remove_image(ec2, image_id)
        raise
    finally:
        terminate_builders(ec2, config, launched)
    print(f"launch-template version {version} has image {image_id}; workers still use version {pin}")
    return 0


def promotion_record(path):
    """The file beside the TOML with one line "<previous> <promoted>" for each promotion that it keeps."""
    return path.with_name(path.name + ".promoted")


def version_before(path, pin):
    """The version that the promotion to ``pin`` replaced, or None without a record of it."""
    try:
        text = promotion_record(path).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    line = re.search(rf"^([0-9]+) {pin}$", text, re.MULTILINE)
    return int(line[1]) if line else None


def write_pin(path, config, version, record):
    """Move the pin of the TOML and replace the record, in the order that never loses the way back."""
    text, count = PIN_LINE.subn(rb"\g<1>%d" % version, path.read_bytes())
    zones = tuple(dataclasses.replace(zone, launch_template_version=version) for zone in config.aws.zones)
    expected = dataclasses.replace(config.aws, launch_template_version=version, zones=zones)
    files = [(promotion_record(path), record), (path, text)]
    if not record:
        files.reverse()
    like = path.stat()
    # A rename inside one file system is atomic, so the controller never reads half a file.
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".worker-image-") as directory:
        for target, data in files:
            with open(Path(directory, target.name), "wb") as staged:
                staged.write(data)
                os.fchown(staged.fileno(), like.st_uid, like.st_gid)
                os.fchmod(staged.fileno(), stat.S_IMODE(like.st_mode))
                staged.flush()
                os.fsync(staged.fileno())
        own = any(zone.launch_template_version != config.aws.launch_template_version for zone in config.aws.zones)
        if own or count != 1 or load(Path(directory, path.name)).aws != expected:
            raise ImageError("the pin is not one plain line, or a zone has its own launch_template_version: edit by hand")
        for target, _ in files:
            os.replace(Path(directory, target.name), target)
            # Without this, a power loss could keep the second rename and lose the first.
            parent = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
    print(f"{path}: launch_template_version moved from {config.aws.launch_template_version} to {version}")


def rollback(path, config, version):
    """Undo the last promotion. It makes no cloud request, so it works when AWS does not."""
    pin = config.aws.launch_template_version
    if version_before(path, pin) != version:
        raise ImageError(f"no promotion from version {version} to the current version {pin} is recorded")
    write_pin(path, config, version, record=b"")
    return 0


def promote(ec2, path, config, version):
    pin = config.aws.launch_template_version
    found = template_versions(ec2, config, sorted({pin, version}))
    old, new = found[pin], found[version]
    fields = sorted(name for name in {*old, *new} if name != "ImageId" and old.get(name) != new.get(name))
    if fields:
        # Names only: a value can be user data.
        raise ImageError(f"version {version} differs from version {pin} in more than the image: {', '.join(fields)}")
    image_id = new["ImageId"]
    if image_id == old["ImageId"]:
        raise ImageError(f"version {version} has the same image as the pinned version {pin}")
    images = ec2.describe_images(ImageIds=[image_id], Owners=["self"])["Images"]
    owner = {"Key": OWNER_TAG, "Value": config.deployment}
    if not any(image["State"] == "available" and owner in image.get("Tags", []) for image in images):
        raise ImageError(f"{image_id} is not an available image of {config.deployment}")
    # Keep the record of the current pin: it stays valid when this run ends before the pin moves.
    before = version_before(path, pin)
    kept = f"{before} {pin}\n" if before else ""
    write_pin(path, config, version, record=f"{kept}{pin} {version}\n".encode())
    command = [sys.executable, str(Path(__file__).resolve()), "--config", str(path), "promote", str(pin), "--rollback"]
    print(f"new workers use {image_id}. To go back:\n{shlex.join(command)}")
    return 0


def prune(ec2, path, config, args):
    pins = {config.aws.launch_template_version, *args.pin}
    pins.update(zone.launch_template_version for zone in config.aws.zones)
    before = version_before(path, config.aws.launch_template_version)
    if before:
        pins.add(before)
    pinned = {data["ImageId"] for data in template_versions(ec2, config, sorted(pins)).values()}
    owned = ec2.describe_images(
        Owners=["self"], Filters=[{"Name": f"tag:{OWNER_TAG}", "Values": [config.deployment]}]
    )["Images"]
    owned.sort(key=lambda image: image["CreationDate"], reverse=True)
    newest = [image["ImageId"] for image in owned if image["State"] == "available"][: args.keep]
    left = []
    for image in owned:
        image_id = image["ImageId"]
        if image_id in pinned or image_id in newest:
            print(f"keep {image_id} {image['Name']} ({'pinned' if image_id in pinned else 'newest'})")
        elif args.apply:
            left += remove_image(ec2, image_id)
        else:
            print(f"would delete {image_id} {image['Name']}")
    return 1 if left else 0


def positive(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", required=True, help="the deployment TOML that the controller uses")
    parser.add_argument("--profile", help="your AWS profile; the controller's profile in the TOML is not used")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("build", help="build an image and a launch-template version")
    command.add_argument("recipe", choices=sorted(RECIPES))
    command.add_argument("--base-image", help="default for warm: the image of the pinned version")
    command.add_argument("--instance-type", required=True)
    command.add_argument("--subnet-id", required=True)
    command.add_argument("--security-group-id", required=True, action="append")
    command.add_argument("--volume-gib", type=positive, help="root volume size; default: the base image's")
    command = commands.add_parser("promote", help="pin a version that differs only in the image")
    command.add_argument("version", type=positive)
    command.add_argument("--rollback", action="store_true", help="go back to the version before the last promotion")
    command = commands.add_parser("prune", help="delete old images and their snapshots")
    command.add_argument("--keep", type=positive, default=3, help="newest images to keep beside the pins")
    command.add_argument("--pin", type=positive, action="append", default=[], help="one more version to keep")
    command.add_argument("--apply", action="store_true", help="delete; without it the command only lists")
    return parser.parse_args(argv)


def main(argv=None, ec2=None, environ=os.environ):
    args = parse(argv)
    # Without this, SIGTERM and SIGHUP would skip the clean-up of the builder.
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda *_: sys.exit(1))
    try:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        sys.exit("boto3 is missing: run this script with `uv run python`")
    try:
        path = Path(args.config).resolve()
        with open(path, "rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ImageError("another run holds the lock on this configuration") from None
            # A promotion replaces the file, so read the pin only under the lock.
            config = load(path)
            if args.command == "promote" and args.rollback:
                return rollback(path, config, args.version)
            ec2 = ec2 or boto3.Session(profile_name=args.profile, region_name=config.aws.region).client("ec2")
            if args.command == "build":
                return build(ec2, config, args, environ)
            if args.command == "promote":
                return promote(ec2, path, config, args.version)
            return prune(ec2, path, config, args)
    except (ImageError, Refusal, OSError, BotoCoreError, ClientError) as error:
        print(f"error: {error} {getattr(error, 'detail', '')}".rstrip(), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
