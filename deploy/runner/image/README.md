# Worker image

The worker image is an operator-owned prerequisite. This directory carries the
recipe that reproduces it, so a rebuild starts from source rather than from an
old launch-template version.

| File | Purpose |
|---|---|
| [`provision.sh`](provision.sh) | The build recipe: OS packages, the pinned toolchain, the unprivileged runner account and a post-install inventory check. Run it as root on a fresh Debian 13 arm64 builder. |
| [`worker_image.py`](worker_image.py) | The command a person runs from a checkout: `build base` and `build warm` make an image and a launch-template version from the two recipes, `promote` moves the pin of the deployment TOML to a version that differs only in the image, and back, `prune` deletes old images, and `refresh` does all of it for the warm layer. |
| [`warm-cache.sh`](warm-cache.sh) | Optional warm-cache layer, run as the user data of a builder launched from the current worker image. It warms the job account's cache from a consumer's source archive and commands and prints `IMAGE_READY`. [`docs/warm-image.md`](../../../docs/warm-image.md) owns the runbook and the examples. |
| [`../cache-env.sh`](../cache-env.sh) | The one definition of the job-account cache environment. `provision.sh` installs a byte-identical copy at `/etc/ci-burst/cache-env.sh`, and a test fails when `bootstrap.sh`, `provision.sh` or `warm-cache.sh` differs from it. |
| [`../bootstrap.sh`](../bootstrap.sh) | The source of the recorded deployment's runtime user data, published as its launch-template version with the Forgejo URL and the labels filled in. It installs nothing; it reads the registration token, registers one ephemeral runner, runs one job and terminates. |

## Pins

### Portable prerequisites

An independent operator needs nothing outside this directory for these:

| Input | Value |
|---|---|
| Base image | a fresh Debian 13 arm64 instance with cloud-init |
| Privilege | root on the builder; the recipe installs packages and writes under `/usr/local` |
| Egress | the builder's Debian apt repositories, `github.com`, `nodejs.org`, `code.forgejo.org`, and the Python package index (`pypi.org` and `files.pythonhosted.org`) |

The package index is an input because the recipe installs ruff with `uv tool
install`, which resolves the release from the index and downloads it from the
artifact host on a builder that has no cached wheel. Redirect targets of the
listed hosts are included — the GitHub release downloads in particular resolve
to GitHub's asset hosts — so allow the redirect host as well as the URL the
recipe names. A build that cannot reach one of these fails at that step, and
the exit trap shuts the builder down before `IMAGE_READY`.

### Inputs and pinned versions

| Item | Value |
|---|---|
| `RUFF_VERSION` | the ruff release to install, for example `0.17.4`; the build exits when it is unset |
| uv | 0.13.7 |
| node | 24.22.1 |
| promtool | 3.16.0 |
| actionlint | 1.7.12 |
| zizmor | 1.33.1 |
| forgejo-runner | 13.2.1 |

Set `RUFF_VERSION` to the ruff release this image should carry and record it
with the image, so a rebuild does not depend on a value held somewhere else.
The recipe refuses to guess it, because a hard-coded value is how an image
drifts from the version its jobs were tested against. The six tool downloads
are literals in [`provision.sh`](provision.sh), each beside its release
checksum.

The apt packages are not pinned: they resolve from the builder's configured
Debian repositories at build time, so a later rebuild can carry different OS
package versions even with the same tool pins. Pin a Debian snapshot
repository if the OS layer must be reproducible.

## What the image contains

This section lists the tools that a CI job may rely on in the worker image. A CI
group may rely only on the tools listed here. A tool that is not listed can be
present, for example as a dependency of a listed package, but nothing guarantees
it.

