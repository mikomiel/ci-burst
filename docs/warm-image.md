# Warm worker image

A warm worker image is the base worker image plus one extra layer: the package
and tool caches that a consumer's jobs would otherwise download on every worker.
The layer is optional. An operator who never runs it keeps the cold base image
that [`deploy/runner/image/provision.sh`](../deploy/runner/image/provision.sh)
builds, and nothing else in this repository changes.

This document owns the [runbook](#runbook) and the examples. The layer is
[`warm-cache.sh`](../deploy/runner/image/warm-cache.sh), and
[`worker_image.py`](../deploy/runner/image/worker_image.py) builds the image from
it. The image directory's [README](../deploy/runner/image/README.md) owns the base
image and the rollout of any image; [runner-setup.md](runner-setup.md) links here.

## What it is and what it is not

- **Generic.** The script knows no consumer. You supply a source archive, its
  sha256, the warm commands and optionally an offline gate command. No command
  that fills a cache lives in this repository.
- **The script holds no long-lived credential.** It gets no AWS keys, no instance
  profile and no Forgejo token, creates no image, makes no provisioning call and
  ends at a marker. Its user data carries one presigned S3 URL that expires, and
  the script fetches the source archive through it. The URL is bearer access to
  that archive, so treat it as a secret (the console tail masks it).
  `worker_image.py` creates the image, with the credentials of the person who runs
  it and never with those of the controller or a worker.
- **A cache check, not a safety check.** A gate command that fails on a download
  tests that the cache serves the warm commands; the script itself does not forbid
  the network. It does not prove that the image is safe: it says nothing about
  the software the commands installed, the content of the archive or the base
  image. An offline switch covers the tool's own fetches only: an install script
  that the tool runs, such as an npm `postinstall` that fetches a binary, can
  still download and succeed, so check those steps separately.
- **Downloads only.** A warm cache removes downloads. The job still resolves its
  own lockfile and runs its own commands, so it checks the same things as on a
  cold worker. It is not a shortcut around a check.
- **Optional and not enforced.** The controller does not know a
  worker image is warm. It uses the image that the launch-template version
  names, and it checks no canary evidence.

No speed-up is promised here. One consumer measured burst jobs about twice as
slow as on persistent runners that keep warm caches, and a test image passed an
offline gate. Those are small samples from one consumer. Measure your own jobs
([Canary and cutover](#canary-and-cutover)).

## The cache the jobs read

Jobs run as the unprivileged `runner` account with the cache environment that
[`deploy/runner/bootstrap.sh`](../deploy/runner/bootstrap.sh) sets. The warm
commands run with the same variables, so what they write is what jobs read:

| Variable | Value |
|---|---|
| `XDG_CACHE_HOME` | `/var/lib/forgejo-runner/cache` |
| `UV_CACHE_DIR` | `/var/lib/forgejo-runner/cache/uv` |
| `NPM_CONFIG_CACHE`, `npm_config_cache` | `/var/lib/forgejo-runner/cache/npm` |
| `PIP_CACHE_DIR` | `/var/lib/forgejo-runner/cache/pip` |
| `CI_PROFILE_CACHE_ROOT` | `/var/lib/forgejo-runner/cache/validation` |

[`deploy/runner/cache-env.sh`](../deploy/runner/cache-env.sh) is the one
definition, and a repository test fails when `bootstrap.sh`, `provision.sh` or
`warm-cache.sh` carries a different name or value. The clean-up keeps only the
`cache` directory, so anything a warm command writes elsewhere in the runner home
is removed, and a tool that is not told to use the cache variables must be
pointed at a path under `/var/lib/forgejo-runner/cache`.

The cache must belong to the account `runner`. `warm-cache.sh` runs every warm command
as that account. The bootstrap does not change the owner of cache files, because that
reads each file's metadata from the snapshot and delays the job. If you fill a cache
by hand as root, run `chown -R runner:runner /var/lib/forgejo-runner/cache` before you
create the image.

Jobs get exactly those variables and no others from the bootstrap. A tool that
needs another variable to find its cache (for example Playwright's browser path)
needs the consumer's workflow to set it for the job; see [Playwright
browsers](#playwright-browsers).

## Inputs

`warm-cache.sh` reads environment variables, never the archive.
`worker_image.py build warm` takes them from your environment and also requires
`WARM_GATE_COMMAND`. It does not pass `WARM_SNAPSHOT_SECONDS`, so the default
applies. `refresh` can take them from an [inputs file](#inputs-file-and-check) instead.

| Variable | Required | Meaning |
|---|---|---|
| `WARM_SRC_URL` | yes | `https` URL of a `.tar.gz` source archive that the builder can fetch without credentials. |
| `WARM_SRC_SHA256` | yes | The archive's sha256, 64 hex digits. The script refuses to run without it and stops when the fetched bytes differ. |
| `WARM_COMMANDS` | yes | The warm commands, one per line. Blank lines and lines that start with `#` are ignored. At least one is required. |
| `WARM_GATE_COMMAND` | no | One command that tests that the warm layer is enough, run after the warm commands in the same account, environment and network. The script does not forbid downloads: the command must, with its tool's offline switch ([Examples](#examples)). The script tests only the command's final exit status, so join steps that must all succeed with `&&`, never `;`. |
| `WARM_LIFETIME_SECONDS` | no | Builder lifetime bound, 600 to 14400, default 5400. |
| `WARM_SNAPSHOT_SECONDS` | no | How long the script sleeps after it prints the marker, 60 to 3600, default 1800. Not an uptime guarantee: the lifetime timer can end the builder sooner. |
| `WARM_SRC_STRIP_COMPONENTS` | no | Leading path components that extraction drops, 0 or 1, default 0. A forge archive wraps the source in one directory and needs 1. Any other value stops the script before the fetch. |

Each command runs from the extracted source root, as the `runner` account, in its
own transient systemd unit:

```sh
systemd-run --wait --pipe --collect --expand-environment=no \
  --uid=runner --gid=runner --property=KillMode=control-group \
  env -i HOME=... PATH=... LC_ALL=C.UTF-8 <cache environment> \
  bash -c 'umask 0022; cd SRC && COMMAND'
```

`env -i` keeps root's environment, and any credential in it, out of consumer
commands, and drops the variables systemd adds for a user service.
`--expand-environment=no` stops systemd from replacing `${NAME}` and `$NAME` in
the arguments with its own (empty) values first, so a command may write
`"${UV_CACHE_DIR}"` or `$HOME` and bash resolves it from the variables above. The
umask matches a job's. A command sees only those variables. Its stdout and stderr go
to a log, never to the script's output. When a command ends, its unit's control
group ends with it, so a background process it started dies too.

## What the script does

1. Arms a lifetime timer (`systemd-run --on-active`) that powers the builder
   off. It is armed first, so no later step can leave a builder running.
2. Refuses before any fetch or consumer command when the sha256 or the warm
   commands are missing or malformed. Then adds firewall rules that reject the
   instance metadata addresses for every account except root, as the worker bootstrap
   does, and checks each rule, so no consumer command can read the user data and
   the archive URL in it; a rule that is not in place ends the build. DHCP
   renewals do not change firewall rules. A failure tail also shows the URL, or
   its query, as `[archive-url]`.
3. Fetches the archive and compares its sha256 with `WARM_SRC_SHA256`. Only then
   does the `runner` account, never root, extract it into a fresh directory
   outside the runner home. Root feeds the archive on standard input and the
   account unpacks it with `--no-same-owner --no-same-permissions`, so an archive
   cannot create a device node or a root-owned file: such an archive fails the
   extraction and the build.
4. Runs the warm commands in order, then the gate if one is set.
5. Fails unless no process of the `runner` account remains (it looks again after a
   short settle, then kills the units and looks once more). Then removes the
   extracted source, the runner registration file and every entry of the runner
   home except `cache`, and runs `cloud-init clean --logs`. The last step also
   removes the saved user data, which holds the archive URL. Every clean-up step
   is fatal, and the process check repeats right before the marker, so a late
   background writer cannot change the image after the clean-up.
6. Prints `CACHE size=...`, then `WARM_SOURCE_SHA256 <digest>`, then
   `IMAGE_READY` as its last line, and sleeps for the snapshot window; the
   lifetime timer can end the builder sooner.

**Success** is the `IMAGE_READY` line. The script does not power the builder off,
because the image is created from the running builder. The lifetime timer still
ends the builder if nobody does.

**Failure** prints `WARM FAIL ...`, then up to 60 lines of the consumer log with
every line prefixed by `  | `, holds for 300 seconds so the console can be read,
and runs `shutdown -h now`. No failure prints `IMAGE_READY`. Only the script
prints that marker, and a consumer command cannot forge it: its output is in the
log, and the framed tail first replaces every byte that is not a tab, a newline
or printable ASCII with `?`, so no carriage return, escape sequence or Unicode
line separator can start a console line of its own. Trust a line that is exactly
`IMAGE_READY` and nothing that starts with `  | `.

## Runbook

Every identifier below is a placeholder. Replace `<...>` with your own value.
Never commit a real identifier, and never commit or log a presigned URL.

Steps 1 and 2 supply the archive. After that, [`refresh`](#refresh-in-one-command)
does the rest in one command. Steps 3 and later describe each part, for a first image,
a new base image or a deployment with a pin for each zone.

### Refresh in one command

`refresh` is the repeatable way to keep a warm image current. It needs the same
variables as `build warm`, and one more:

- `WARM_CANARY_COMMAND`: one command that tests the finished image. It runs on a new
  machine that starts from that image, in the same account and environment as a job. Make
  it fail when the image does not serve the job, for example with the tool's offline
  switch.

```sh
export WARM_CANARY_COMMAND='UV_OFFLINE=1 uv sync --frozen'
uv run python deploy/runner/image/worker_image.py \
  --config <deployment.toml> --profile <your-profile> refresh
```

1. It compares the inputs with the tag `warm-inputs-sha256` of the pinned image. The tag
   covers the archive digest, the strip option, the warm and the gate commands and
   `warm-cache.sh`, but not the URL. When they are equal, it makes no change and ends
   with 0, so you can run it after every lockfile change or on a schedule.
2. It checks that the pin can move and that no other builder is at work
   ([step 3](#3-build-the-image)), then deletes old images (`prune --keep 1 --apply`).
   The pinned image, the one before it, the newest one and a named base image stay.
3. It builds a new image and a launch-template version ([step 3](#3-build-the-image)).
4. It starts one machine from the new image and runs the canary command. When this fails,
   it deletes the image and leaves the pin unchanged.
5. It moves the pin (`promote`) and prints the command to go back.

The instance type, the subnet and the security groups come from the deployment TOML and
the pinned template version; the options of `build` override them.

- The canary proves that the image starts and that the command passes. It does not run
  the worker bootstrap or a job, so look at the first jobs on the new version.
- After a rollback, a new manual `refresh` builds and pins the same inputs again. Correct
  the cause first. The [scheduled refresh](#scheduled-refresh) does the same, except when
  it [holds](#rollback-reset-and-turning-off).
- The base layer does not change. For a new operating system or toolchain, run
  `build base`, then `refresh --base-image <new-image>`. This option and `--volume-gib`
  always build.
- The canary fetches the archive again. A presigned URL must stay valid for the whole
  run, for example three hours.
- The command changes the local TOML. When the controller runs on another host, work on a
  fresh copy and copy it back, but only if the file on that host did not change in the
  meantime. Copy it also when the command exits with 1 after it printed that the pin moved.

### Inputs file and check

`refresh --inputs <file>` reads its inputs from a JSON object and ignores those in the
environment. The only keys are `WARM_SRC_URL`, `WARM_SRC_SHA256`, `WARM_COMMANDS`,
`WARM_GATE_COMMAND`, `WARM_SRC_STRIP_COMPONENTS`, `WARM_LIFETIME_SECONDS` and
`WARM_CANARY_COMMAND`. Each value is a string: put a number in quotes.

```json
{
  "WARM_SRC_URL": "https://sources.example.org/warm/source.tar.gz",
  "WARM_SRC_SHA256": "0000000000000000000000000000000000000000000000000000000000000000",
  "WARM_COMMANDS": "uv sync --frozen\ncd tools && uv sync --frozen",
  "WARM_GATE_COMMAND": "rm -rf .venv && UV_OFFLINE=1 uv sync --frozen",
  "WARM_CANARY_COMMAND": "UV_OFFLINE=1 uv sync --frozen",
  "WARM_LIFETIME_SECONDS": "7200"
}
```

Whoever can write this file decides which commands run on the builder, and so what the
worker image contains. Give it the same protection as the main branch of the repository
whose caches it warms.

The command refuses a missing file, content that is not a JSON object, another or a
repeated key, a value that is not a string, and a URL with a query string or user
information, because either can be a credential. It refuses before any cloud request and
shows no value. A presigned URL ([step 2](#2-host-the-archive-at-a-credential-free-url))
therefore does not work here.

`refresh --check` changes no image, builder, launch-template version or pin. It takes the
same options and inputs as `refresh` and prints one line:

```json
{"inputs_sha256": "<64 hex digits>", "matches": false}
```

`matches` says whether the pinned image has these inputs. With `--base-image` or
`--volume-gib` it is `false`, because `refresh` then always builds. The exit code is 0 for
both values and 1 for a refusal. When `matches` is `false`, the check also made every
refusal that `refresh` makes before its first change, for example for a pin that cannot
move or a builder at work. To test the pin, it makes a temporary directory beside the TOML
and removes it, so it needs write access there.

`refresh --no-prune` keeps the old images. Use it when you ran `prune` yourself before.

### Scheduled refresh

An optional timer runs `refresh` on the host of the controller. It is off until you
enable it. The host program
[`ci-burst-image-refresh.py`](../deploy/ci-burst-image-refresh.py) runs the script of the
controller image in a container, on a copy of the deployment TOML. It needs Python 3.11
or newer, the `ci-burst` podman network and the textfile directory of node-exporter
(`/var/lib/prometheus/node-exporter`).

#### Setup

Create a separate AWS identity with the rights of
[`image-build-policy.json`](../deploy/iam/image-build-policy.json); ci-burst creates none.

**Prerequisite:** the policy must have the `aws:TagKeys` condition of the example in
`LaunchOnlyTaggedBuilders` and `TagOnlyOnCreation`. A policy that you made from an older
example does not. Without it, the identity can also put the ownership tags of the
controller on a machine.

[`create-identity.sh`](../deploy/iam/create-identity.sh) creates the user and puts its
`default` profile in `/etc/ci-burst/aws-image` on the controller host. Run it on your own
machine with a copy of the policy that has your values. This prints the plan; the same
command with `apply` at the end does it:

```sh
deploy/iam/create-identity.sh ci-burst-image-refresh image-build.json <controller-host> \
  /etc/ci-burst/aws-image
```

Then install from a checkout on the controller host:

```sh
install -m 0755 deploy/ci-burst-image-refresh.py /usr/local/sbin/ci-burst-image-refresh
install -m 0644 deploy/ci-burst-image-refresh.service deploy/ci-burst-image-refresh.timer \
  /etc/systemd/system/
systemctl daemon-reload
```

The deployment of your main branch then delivers the [inputs file](#inputs-file-and-check)
as `/etc/ci-burst/image-inputs.json`. It writes a new file beside it and renames that over
the old one. Only that deployment and root may write the file or its directory: who can do
so decides what the workers run. The program reads it as root, so mode `0600` is enough.

```sh
systemctl start --no-block ci-burst-image-refresh.service   # can build for hours
journalctl -fu ci-burst-image-refresh.service
systemctl enable --now ci-burst-image-refresh.timer
```

Install the program and the units again after an upgrade that changes them;
`ci-burst-refresh` updates only the image.

#### What one run does

It locks the live TOML, copies it and asks `refresh --check` whether the pinned image has
the inputs. If it does not and a build may start, it deletes old images
(`prune --keep 1 --apply`) by the pins of that copy, and releases the lock. A snapshot that
stays does not stop the run. Then it builds and tests on the copy
(`refresh --no-prune`), so you can change settings meanwhile. Last, it locks the live TOML
again, checks that its pin did not move, and runs `promote` on a new copy as a check. When
that passes, the program itself changes only the pin and its record in the current file, so
your changes stay. It publishes no file that the container wrote. It prints the
command to go back. If a tool renders the TOML, put the new pin in its source.

At least 6 hours pass between builds (`--min-hours`), and at most 2 builds start while
the digest of the inputs stays the same. A failed or killed build counts. The result is
one of:

| Result | Meaning |
|---|---|
| `current` | The pinned image has the inputs. |
| `promoted` | A tested image is pinned. |
| `held` | You moved the pin away from the last scheduled promotion. |
| `waiting` | The time or count limit applies. |
| `no_inputs` | No inputs file, and no check has completed yet. |
| `failed` | See the journal. The exit status is 1. |
| `unfinished` | A build runs, or a run was killed during one. |

A run that cannot get the first lock is `failed` and counts no attempt. When the pin moved
during a build, or the second lock stays busy, the live file stays as it is and the new
image remains until a later `prune`. A killed run can leave a builder;
its lifetime timer ends it, and until then a run is `failed`.

#### Rollback, reset and turning off

- **Rollback:** run the printed command, `ci-burst-image-refresh --rollback <version>`. It
  also works during a build, and that build then pins nothing.
- **Hold:** after a rollback of the last scheduled promotion, the schedule records `held`
  and does not build the same inputs again. New inputs end the hold. So the schedule
  can build and pin again when the inputs changed before the rollback, as during a build.
  To stop that, disable the timer until the inputs are correct.
- **Reset:** delete `/var/lib/ci-burst-image-refresh/state.json`. This ends the limits and
  a hold, so the next run can build. An unreadable state file stops every run until then.
- **Turn off:**

  ```sh
  systemctl disable --now ci-burst-image-refresh.timer
  systemctl stop ci-burst-image-refresh.service   # or let the run end; stop ends its builder
  rm -f /var/lib/prometheus/node-exporter/ci-burst-image-refresh.prom
  ```

  The last command removes the series, so the conditions below have no result. If your
  monitoring also alerts on missing data, pause those rules first.

#### Alerts

Every series has the `deployment` label and the prefix `ci_burst_image_refresh_`.
`last_result` also has the label `result`.

| Alert | Condition |
| --- | --- |
| Image does not match | `time() - ci_burst_image_refresh_mismatch_since_timestamp_seconds > 86400` |
| No completed check | `time() - ci_burst_image_refresh_last_check_timestamp_seconds > 43200` |

No check runs during a build. The longest run is 10 hours (`TimeoutStartSec`), and the next
one starts 1 hour after the last run ended, so two checks can be about 11 hours apart. The
12 hours of the second alert leave a margin; raise them with either value.
Neither alert can fire before the first completed check, so look at the result of the
first run.

#### What the policy does not limit

The example identity can read template user data, launch from any image of the Region in
the named subnet and security group, add any version to the worker template and delete
tagged images, the pinned one included. It cannot put an instance profile on a builder,
change the default template version or use a service outside EC2. It does **not** limit
the instance type or count, so it is no cost bound.

### 1. Make the source archive and its digest

Archive what the warm commands read: the lockfiles, the manifests and whatever
else the commands need to resolve and install. Smaller is better, and it must not
contain a secret.

```sh
# Archive the source directory. The archive is extracted at the root of the
# directory the commands start in.
tar -czf source.tar.gz -C <source-dir> .
# The digest identifies the lockfile basis of the image. Keep it for the tag.
SRC_SHA256=$(sha256sum source.tar.gz | cut -d' ' -f1)
```

### 2. Host the archive at a credential-free URL

The builder fetches the archive without a credential. A short-lived presigned URL
on a private bucket does that. The URL grants read access to the archive until it
expires: keep the lifetime short, never log it, never put it in a file you commit,
and never paste it into a ticket or a chat.

```sh
# Upload to a private bucket (block public access stays on).
aws s3 cp source.tar.gz s3://<bucket>/warm/source.tar.gz
# Presign for 30 minutes. Keep it in a shell variable; do not echo it.
SRC_URL=$(aws s3 presign s3://<bucket>/warm/source.tar.gz --expires-in 1800)
```

The URL ends up in the builder's user data, which anyone who can describe the
instance attribute can read until the builder is gone. `cloud-init clean --logs`
removes the saved copy on the builder, and the expiry bounds the rest.

### 3. Build the image

Run the script from a checkout, with your own AWS credentials (`--profile`).
[`deploy/iam/image-build-policy.json`](../deploy/iam/image-build-policy.json) is an
example of the rights it needs. An administrator applies such a policy to the person
who builds; the controller and the worker get none of these rights.

```sh
# The warm commands, one per line, and the offline gate. Replace them with your
# own; see "Examples" below for each ecosystem.
export WARM_COMMANDS='uv sync --frozen'
export WARM_GATE_COMMAND='rm -rf .venv && UV_OFFLINE=1 uv sync --frozen'
export WARM_SRC_URL="$SRC_URL" WARM_SRC_SHA256="$SRC_SHA256"

# Use the deployment TOML that the controller uses. The subnet must reach the
# archive URL and the package hosts your commands download from.
uv run python deploy/runner/image/worker_image.py \
  --config <deployment.toml> --profile <your-profile> \
  build warm \
  --instance-type <instance-type> \
  --subnet-id <subnet-id> \
  --security-group-id <security-group-id> \
  --volume-gib <size-gib>
```

The command:

1. takes the image of the pinned `aws.launch_template_version` as the base
   (`--base-image` names another one);
2. refuses when another builder of the deployment is at work, terminates a leftover one,
   then launches one on-demand builder without an instance profile. The builder
   terminates on shutdown and its storage is deleted with it;
3. reads the serial console, which can lag by some minutes, until it shows
   `WARM ok gate`, `WARM_SOURCE_SHA256` with your digest, and `IMAGE_READY`. Each must
   be a whole line. A kernel or `cloud-init[...]:` prefix is accepted, also after the
   login prompt, because the direct copy to the serial port can stop when that starts;
4. creates the image, waits until it is available, and terminates the builder;
5. adds a launch-template version: a copy of the pinned version with only the image
   changed. It prints the number. **No worker uses that version yet.**

A failure or an interrupt terminates the builder and removes an unfinished image. The
script prints the end of the console when it sees there that the recipe failed, or when
the builder stops or the wait times out before the result is complete. Fix the cause
and run the command again: it starts from nothing. If the script itself is killed, the
lifetime timer ends the builder. Until then, the next run refuses and names it.

The script allows one command at a time for one configuration file, with a
lock on that file. The lock works on one host only, so `build` and `refresh` also look
for a builder of their deployment in EC2. A builder is at work when it is `pending` or
`running` and younger than 14400 seconds, the longest `WARM_LIFETIME_SECONDS`, whatever
the run that looks has set. Then the command names it, changes nothing and ends with 1:
wait for that build to end. A `stopping`, `stopped` or older builder is a leftover, and
the next launch terminates it.
When two runs launch at the same time, the one that launched later yields. A run
terminates its own builder and leftovers only.

The image and its snapshot carry three tags. `ci-burst:image-deployment` marks the owner
for [cleanup](#remove-old-images). `warm-source-sha256` names the archive, and so the
lockfiles, that the layer was built from. `warm-inputs-sha256` names all inputs of the
layer, for [`refresh`](#refresh-in-one-command).

EC2 limits user data to 16 KB. The script travels compressed, about 6 KB, and a
presigned URL is often 1.5 to 2.5 KB. When the limit is exceeded the command refuses
before the launch: put the command lists in scripts inside the source archive, where
the digest covers them, and keep the inputs to one line each, for example
`WARM_COMMANDS='bash warm.sh'`.

### Canary and cutover

This section is for a `promote` by hand; `refresh` runs its canary command instead.

Before the move, run a canary: it is an operator obligation. The controller does not
enforce it or check for its evidence, and `promote` does not either: the image rights
can show that an instance existed, not that it ran a job. Write the evidence of steps
2 and 3 into the note about the promotion.

1. Launch the image of the new version from a separate test launch template, with a test-only bootstrap, instance profile, registration scope and labels that no production job targets, and run a job from a test
   repository through it. Do not launch the new version itself for the
   canary: it copies the production template except for the image, so its
   bootstrap and instance profile register a production runner that can take a
   production job, whatever deployment or identity launches it.
2. Confirm the job finds the warm cache and downloads little, and that its result
   matches a job on the current version. Run the
   [pilot toolchain checks](pilot-checklist.md#1-image-and-template) as the job
   user in the isolated canary.
3. Compare job duration for the same jobs on the cold and the warm version, and
   record it. Only then move the pin, on the host where the controller reads the TOML:

   ```sh
   uv run python deploy/runner/image/worker_image.py \
     --config <deployment.toml> --profile <your-profile> \
     promote <new-version>
   ```

   The next controller pass uses the new version. If a tool generates the TOML,
   make the same change in its source, or the tool moves the pin back.
4. After cutover, repeat the toolchain checks as the job user on a newly
   launched worker ([Build](../deploy/runner/image/README.md#build) step 3).

`promote` refuses when:

- the launch-template data of the new version differs from the pinned version in
  anything except the image. It names the fields and never prints a value;
- the image is not available or has no tag `ci-burst:image-deployment=<deployment>`;
- a zone candidate has its own `launch_template_version`. Such a deployment needs one
  new version for each pin: check and move the pins by hand.

It changes only the number in the `launch_template_version` line, and records the old
and the new number in one comment line above it, `# worker_image.py promoted <old> to
<new>`. It replaces the file in one step, with its owner and mode kept, so the pin and
the way back always agree. It prints the command to go back:

```sh
uv run python deploy/runner/image/worker_image.py \
  --config <deployment.toml> promote <previous-version> --rollback
```

The rollback makes no AWS request and removes the comment. It undoes only the last promotion, and it refuses
when someone moved the pin after that promotion. Workers that already run keep their
image until they end.

### Remove old images

Each image has a snapshot whose storage is billed and which ci-burst does not track.
The retention rule is: keep the image of every version that the deployment TOML pins
(`aws.launch_template_version` and each zone's own `launch_template_version`), keep
the image you would roll back to, and keep the newest few. The command keeps the image
from before the last `promote` by itself. It finds that image from
the comment that `promote` writes directly above the pin line, so leave the comment
there.

```sh
# List what would go. Name one more version to keep with --pin; repeat it for more.
uv run python deploy/runner/image/worker_image.py \
  --config <deployment.toml> --profile <your-profile> \
  prune --keep 3 --pin <version>
# The same with --apply deletes the listed images and their snapshots.
```

- Use the TOML that the controller uses now. The command reads the pins from it and
  refuses when a pinned version does not exist or names no literal image.
- Only images with the tag `ci-burst:image-deployment=<deployment>` are deleted. To
  hand over an image that you made by hand, put that tag on the image and on its
  snapshots.
- `--keep` counts available images. An image that is still `pending` stays, because a build can be
  at work. An image that a killed build left goes with the
  other old ones.
- Launch-template versions stay: they cost nothing. A version whose image was deleted
  cannot launch, so do not pin it again.
- The command names each snapshot that AWS did not delete and exits with 1. Delete
  those by hand, because the image that led to them is gone.

## Examples

Each example pairs warm commands with an offline gate. The commands run in the
cache environment above, from the extracted source root, as the `runner`
account. They are generic starting points: adapt the paths to your layout and
check them on your own builder before you rely on them.

A gate forbids downloads in the way that tool offers, so a missing cache entry
fails the gate instead of being fetched. The script does not block the network;
the mechanism is the command's.

### uv

```sh
# WARM_COMMANDS: one line per project that has a lockfile.
uv sync --frozen
cd <project-dir> && uv sync --frozen

# WARM_GATE_COMMAND: remove the environment, then rebuild it from the cache alone.
rm -rf .venv && UV_OFFLINE=1 uv sync --frozen
```

`UV_CACHE_DIR` is already set, so the downloaded and built wheels land in the
shared cache.

### npm

```sh
# WARM_COMMANDS
npm ci

# WARM_GATE_COMMAND: reinstall from the npm cache without registry fetches.
# --offline does not stop a lifecycle script from downloading; check those apart.
rm -rf node_modules && npm ci --offline
```

### pip

The base image installs `python3` without `pip`, so run pip through `uvx` or use
the one your project provides.

```sh
# WARM_COMMANDS: download every locked distribution into a directory under the cache.
uvx pip download -r requirements.txt -d "$PIP_CACHE_DIR/downloads"

# WARM_GATE_COMMAND: install from that directory alone, into a throwaway target
# inside the source tree, which the script removes.
uvx pip install --no-index --find-links "$PIP_CACHE_DIR/downloads" -r requirements.txt --target .gate-target
```

A job reads this directory only when its own `pip install` passes
`--find-links` for it. An alternative that a plain `pip install` finds by itself
is an install into a throwaway environment, which fills pip's HTTP cache under
`PIP_CACHE_DIR`. The gate above proves the directory form only.

### Playwright browsers

```sh
# WARM_COMMANDS: install the browser into a path under the cache.
npm ci
PLAYWRIGHT_BROWSERS_PATH="$XDG_CACHE_HOME/ms-playwright" npx playwright install chromium

# WARM_GATE_COMMAND: launch it from the cache; a missing browser fails.
PLAYWRIGHT_BROWSERS_PATH="$XDG_CACHE_HOME/ms-playwright" node -e "require('playwright').chromium.launch().then(b => b.close())"
```

The job environment is the bootstrap's, and the bootstrap does not set
`PLAYWRIGHT_BROWSERS_PATH`. A job that does not set it looks in the default
location, finds nothing and downloads again. The consumer's workflow therefore
sets the same path for the job:

```yaml
env:
  PLAYWRIGHT_BROWSERS_PATH: /var/lib/forgejo-runner/cache/ms-playwright
```

The system libraries a browser needs are part of the base image, not the warm
layer.

### A monorepo check runner

When a repository has its own check runner, give it a prime mode that fills
every cache the checks read and an offline mode that fails on any download. The
two flags below are placeholders for whatever your runner offers.

```sh
# WARM_COMMANDS: fill the caches for every check group.
./scripts/check --prime

# WARM_GATE_COMMAND: run one group with downloads forbidden.
./scripts/check --offline --group <group>
```

## Size

Expect the layer to be on the order of one to a few gigabytes. One consumer's
cache measured about 1.8 GB. That figure is an order of magnitude, not a limit:
the script prints `CACHE size=...` before the marker so you can record yours. The
snapshot stores the whole image, so a larger layer costs storage and a slower
first read on each new worker.

## Rebuild when a lockfile changes

Rebuild the layer when a lockfile that the warm commands read changes, and when
the base image changes, because the layer is added to one base image. Make a new
archive and run [`refresh`](#refresh-in-one-command). The new digest identifies the
new image.

An older warm image does not break a job. For a content-addressed package or
download cache (uv, npm, pip, browser downloads) a stale entry costs only time:
the job resolves its own lockfile against the cache and downloads what is
missing.

That claim stops at those caches. Any other cache a consumer places under
`cache/`, such as a validation or result cache, is the consumer's to key on its
source, lockfiles, toolchain and environment. ci-burst does not guarantee that
such a cache is valid for the job that reads it, and nothing here says a stale
entry is harmless.
