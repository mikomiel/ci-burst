#!/usr/bin/env python3
"""Build, promote, prune and refresh worker images. Run it from a checkout or the controller image.

    uv run python deploy/runner/image/worker_image.py --config deployment.toml build warm ...
    uv run python deploy/runner/image/worker_image.py --config deployment.toml promote 7
    uv run python deploy/runner/image/worker_image.py --config deployment.toml prune
    uv run python deploy/runner/image/worker_image.py --config deployment.toml refresh

``build`` launches one builder, runs ``provision.sh`` (``base``) or
``warm-cache.sh`` (``warm``) on it, and turns a builder that passed its gate into
an image and a launch-template version that no deployment uses yet. The numeric
pin in the deployment TOML decides what workers launch. ``promote`` moves it to a
version that differs only in the image, and ``promote N --rollback`` moves it back.
``prune`` deletes images that this script built and that no pin needs. ``refresh`` does
all of it for the warm layer, with a test of the new image before the pin moves, and
does nothing when the pinned image has the current inputs. ``refresh --check`` changes
nothing, and ``refresh --inputs`` reads the inputs from a JSON file instead of the environment.

docs/warm-image.md is the runbook and deploy/iam/image-build-policy.json the
example policy. The controller image carries this script and its recipes, so a container of
that image can run it. The controller and the worker themselves never run it.
"""

import argparse
import contextlib
import dataclasses
import fcntl
import gzip
import hashlib
import json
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
INPUTS_TAG = "warm-inputs-sha256"
USER_DATA_LIMIT = 16384
POLL_SECONDS = 30
#: What ``promote`` may change in the deployment TOML: the pin, and its own comment above it.
#: Pin and way back are in one file, so one rename moves both or neither.
PIN_LINE = re.compile(rb"^(?:# worker_image\.py promoted [0-9]+ to [0-9]+\n)?([ \t]*launch_template_version[ \t]*=[ \t]*)[0-9]+(?=[ \t\r]*(?:#.*)?$)", re.MULTILINE)
LIVE_STATES = ["pending", "running", "stopping", "stopped"]
#: The longest lifetime that warm-cache.sh accepts. Until then a builder's own timer can be armed,
#: and another run can have set any lifetime up to this one.
LONGEST_LIFETIME_SECONDS = 14400

#: What can stand in front of a line of the recipe: the kernel log and cloud-init, and before
#: these the login prompt or a terminal query. A "|" there is the frame of consumer output.
CONSOLE_PREFIX = re.compile(r"^(?:[^|]*\[ *[0-9.]+\] )?(?:cloud-init\[[0-9]+\]: )?")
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
#: The closed key set of ``refresh --inputs``.
REFRESH_INPUTS = (*RECIPES["warm"][1], *RECIPES["warm"][2], "WARM_CANARY_COMMAND")


class ImageError(Exception):
    """A refusal or a failed build, in words for the operator."""


def read_inputs(path):
    """The ``--inputs`` file as the environment of ``refresh``. An error never shows a value of it."""
    try:
        # A tuple tells an object from an array, and keeps a repeated key.
        pairs = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=tuple)
    except ValueError:
        pairs = None
    if not isinstance(pairs, tuple):
        raise ImageError(f"{path}: not a JSON object")
    names = [name for name, _ in pairs]
    refused = sorted({name for name in names if name not in REFRESH_INPUTS or names.count(name) > 1})
    if refused:
        raise ImageError(f"{path}: unknown or repeated key: {', '.join(refused)}")
    refused = sorted(name for name, value in pairs if not isinstance(value, str))
    if refused:
        raise ImageError(f"{path}: not a string: {', '.join(refused)}")
    inputs = dict(pairs)
    url = inputs.get("WARM_SRC_URL", "")
    # Either can be a credential. curl also accepts extra slashes before the host.
    if "?" in url or "@" in re.split("[/#]", url.partition(":")[2].lstrip("/"))[0]:
        raise ImageError(f"{path}: WARM_SRC_URL must have no query string and no user information")
    return inputs


def render_user_data(recipe, environ):
    """The recipe with its inputs after line 1, compressed; cloud-init unpacks gzip itself."""
    script, required, optional, _ = RECIPES[recipe]
    missing = [name for name in required if not environ.get(name)]
    if missing:
        raise ImageError(f"set in the environment or the inputs file: {', '.join(missing)}")
    if not re.fullmatch(r"[0-9]{3,5}", environ.get("WARM_LIFETIME_SECONDS") or "5400"):
        raise ImageError("WARM_LIFETIME_SECONDS must be a whole number of seconds")
    shebang, body = (IMAGE_DIR / script).read_text(encoding="utf-8").split("\n", 1)
    exports = [
        f"export {name}={shlex.quote(environ[name])}" for name in (*required, *optional) if name in environ
    ]
    data = gzip.compress("\n".join([shebang, *exports, body]).encode(), mtime=0)
    if len(data) >= USER_DATA_LIMIT:
        raise ImageError(f"user data has {len(data)} bytes, limit {USER_DATA_LIMIT}: move commands into the archive")
    return data