The list covers what [`provision.sh`](provision.sh) installs and what its
inventory probe requires. [Why the inventory check exists](#why-the-inventory-check-exists)
describes the probe. A job may also rely on the shell and core utilities of the
Debian 13 base, such as `bash` and the GNU core utilities, because no job runs
without them. The recipe neither installs nor checks them, so this list does not
name them one by one.

The list describes the recipe, not one built image. The recipe does not pin the
apt packages. [Build inputs](#build-inputs) records what one build resolved.

If this section and `provision.sh` disagree, `provision.sh` is right. A change
to an install step in `provision.sh` updates this section in the same change.

### Base recipe

Every number in the last column is a line of `provision.sh`. "Pin" marks the line
that sets the version.

| Tool | Installed as | Version pin | Source line |
|---|---|---|---|
| `uv`, `uvx` | pinned download | 0.13.7 | 138 (pin), 152-160 |
| `node`, `npm`, `npx` | pinned download; `npm` and `npx` come with the node release | node 24.22.1 | 140 (pin), 162-171 |
| `ruff` | package from the Python package index, installed with `uv tool install` | the `RUFF_VERSION` input; it is required and has no default and no checksum | 54-58 (pin), 180-183 |
| `promtool` (this binary only, not the Prometheus server) | pinned download | 3.16.0 | 144 (pin), 185-191 |
| `actionlint` (flat archive; runs `-version` probe as `runner`) | pinned download | 1.7.12 | 146 (pin), 193-203 |
| `zizmor` (flat archive; runs `--version` probe as `runner`) | pinned download | 1.33.1 | 148 (pin), 205-213 |
| `forgejo-runner` | pinned download | 13.2.1 | 142 (pin), 215-220 |
| `git`, `curl`, `rsync`, `unzip`, `xz` (`xz-utils`), `file`, `getfacl`/`setfacl` (`acl`), `jq`, `zsh`, `bats`, `shellcheck` | package (Debian apt) | not pinned | 66 |
| `/usr/bin/shfmt` with `--to-json -ln bash` | package (Debian apt); the build checks the AST of `:` as `runner` | not pinned | 66; see the inventory probe |
| `make`, `gcc`, `libc6-dev` (so that `gcc` can link) | package (Debian apt) | not pinned | 67; link check 267-275 |
| `podman` and the Quadlet generator `/usr/libexec/podman/quadlet` | package (Debian apt) | not pinned | 67; Quadlet check 260-266 |
| `/usr/sbin/nginx` (`nginx-light`, binary only; `nginx.service` disabled and masked) | package (Debian apt) | not pinned | 67, 78-79; nginx check 253-259 |
| `python3` and its `yaml` module (`python3-yaml`); no `pip` ([warm-image.md](../../../docs/warm-image.md#pip)) | package (Debian apt) | not pinned | 68 |
| `aws` (`awscli`), and `iptables` with `ip6tables` (package `iptables`); the bootstrap uses them as root | package (Debian apt) | not pinned | 68 |
| `postgres` and `initdb` in `/usr/lib/postgresql/*/bin/`, not on `PATH`; `psql`; no server runs (`postgresql.service` disabled and masked) | package (Debian apt); `psql` arrives as a dependency of `postgresql-17` | major version 17 in the package name, minor version not pinned | 69; checks 234-235, 244-252 |
| `Xvfb` (`xvfb`); not `xvfb-run`, which needs `xauth`, and the recipe installs no recommended package | package (Debian apt) | not pinned | 69 |
| `ca-certificates`, `zlib1g`, fonts (`fonts-*`, `xfonts-scalable`) and shared libraries (`lib*`) for a browser; no browser is installed | package (Debian apt) | not pinned | 66, 69-75 |
| `tar`, `flock`, `systemd-tmpfiles`, `dpkg-query` | Debian 13 base image; the recipe does not install them, and its probe fails the build when one is missing | not pinned | 234 |

### Optional warm layer

[`warm-cache.sh`](warm-cache.sh) installs no package and no tool. It creates the
cache directory `/var/lib/forgejo-runner/cache`. It runs the
consumer's warm commands as the `runner` account. The clean-up
then keeps only that directory in the runner home.

What the warm commands leave in the cache is consumer-defined, so this section
lists none of it. Warm-layer contents are not on the list above, so a job may not
rely on them. [`docs/warm-image.md`](../../../docs/warm-image.md) owns the layer.

### Qualify a heavy job

A passing run alone does not qualify a job: a job that does not find a tool can
skip the checks that need it and still pass
([contracts.md](../../../docs/contracts.md#worker-image-and-launch-template)). To qualify a heavy job:

1. Make the job fail when a tool it needs is absent, instead of skipping.
2. Run it on a burst worker, a worker that ci-burst launched from this image.
3. Check from its log that the intended checks ran, not only that it passed.

If the job needs a tool that is not listed, add the tool to
[`provision.sh`](provision.sh) and its row to the table in the same change, and
qualify the job again on the new image. The tool reaches workers only through a
new image and a new launch-template version ([Build](#build)).

## Deployment-specific provenance

The recipe was recovered on 2026-11-12 from the deployment's launch-template
version that built the 2026-11-10 worker image. The 2026-11-11 image is that
image plus `jq`, `podman`, `make`, `gcc` and `libc6-dev`; the two incremental
build scripts were not recorded. `provision.sh` reconstructs the full recipe,
including those additions. It does not reproduce the earlier image's warm CI
caches: a from-scratch build starts cold, which is slower but correct. The
recorded 2026-11-10 image carries ruff 0.17.3; the deployment moved to 0.17.4
afterwards.

That history explains the recorded pins; it is not a requirement on your
build. A different deployment may use another Debian revision, choose another
ruff release and publish another bootstrap, and the prerequisites above still
describe a complete build.

The [`../bootstrap.sh`](../bootstrap.sh) here, with the Forgejo URL and the labels filled in, is
the exact bytes that the template of the recorded deployment pins
([Worker bootstrap](../../../docs/runner-setup.md#worker-bootstrap)). A fork that
changes the token parameter is the operator's own artefact: validate it,
version it with the launch-template version that carries it, and keep it with
that deployment. This repository does not maintain a second copy.

The job-account permission and inventory-check notes below record failure modes
from the same deployment; they describe what a build must keep, not an input
value.

## Build inputs

Before `IMAGE_READY`, the recipe writes `/etc/ci-burst/build-inputs.txt` inside
the image. It records the Debian version and architecture, the executed
recipe's sha256, the ruff/uv/node/forgejo-runner/promtool/actionlint/zizmor
versions and the sha256 of the installed binaries (plus the declared download
checksum where the
recipe verifies one), the probe counts, and the full `dpkg-query -W` package
inventory. The apt layer is not pinned, so the file records what a particular
build resolved; it does not make a later build resolve the same set.

A build that cannot write the file exits non-zero and never prints
`IMAGE_READY`, so a ready builder is one whose inputs were recorded. The file
stays inside the image; the recipe sends it nowhere. Qualification remains
operator-run: [Build](#build) step 3 checks the toolchain on a launched worker,
and this file records what was installed, not that the check passed.

## Build

1. Choose the ruff release this image should carry and a Debian 13 arm64 base image
   with cloud-init, and build. The [runbook](../../../docs/warm-image.md#3-build-the-image)
   describes the credentials, the network options and the failure behaviour, which are
   the same for both recipes.

   ```sh
   RUFF_VERSION=0.17.4 uv run python deploy/runner/image/worker_image.py \
     --config <deployment.toml> --profile <your-profile> \
     build base --base-image <debian-image-id> \
     --instance-type <instance-type> --subnet-id <subnet-id> \
     --security-group-id <security-group-id> --volume-gib <size-gib>
   ```

   The recipe prints `STEP` markers and a `PROBE end have=N miss=M` line; any `MISS`
   fails the build. Its EXIT trap and 3600 s watchdog run `shutdown -h now`, which
   terminates the builder.
2. The command prints the number of a new launch-template version, a copy of the
   pinned version with only `ImageId` changed. Keep the production pin on the current
   version. The user data is unchanged: if you keep the recorded bootstrap,
   [`../bootstrap.sh`](../bootstrap.sh) is its source. A different bootstrap
   is your own fork; see § Deployment-specific provenance.
3. In an [isolated canary](../../../docs/warm-image.md#canary-and-cutover) of
   the new image, run the toolchain checks in the
   [pilot checklist](../../../docs/pilot-checklist.md#1-image-and-template) as
   `runner`. After the canary passes, move the pin with `worker_image.py promote`,
   which records the previous version for the rollback. Run the same checks on a worker launched after cutover and
   record both results. Repository CI does not qualify an image.

The image build is operator-owned. `provision.sh` does not register a runner,
read a secret, create an image or publish anything; IAM and network changes
remain operator actions.

## Warm-cache layer

[`warm-cache.sh`](warm-cache.sh) is optional. An operator who never runs it keeps
the cold image that `provision.sh` builds. It adds the package and tool caches a
consumer's jobs would download, as one more layer on a finished image;
[`docs/warm-image.md`](../../../docs/warm-image.md) owns its inputs, runbook and
examples, and this section only places it in the build flow above.

- **Same command.** `worker_image.py build warm` launches the builder with the same
  settings, waits for the same marker and makes the version the same way.
- **Different base.** The builder starts from the current worker image, not a
  fresh Debian instance, and the recipe needs no `RUFF_VERSION` or other pin.
  It runs consumer commands, so it never prints their output unframed; only the
  recipe prints `IMAGE_READY`.
- **One command.** [`refresh`](../../../docs/warm-image.md#refresh-in-one-command) builds,
  tests and promotes this layer when its inputs changed. The next item is for a
  promotion by hand.
- **Same rollout.** Follow [Build](#build) step 3. Canary the new image
  from a separate test launch template before changing the deployment pin.
  Do not launch the production template version for the canary.

## Job account permissions

`uv tool install` creates the tool environment with the build's `umask` (077 in
this recipe). The launcher is then present for root but not traversable by the
`runner` account, and a job's `shutil.which("ruff")` returns `None` while a
root inventory check reports the tool present. The recipe makes the installed
trees world-readable and executes the `ruff`/`uv`/`node` checks as `runner`.
It also requires `/usr/bin/shfmt` to emit a Bash AST for inert input when
started by that account. A missing or incompatible parser prevents `IMAGE_READY`.

## Attribution

The image ships no journal. A job's journald records stay on the worker and are
lost when it terminates, so a run visible only on burst capacity has no central
attribution record.

## Why the inventory check exists

A missing tool does not reliably fail a job. Depending on the workflow it either
fails, or skips the checks that needed it and exits green, so a green result can
validate less than it claims. The probe names the tools a heavy group executes,
the guard set the qualification tests consult, the PostgreSQL server binaries and
the Quadlet generator, and it repeats the `ruff`/`uv`/`node` checks as the
`runner` account because a root-only path is the failure mode a root probe
cannot see.

The invariant test that fails when a test's `shutil.which(...)` guard names a
tool the image does not install is a maintainer-owned `tests/` change. This
recipe makes the image's tool set explicit so that test has a source to compare
against.