def inputs_digest(environ):
    """Name what decides the warm layer. The URL can be presigned, and a lifetime changes no image."""
    names = ("WARM_SRC_SHA256", "WARM_SRC_STRIP_COMPONENTS", "WARM_COMMANDS", "WARM_GATE_COMMAND")
    recipe = (IMAGE_DIR / RECIPES["warm"][0]).read_text(encoding="utf-8")
    return hashlib.sha256("\0".join([recipe, *(environ.get(name, "") for name in names)]).encode()).hexdigest()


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


def proxy_refusal_as_throttling(response_dict, **_):
    """Let the SDK retry a 429. EC2 sends none, so it comes from a proxy, and its body stops the XML parser."""
    if response_dict["status_code"] == 429:
        response_dict["body"] = b"<Response><Errors><Error><Code>Throttling</Code></Error></Errors></Response>"


def ec2_client(profile, region):
    import boto3
    from botocore.config import Config

    # A run polls for many minutes and must reach its clean-up: 30 attempts bridge about 5 minutes.
    retries = Config(retries={"mode": "standard", "max_attempts": 30})
    ec2 = boto3.Session(profile_name=profile, region_name=region).client("ec2", config=retries)
    ec2.meta.events.register("before-parse.ec2", proxy_refusal_as_throttling)
    return ec2


def leftover_builders(ec2, config, own, mine=None):
    """Refuse while a builder of another run can be at work; return the IDs of those left over.

    With ``mine``, the builder just launched, another one refuses only if it was launched
    before it, or at the same time and has the smaller ID.
    """
    response = ec2.describe_instances(
        Filters=[
            {"Name": f"tag:{OWNER_TAG}", "Values": [config.deployment]},
            {"Name": "instance-state-name", "Values": LIVE_STATES},
        ]
    )
    leftovers = []
    for builder in (i for r in response["Reservations"] for i in r["Instances"]):
        name, state, launched = builder["InstanceId"], builder["State"]["Name"], builder["LaunchTime"]
        if name in own:
            continue
        if state not in ("pending", "running") or (datetime.now(UTC) - launched).total_seconds() >= LONGEST_LIFETIME_SECONDS:
            leftovers.append(name)
        elif mine is None or (launched, name) < (mine["LaunchTime"], mine["InstanceId"]):
            raise ImageError(f"builder {name} of {config.deployment} is {state}: wait for that build to end, then run again")
    return sorted(leftovers)


def terminate_builders(ec2, builders):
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
    """Return when the console shows every expected line; raise when the recipe failed."""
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


@contextlib.contextmanager
def ready_builder(ec2, config, args, recipe, environ, base_image, tags):
    """Yield a builder on which the recipe passed, and terminate it in every case."""
    user_data = render_user_data(recipe, environ)
    images = ec2.describe_images(ImageIds=[base_image])["Images"]
    if not images:
        raise ImageError(f"base image {base_image} does not exist")
    volume = {"DeleteOnTermination": True, "VolumeType": "gp3"}
    if args.volume_gib:
        volume["VolumeSize"] = args.volume_gib
    expected = ["IMAGE_READY", RECIPES[recipe][3]]
    if recipe == "warm":
        expected.append(f"WARM_SOURCE_SHA256 {re.escape(environ['WARM_SRC_SHA256'].lower())}")
    # The recipe's own timer ends the builder earlier; this bounds one that never armed it.
    deadline = time.monotonic() + int(environ.get("WARM_LIFETIME_SECONDS") or "5400") + 600

    # A killed run cannot clean up after itself, so a later one does.
    terminate_builders(ec2, leftover_builders(ec2, config, args.launched))
    launched = []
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
        args.launched += launched
        print(f"builder {launched[0]} started from {base_image}")
        # Two runs can both pass the check above; then the one that launched later ends its own.
        leftover_builders(ec2, config, args.launched, response["Instances"][0])
        ec2.get_waiter("instance_running").wait(InstanceIds=launched)
        wait_until_ready(ec2, launched[0], expected, deadline)
        yield launched[0]
    finally:
        terminate_builders(ec2, launched)


def build(ec2, config, args, environ, recipe):
    """Make an image and a launch-template version that no worker uses yet; return both."""
    render_user_data(recipe, environ)  # refuse a bad input before any request
    pin = config.aws.launch_template_version
    base_image = args.base_image
    if base_image is None:
        if recipe == "base":
            raise ImageError("build base needs --base-image, a Debian 13 arm64 image")
        base_image = template_versions(ec2, config, [pin])[pin]["ImageId"]
    tags = [{"Key": OWNER_TAG, "Value": config.deployment}]
    if recipe == "warm":
        tags.append({"Key": SOURCE_TAG, "Value": environ["WARM_SRC_SHA256"].lower()})
        tags.append({"Key": INPUTS_TAG, "Value": inputs_digest(environ)})
    image_id = None
    try:
        with ready_builder(ec2, config, args, recipe, environ, base_image, tags) as builder:
            image_id = ec2.create_image(
                InstanceId=builder,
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
    print(f"launch-template version {version} has image {image_id}; workers still use version {pin}")
    return version, image_id


def refresh(ec2, path, config, args, environ):
    """Delete old images, build the warm image, test it on a new machine and promote it.

    With ``args.check``, stop before the first of these changes and print what was found.
    """
    canary = {**environ, "WARM_COMMANDS": "true", "WARM_GATE_COMMAND": environ.get("WARM_CANARY_COMMAND")}
    if not canary["WARM_GATE_COMMAND"]:
        raise ImageError("set in the environment or the inputs file: WARM_CANARY_COMMAND")
    for inputs in (environ, canary):
        render_user_data("warm", inputs)  # refuse a bad input before old images go
    aws = config.aws
    pin = aws.launch_template_version
    write_pin(path, config, pin + 1, dry_run=True)
    template = template_versions(ec2, config, [pin])[pin]
    current = {"Key": INPUTS_TAG, "Value": inputs_digest(environ)}
    base_image = args.base_image or template["ImageId"]
    images = ec2.describe_images(ImageIds=[base_image])["Images"]
    if not images:
        raise ImageError(f"base image {base_image} does not exist")
    matches = not (args.base_image or args.volume_gib) and current in images[0].get("Tags", [])
    report = json.dumps({"inputs_sha256": current["Value"], "matches": matches})
    if matches:
        print(report if args.check else f"{template['ImageId']} was built from the current inputs; nothing to do")
        return 0
    args.instance_type = args.instance_type or next(iter(aws.instance_types), template.get("InstanceType"))
    args.subnet_id = args.subnet_id or aws.zones[0].subnet_id
    args.security_group_id = args.security_group_id or template.get("SecurityGroupIds")
    if not (args.instance_type and args.subnet_id and args.security_group_id):
        raise ImageError("no instance type, subnet or security group in the configuration: use the options")

    leftover_builders(ec2, config, args.launched)  # another build can need an image
    if args.check:
        pinned_images(ec2, path, config)  # the refusal that prune makes before it deletes
        print(report)
        return 0
    # Now, and not after the promotion: the file can be a copy, and the controller's own file
    # can go back to the version before while the build runs.
    old = argparse.Namespace(keep=1, pin=[], apply=True)
    left = 0 if args.no_prune else prune(ec2, path, config, old, base_image)
    version, image_id = build(ec2, config, args, environ, "warm")
    try:
        tags = [{"Key": OWNER_TAG, "Value": config.deployment}]
        with ready_builder(ec2, config, args, "warm", canary, image_id, tags):
            print(f"canary passed on {image_id}")
    except BaseException:
        remove_image(ec2, image_id)
        raise
    # From here the pin can name the image, so a failure must leave it.
    promote(ec2, path, config, version)
    return left


def version_before(path, pin):
    """The version that the promotion to ``pin`` replaced, or None without its record above the pin line."""
    record = rb"^# worker_image\.py promoted ([0-9]+) to %d\n[ \t]*launch_template_version[ \t]*=[ \t]*%d(?![0-9])"
    line = re.search(record % (pin, pin), path.read_bytes(), re.MULTILINE)
    return int(line[1]) if line else None


def write_pin(path, config, version, record=b"", dry_run=False):
    """Move the pin of the TOML and put the record above it, in place of the last one, or only check that it can."""
    pin = config.aws.launch_template_version
    text, count = PIN_LINE.subn(rb"%s\g<1>%d" % (record, version), path.read_bytes())
    zones = tuple(dataclasses.replace(zone, launch_template_version=version) for zone in config.aws.zones)
    expected = dataclasses.replace(config.aws, launch_template_version=version, zones=zones)
    like = path.stat()
    # A rename inside one file system is atomic, so the controller never reads half a file.
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".worker-image-") as directory:
        staged = Path(directory, path.name)
        with open(staged, "wb") as output:
            output.write(text)
            os.fchown(output.fileno(), like.st_uid, like.st_gid)
            os.fchmod(output.fileno(), stat.S_IMODE(like.st_mode))
            output.flush()
            os.fsync(output.fileno())
        own = any(zone.launch_template_version != pin for zone in config.aws.zones)
        if own or count != 1 or load(staged).aws != expected:
            raise ImageError("the pin is not one plain line, or a zone has its own launch_template_version: edit by hand")
        if dry_run:
            return
        os.replace(staged, path)
    print(f"{path}: launch_template_version moved from {pin} to {version}")


def rollback(path, config, version):
    """Undo the last promotion. It makes no cloud request, so it works when AWS does not."""
    pin = config.aws.launch_template_version
    if version_before(path, pin) != version:
        raise ImageError(f"no promotion from version {version} to the current version {pin} is recorded")
    write_pin(path, config, version)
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
    write_pin(path, config, version, record=b"# worker_image.py promoted %d to %d\n" % (pin, version))
    command = [sys.executable, str(Path(__file__).resolve()), "--config", str(path), "promote", str(pin), "--rollback"]
    print(f"new workers use {image_id}. To go back:\n{shlex.join(command)}")
    return 0


def pinned_images(ec2, path, config, extra=()):
    """The images that must stay for a pin; refuses when a version to keep is gone."""
    pins = {config.aws.launch_template_version, *extra}
    pins.update(zone.launch_template_version for zone in config.aws.zones)
    before = version_before(path, config.aws.launch_template_version)
    if before:
        pins.add(before)
    return {data["ImageId"] for data in template_versions(ec2, config, sorted(pins)).values()}


def prune(ec2, path, config, args, base_image=None):
    pinned = pinned_images(ec2, path, config, args.pin) | {base_image}
    owned = ec2.describe_images(
        Owners=["self"], Filters=[{"Name": f"tag:{OWNER_TAG}", "Values": [config.deployment]}]
    )["Images"]
    owned.sort(key=lambda image: image["CreationDate"], reverse=True)
    newest = [image["ImageId"] for image in owned if image["State"] == "available"][: args.keep]
    left = []
    for image in owned:
        image_id = image["ImageId"]
        # A pending image can belong to a build at work.
        why = "pinned" if image_id in pinned else "newest" if image_id in newest else "pending"
        if why != "pending" or image["State"] == "pending":
            print(f"keep {image_id} {image['Name']} ({why})")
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
    build_command = commands.add_parser("build", help="build an image and a launch-template version")
    build_command.add_argument("recipe", choices=sorted(RECIPES))
    refresh_command = commands.add_parser(
        "refresh", help="prune, build, test and promote the warm image when its inputs changed"
    )
    for command in (build_command, refresh_command):
        by_hand = command is build_command
        command.add_argument("--base-image", help="default for warm: the image of the pinned version")
        command.add_argument("--instance-type", required=by_hand)
        command.add_argument("--subnet-id", required=by_hand)
        command.add_argument("--security-group-id", required=by_hand, action="append")
        command.add_argument("--volume-gib", type=positive, help="root volume size; default: the base image's")
    refresh_command.add_argument("--inputs", help="JSON file with the inputs; the environment is then ignored")
    refresh_command.add_argument(
        "--check", action="store_true", help="change nothing; print the inputs digest and whether the pinned image has it"
    )
    refresh_command.add_argument("--no-prune", action="store_true", help="keep the old images")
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
    args.launched = []  # every builder of this run: EC2 can still show a terminated one as live
    # Without this, SIGTERM and SIGHUP would skip the clean-up of the builder. `uv run` passes on
    # a signal that the process group also gets, so a second one must not end the clean-up.
    def stop(*_):
        for number in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, signal.SIG_IGN)
        sys.exit(1)

    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, stop)
    aws_errors = ()
    # A rollback makes no cloud request, so it must not need the SDK either.
    if not (args.command == "promote" and args.rollback):
        try:
            import boto3  # noqa: F401
            from botocore.exceptions import BotoCoreError, ClientError
        except ImportError:
            sys.exit("boto3 is missing: run this script with `uv run python`")
        aws_errors = (BotoCoreError, ClientError)
    try:
        path = Path(args.config).resolve()
        with open(path, "rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ImageError("another run holds the lock on this configuration") from None
            # A promotion replaces the file, so a lock on a file that lost its name
            # protects nothing: check the path still names the locked file, then read.
            if not os.path.samestat(os.fstat(lock.fileno()), path.stat()):
                raise ImageError("the configuration was replaced while this run opened it; run it again")
            config = load(path)
            if args.command == "promote" and args.rollback:
                return rollback(path, config, args.version)
            ec2 = ec2 or ec2_client(args.profile, config.aws.region)
            if args.command == "build":
                build(ec2, config, args, environ, args.recipe)
                return 0
            if args.command == "refresh":
                return refresh(ec2, path, config, args, environ if args.inputs is None else read_inputs(args.inputs))
            if args.command == "promote":
                return promote(ec2, path, config, args.version)
            return prune(ec2, path, config, args)
    except (ImageError, Refusal, OSError, *aws_errors) as error:
        print(f"error: {error} {getattr(error, 'detail', '')}".rstrip(), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
