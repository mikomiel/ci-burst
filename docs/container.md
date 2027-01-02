# Running ci-burst in a container

This document is the operator contract for the `Dockerfile`, `.dockerignore`
and the systemd units in `deploy/`. It does not authorize a deployment, a
cloud account change or a pilot; [operations.md](operations.md) remains the
product contract and [SECURITY.md](../SECURITY.md) remains the security
boundary.

The image and units are source artifacts. CI builds the image from the
repository root on every push to `main` and every pull request to prove the
`Dockerfile` still builds, using the workflow's read-only token. That job
publishes nothing: no registry login, no push, no release and no deployment.
The only tag it creates is a local one inside the ephemeral runner, and a green
build is neither a release nor a deployment. Only the [release
workflow](../CONTRIBUTING.md#releases) publishes an image. A local build
downloads the base image and `boto3`, so it needs network access, as does the
CI build; neither needs a credential.

## What the image is

- One command per process, with `--config` pointing at the mounted TOML. See
  [Commands](operations.md#commands) for the commands the image can run.
- Non-root: the process runs as UID/GID 10001.
- No daemon, no published ports, no healthcheck. A run finishes with the
  controller's exit code: `0` completed decision, `2` refusal, including a
  provider error that the command does not turn into a decision, `1` failed
  launch, cleanup or prune decision, or unexpected error. A refusal is not proof
  that nothing changed. A cleanup pass that refused an owned resource
  (`cleanup_degraded`) is a cleanup failure and exits `1`. The exit code is the
  only completion signal.
- The units run it with a read-only root filesystem and a tmpfs for `/tmp`.
  Every durable write belongs in the mounted state directory, except the operator
  page, which has its own; the tmpfs covers transient files.
- Each unit names its container (`ci-burst-apply`, `ci-burst-reap`) and
  force-removes it in `ExecStopPost`. The image starts the CLI directly and the
  CLI has no signal handler, so without an init it would run as container PID 1
  and ignore SIGTERM; the units therefore pass `--init`, but a stopped or
  timed-out unit is still not by itself proof that the run ended.

The container is not a scheduler. Forgejo owns job assignment and results;
ci-burst launches up to the configured `controller.max_instances` Spot instances
per deployment ([configuration.md](configuration.md) has its range and default).

## Prerequisites

- Rootful podman with the `catatonit` init binary (the units run
  `podman run --init`) and systemd on both the scaler host and the cleanup
  host. The commands and units assume the default podman user namespace:
  container UID/GID 10001 is host UID/GID 10001.
- A named podman network, `ci-burst`, created with the MTU the host's path
  supports (see below). The units and the refresh smoke run on it; the default
  bridge is not used.
- A deployment TOML prepared from [configuration.md](configuration.md), including
  the `forgejo.qualification` decision. `fixtures-only` still blocks `apply`.
- A scaling identity and a separate cleanup identity, each provided as a
  read-only credentials directory. Never place credentials in the TOML.
- Outbound network access to the Forgejo server and the AWS endpoints. The
  container publishes no port and needs no inbound access.

### The container network

Create the network once on every host that runs a unit:

```sh
podman network create --opt mtu=1300 ci-burst
```

The MTU is why this network exists. A container bridge defaults to 1500 bytes,
and where the host's path cannot carry that, large TLS responses stall with no
error: the connection hangs instead of failing, and only the requests with small
responses come back. That asymmetry is the dangerous part — `plan` can look
healthy while `apply` times out against the provider and the Forgejo API, which
is what happened on the first live host before the network was named here.
Nothing clamps MSS on such a path, so the container's own limit has to match it.
`1300` is the value used in these examples. Measure the path on the host: use
the measured value when it is lower than 1500, and omit `--opt mtu` only when
the path carries the default 1500.

Do not work around it with `--network=host` for a controller unit: the units keep
their own network namespace, so the loopback warning below stays true and a
loopback address in the deployment TOML still names the container, not the
Forgejo server. The one legitimate exception is the cleanup host, where `reap`
talks only to AWS and the host's podman networking has no egress; that host
installs `deploy/ci-burst-reap-host-network.conf` and nothing else changes.

## Get the image

The units run the local tag `localhost/ci-burst:latest`. Give that tag to the
image of a release, with the version instead of `X.Y.Z`:

```sh
podman pull ghcr.io/mikomiel/ci-burst:X.Y.Z
podman tag ghcr.io/mikomiel/ci-burst:X.Y.Z localhost/ci-burst:latest
```

Versions up to 0.14.0 have no image. To verify that this repository built the
image, run:

```sh
gh attestation verify oci://ghcr.io/mikomiel/ci-burst:X.Y.Z --repo mikomiel/ci-burst
```

Or build it from a checkout of this repository. A host with the
[refresh timer](#keep-the-image-current) builds it on its own, and replaces
an image that you tagged by hand when `main` changes. Such a host can also
[run a release](#run-a-release-instead-of-main):

```sh
podman build --network=host --tag localhost/ci-burst:latest .
```

The build context is default-deny: only `pyproject.toml`, `uv.lock`,
`README.md`, `LICENSE` and `ci_burst/` enter it.
The build installs the CLI with the dependency versions of `uv.lock`. Nothing is
pushed.

Both hosts run the same local tag, so do this on each host.

## Prepare the host paths

The scaler host runs `apply`; a separate cleanup host runs `reap --apply`.
[scheduling.md](scheduling.md) requires cleanup outside the scaler's host
failure boundary, so the two installs are separate. Both hosts need the image
and the deployment TOML; only the scaler host needs the state directory, the
scaling credentials and the Forgejo token file; only the cleanup host needs the
cleanup credentials.

| Path | Host | Access in container | Purpose |
| --- | --- | --- | --- |
| `/etc/ci-burst/deployment.toml` | both | read-only file | deployment TOML |
| `/var/lib/ci-burst` | scaler | writable directory | SQLite ledger, `.lock`, rollback journal |
| `/var/lib/ci-burst-pause` | scaler | read-only directory | the operator pause file ([Pause and resume](#pause-and-resume)) |
| `/var/lib/ci-burst-page` | scaler, optional | writable directory | the operator page ([panel.md](panel.md)) |
| `/etc/ci-burst/aws-scaling` | scaler | read-only directory | scaling credentials, launch-capable profile |
| `/etc/ci-burst/aws-cleanup` | cleanup | read-only directory | cleanup credentials, describe/terminate only |
| `/etc/ci-burst/forgejo.token` | scaler | read-only file | Forgejo read token |
| `/etc/ci-burst/forgejo-registrations.token` | scaler, prune | read-only file | prune write token |

Prepare the scaler host:

```sh
install -d -o root -g root -m 0755 /etc/ci-burst
install -o root -g root -m 0644 deployment.toml /etc/ci-burst/deployment.toml
install -d -o 10001 -g 10001 -m 0700 /var/lib/ci-burst
install -d -o root -g root -m 0755 /var/lib/ci-burst-pause
install -o root -g 10001 -m 0640 forgejo.token /etc/ci-burst/forgejo.token
# When [registration_cleanup] is enabled:
install -o root -g 10001 -m 0640 forgejo-registrations.token /etc/ci-burst/forgejo-registrations.token
```

Prepare the independent cleanup host:

```sh
install -d -o root -g root -m 0755 /etc/ci-burst
install -o root -g root -m 0644 deployment.toml /etc/ci-burst/deployment.toml
```

`create-identity.sh` ([deployment.md](deployment.md#3-create-the-identities)) already
installed the credential directory and file on each host. Only when you made a key
another way, install it yourself, each on its own host:

```sh
# Scaler host
install -d -o root -g 10001 -m 0750 /etc/ci-burst/aws-scaling
install -o root -g 10001 -m 0640 scaling-credentials /etc/ci-burst/aws-scaling/credentials
# Cleanup host
install -d -o root -g 10001 -m 0750 /etc/ci-burst/aws-cleanup
install -o root -g 10001 -m 0640 cleanup-credentials /etc/ci-burst/aws-cleanup/credentials
```

The cleanup host needs no state directory, no scaling credentials and no token
file.

The AWS SDK reads `/etc/ci-burst/aws/credentials` and, if present,
`/etc/ci-burst/aws/config` inside the container. The mount target is
`/etc/ci-burst/aws`; each unit mounts only its own source directory.

The two credential installs take different source files on purpose. Each
destination is mounted into a different unit, so the scaling unit never sees
the cleanup file and the cleanup unit never sees the scaling file. Both files
must define the profile that `aws.profile` names, or `default` when that key is
unset: the mount selects the file, not the profile, and the shared TOML names
the same profile for both units. The scaling file holds the launch-capable
scaling identity. The cleanup file holds the cleanup identity, which keeps
`DescribeInstances` and `TerminateInstances` without launch permission. Never
copy the scaling file into the cleanup directory: cleanup would inherit launch
permission, and a broken scaling identity would take cleanup with it.

The image also sets `AWS_EC2_METADATA_DISABLED=true`, so a missing or unreadable
credentials file fails instead of falling back to a reachable instance role.
Override that variable only if you deliberately use an instance profile, which
is not the two mounted identities this shape expects.

Under rootless podman the mapping differs on both hosts. Add
`--userns=keep-id:uid=10001,gid=10001` to the run command so container UID/GID
10001 maps to your user, and make the files and directories each host uses
readable by that user instead of 10001.

### Deployment TOML for a container

Two values are specific to this shape:

```toml
[forgejo]
base_url = "https://forgejo.example.com"
token_file = "/etc/ci-burst/forgejo.token"

[state]
database = "/var/lib/ci-burst/state.sqlite3"
```

`[state] database` must be absolute and inside `/var/lib/ci-burst`. A relative
path resolves against the TOML file's directory, which is a read-only mount, so
the run would fail before reaching a decision. Keep the ledger, its `.lock` and
its rollback journal in that one directory.

`forgejo.base_url` must be the Forgejo server's routable HTTPS name. See the
loopback warning below.

### Forgejo token

The scaler host supplies the token as a read-only mounted file whose content is
just the token value:

```sh
install -o root -g 10001 -m 0640 forgejo.token /etc/ci-burst/forgejo.token
```

Set `token_file = "/etc/ci-burst/forgejo.token"` in `[forgejo]`; the unit mounts
the same path read-only inside the container
(`--volume /etc/ci-burst/forgejo.token:/etc/ci-burst/forgejo.token:ro`). The
loader refuses a link, a FIFO, a directory, a file above 4096 bytes or a file
with a world-access bit; `0600` and `0640` are accepted, and at most one
trailing newline is stripped. The token value is therefore not in the container
environment or process arguments, and `podman inspect` does not show it. The
legacy `token_env` route with an `--env-file` remains supported, but that value
is visible in `podman inspect`; keep its file mode `0600` and treat inspect
access on that host as token access. Do not put AWS keys in either token file;
cloud credentials are mounted files.

Upgrading an existing `token_env` + `--env-file` deployment: the shipped apply
and prune units mount token files and pass no env-file. Move the token into
`/etc/ci-burst/forgejo.token` (and the prune token into
`/etc/ci-burst/forgejo-registrations.token`) with mode `0640 root:10001`, and set
`forgejo.token_file` (and `registration_cleanup.token_file`) in the deployment
TOML. The image-refresh smoke also mounts the token file and does not supply the
old environment variable; an unmigrated host fails closed with
`FORGEJO_TOKEN_MISSING` until the TOML is updated.

### Proxy and custom CA

**Proxy.** Podman copies `HTTPS_PROXY` and `NO_PROXY` from its own environment into the
container, so a systemd drop-in with `Environment=` is enough. Both the forge client
and the AWS SDK use them. A proxy that changes AWS requests breaks their signature:
put `.amazonaws.com` in `NO_PROXY` for such a proxy.

**Custom CA.** The two clients read different variables, and each file replaces the
default roots of its client:

| Client | Variable |
| --- | --- |
| forge and notifications (Python standard library) | `SSL_CERT_FILE` or `SSL_CERT_DIR` |
| AWS SDK | `AWS_CA_BUNDLE` |

Podman does not copy these variables. Use a drop-in that clears and sets `ExecStart`,
with a read-only `--volume` for the file and one `--env` for each client that needs it:
`--env SSL_CERT_FILE=<path>`, `--env AWS_CA_BUNDLE=<path>`. For
[the image refresh](#keep-the-image-current), set `CI_BURST_CA_FILE` to the file
in the refresh service drop-in instead: the smoke run mounts it read-only at
`/etc/ci-burst/ca.crt` and passes both `SSL_CERT_FILE` and `AWS_CA_BUNDLE` with
that path. A configured file that is not a readable regular file fails the run
before it builds anything.

## Run one command manually

The scheduled units run the same shape with their fixed container name. Run
the `apply` invocation on the scaler host and the `reap` invocation on the
cleanup host. To run `apply` by hand as root:

```sh
podman run --rm --init --network ci-burst --name ci-burst-manual \
  --read-only \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m \
  --volume /etc/ci-burst/deployment.toml:/etc/ci-burst/deployment.toml:ro \
  --volume /var/lib/ci-burst:/var/lib/ci-burst:rw \
  --volume /var/lib/ci-burst-pause:/var/lib/ci-burst-pause:ro \
  --volume /etc/ci-burst/aws-scaling:/etc/ci-burst/aws:ro \
  --volume /etc/ci-burst/forgejo.token:/etc/ci-burst/forgejo.token:ro \
  localhost/ci-burst:latest apply --config /etc/ci-burst/deployment.toml
```

A run without the pause mount does not see a [pause](#pause-and-resume).

For `plan`, `explain` or `status`, replace `apply` with the command name and
keep the mounts. All three are observation paths: they open an existing ledger
read-only and never create or migrate it. `explain` reads what `plan` reads and
changes nothing. Run `plan` before the first `apply`; it performs no durable
write and no cloud mutation.

To request expiry termination by hand, use the cleanup identity and drop the
token and the state directory, which `reap` does not need:

```sh
podman run --rm --init --network ci-burst --name ci-burst-reap-manual \
  --read-only \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m \
  --volume /etc/ci-burst/deployment.toml:/etc/ci-burst/deployment.toml:ro \
  --volume /etc/ci-burst/aws-cleanup:/etc/ci-burst/aws:ro \
  localhost/ci-burst:latest reap --apply --config /etc/ci-burst/deployment.toml
```

Every run prints one JSON document with stable reason codes; `explain` prints
text unless `--json`. There is no daemon to restart: each run reads the TOML,
the credentials and the token file fresh.

A manual run is named `ci-burst-manual` (`ci-burst-reap-manual` for `reap`).
If it does not exit after `Ctrl-C`, remove it by name with
`podman rm --force ci-burst-manual`; a survivor blocks the next manual run and
can still be inside a provider call.

On a host with SELinux enforcing, add a relabel option to each bind mount. The
deployment TOML is mounted by the timer and by manual runs, so it can be in use
by two containers at the same time; give it the shared label:
`.../deployment.toml:ro,z`. Use the private label `:Z` only for a source one
unit uses alone, such as
`/var/lib/ci-burst:rw,Z` or `/etc/ci-burst/aws-scaling:ro,Z`. `:Z` relabels the
source to one container's private category and breaks any other container using
it at that moment, so do not mix `:z` and `:Z` on one source. Where relabeling
is not permitted, apply a `container_file_t` label to the paths once with
`chcon` instead.

## Scheduled operation with systemd

Install only the apply unit and timer on the scaler host:

```sh
# scaler host
podman network create --opt mtu=1300 ci-burst   # once, see "The container network"
install -m 0644 \
  deploy/ci-burst-apply.service deploy/ci-burst-apply.timer \
  /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now ci-burst-apply.timer
systemctl list-timers 'ci-burst-*'
```

The observation unit is optional and launches nothing. Where it runs, `apply`
reads its record in the shared state directory as a brake that can withhold a
launch after repeated futile launches; where it does not run, admission behaves
as before ([Futile launch hold](troubleshooting.md#futile-launch-hold)). It runs the same
image with no token file, writes its textfile into the state directory, and
publishes that file into the collector's directory from `ExecStartPost`:

```sh
# scaler host, optional
install -m 0644 \
  deploy/ci-burst-export.service deploy/ci-burst-export.timer \
  /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now ci-burst-export.timer
```

The container runs as uid 10001 while the collector's textfile directory is
root-owned, which is why publishing is a root step in the unit rather than a
container mount: the container writes
`/var/lib/ci-burst/export/ci-burst.prom`, and two `ExecStartPost` lines stage it
beside the collector's file and rename it into place. A rename inside one
directory is atomic, so a scrape sees either the previous sample set or the new
one. The first line uses the host's `python3` and publishes only a regular file of
at most 1 MiB. A missing or refused file fails the unit and leaves the previous
published file in place. Point both lines at your collector's directory if it is not
`/var/lib/prometheus/node-exporter`.

After a release changes this unit, the refresh run that promotes it logs
`units_drift` on a host that still has the old one, and `deployment-state.json`
lists the unit under `drift`. Repeat the `install` and `systemctl daemon-reload`
commands above; the next refresh run removes it from that list. The `install`
replaces your own edits of the unit, so keep a different collector directory in a
systemd drop-in that clears and sets `ExecStartPost`.

Install only the reap unit and timer on the independent cleanup host:

```sh
# independent cleanup host
podman network create --opt mtu=1300 ci-burst   # once, see "The container network"
install -m 0644 \
  deploy/ci-burst-reap.service deploy/ci-burst-reap.timer \
  /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now ci-burst-reap.timer
systemctl list-timers 'ci-burst-*'
```

The cleanup host must be outside the scaler's failure domain: a reboot, a
failed upgrade or a full disk on the scaler must not stop expiry termination.
[scheduling.md](scheduling.md) owns that rule. The reap unit needs no Forgejo
token and no state directory, so it keeps working when admission is stopped,
credentials for the scaler are broken, or the ledger is unavailable.

`ci-burst-apply.timer` starts one `apply` run 60 seconds after the previous run
finished; the effective period is the run duration plus about 60 seconds. The
timer never starts a second copy of the unit, and the ledger's writer lock would
refuse one anyway. Disabling the timer does not stop a run that is already
executing: stop the service and remove its named container before state is
inspected or moved. `systemctl is-active` describes the launcher only, never a
surviving container.

The apply unit's `TimeoutStartSec=300` is the outer bound. The controller's own
`controller.pass_deadline_seconds` (default 240) is shorter, so a pass that
reaches its own budget exits with `pass_deadline_exceeded` and
`phases_deferred` before systemd stops the unit at 300 seconds. The worker
lifetime (`aws.max_lifetime_seconds`, a required setting that `apply` accepts
only as `3600`) is the instance's lifetime, not this pass bound. The reap unit has its own `TimeoutStartSec` and timer, and
does not use the scaler's pass deadline.

`ci-burst-reap.timer` runs `reap --apply` five minutes after the previous run
finished, on the cleanup host.

Each run is recorded by systemd with its exit code. On the scaler host read:

```sh
journalctl -u ci-burst-apply.service -n 50
systemctl status ci-burst-apply.service
```

On the cleanup host read:

```sh
journalctl -u ci-burst-reap.service -n 50
systemctl status ci-burst-reap.service
```

A failed run does not stop the timers; the next scheduled run tries again. A
persistent refusal is a signal to read the JSON reason code and `status`, not
to raise the run frequency or remove the lock.

The cleanup host is monitored from the journal, because `reap` has no exporter,
textfile or healthcheck. The exit status says whether systemd saw the run
complete; the document says what that run established. The CLI pretty-prints
one JSON document over several lines, so asking for a single line (`-n 1`)
shows a fragment or an unrelated systemd line. Read a bounded time window
instead:

```sh
journalctl -u ci-burst-reap.service --since -10min -o cat
```

That window shows the recent runs' journal output; a run's document appears in
full because the CLI writes it when the run ends. Find it by its top-level
`decision`, then read the `cleanup` object in the same document for that run's
counts:

- `decision: planned` with exit `0` is a dry run.
- `decision: termination_requested` or `nothing_to_terminate` with exit `0`
  means the pass refused nothing; only the first sent a request. Read its `cleanup` block: `requested` is not `terminated`,
  `inventory_verified: true` with zero counts means one complete read returned
  no owned records, and neither is a zero AWS bill.
- `decision: cleanup_degraded`, exit `1`, means at least one owned instance was
  refused and is still unresolved; `refused_resources` names it. The graded
  counts stay in `cleanup`.
- `decision: cleanup_failed`, exit `1`, means the provider refused the
  termination call; `denied` counts the requested identifiers.

An absent or stale `ci-burst-reap` journal entry proves nothing by itself:
journald rotation, a down cleanup host and a timer that was never installed all
look the same. Alert on the scheduled run's absence or nonzero exit, never on a
missing or zero-count document.
[Sample alerts](observation.md#sample-alerts) has a condition for both.

## Keep the image current

The image is a local tag, so a merged controller change reaches a host only when
that host builds it. `ci-burst-refresh.timer` does that on the scaler host: one
run compares the deployed commit with `origin/main` and does nothing when they
match; otherwise it builds a candidate, smoke-tests it and only then promotes it.

Install it beside the apply unit, from a clone of this repository:

```sh
# scaler host
git clone https://github.com/mikomiel/ci-burst.git /opt/ci-burst-src
install -d -m 0700 /var/lib/ci-burst-image
install -m 0755 deploy/ci-burst-refresh.sh /usr/local/sbin/ci-burst-refresh
install -m 0755 deploy/ci-burst-state.py /usr/local/sbin/ci-burst-state
podman network create --opt mtu=1300 ci-burst   # once, see "The container network"
install -m 0644 \
  deploy/ci-burst-refresh.service deploy/ci-burst-refresh.timer \
  /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now ci-burst-refresh.timer
systemctl list-timers 'ci-burst-*'
```

The script defaults to `/opt/ci-burst-src`, `/var/lib/ci-burst-image`,
`/etc/ci-burst/deployment.toml`, `/etc/ci-burst/aws-scaling` and
`/etc/ci-burst/forgejo.token`; `CI_BURST_SOURCE`, `CI_BURST_IMAGE_STATE`,
`CI_BURST_CONFIG`, `CI_BURST_AWS_DIR` and `CI_BURST_TOKEN_FILE` override them
(`CI_BURST_TOKEN_ENV` is accepted as a compatibility alias).
`CI_BURST_SMOKE_COMMAND` (default `plan`), `CI_BURST_SMOKE_NETWORK` (default
`ci-burst`) and `CI_BURST_UNITS` adapt the smoke and the drift list to a host
whose role is cleanup-only. `CI_BURST_CA_FILE`, when set, mounts one CA file
read-only at `/etc/ci-burst/ca.crt` and passes it to the smoke as both
`SSL_CERT_FILE` and `AWS_CA_BUNDLE` ([Proxy and custom CA](#proxy-and-custom-ca)).

`ci-burst-refresh.service` runs `ci-burst-state` as its `ExecStopPost`, so every
attempt writes `/var/lib/ci-burst-image/deployment-state.json`: the deployed and
channel commits, the image ID, the last success, and any unit drift against the
deployed commit. The document declares `schema: deployment-state.v1` and is
written for any external metrics collector; no credential, host address or
private path is included.

To freeze the serving image without stopping observation, write
`/var/lib/ci-burst-image/hold` with a short reason. The next refresh still
fetches the channel ref but skips the build and promotion, and the state document
reports `pinned` with the distance behind. The installed unit sets the logical
`CI_BURST_TARGET` (`controller`; the cleanup drop-in sets `reaper`), so the
document never carries a hostname. The channel observation is a separate
`source-sha` marker written only after a successful fetch; until it exists the
document reports unknown source freshness rather than inferring one from
`FETCH_HEAD`.

To roll back, follow the "Rollback" procedure below: it disables the timer and
stops the service under the refresh lock before retagging, so an in-flight run
cannot promote over the rollback. Write the hold before restarting the timer.
Removing the hold later rebuilds the channel image because the serving revision
label no longer matches the channel, rather than silently reporting the old
`deployed-sha` as current. A host with a
[pinned release](#run-a-release-instead-of-main) gets that release again.

### Run a release instead of main

To run a published release and not the current `main`, write its version and the
digest of its image to `/var/lib/ci-burst-image/release`:

```sh
version=X.Y.Z
podman pull ghcr.io/mikomiel/ci-burst:$version
digest=$(podman image inspect --format '{{.Digest}}' ghcr.io/mikomiel/ci-burst:$version)
echo "$version@$digest" > /var/lib/ci-burst-image/release
systemctl start ci-burst-refresh.service
podman rmi ghcr.io/mikomiel/ci-burst:$version   # this name would keep the image on disk
```

That digest is for the architecture of this host. The digest of the image index
in the registry also works, and is the same for every architecture.

The refresh then fetches the tag `vX.Y.Z` and pulls the image by that digest. It
refuses an image whose revision label is not the commit of the tag. The smoke
run, the rollback handle, the unit drift report and the retention are the same
as for a build. The build record has the inputs of the image too, but its podman
version and time are those of the pull on this host. The state document reports
`mode: pinned` and `channel: release`.

The version changes only when you change the file. To go back to an earlier
release, write that release to the file. To follow `main` again, delete the file.
A file that does not hold one `X.Y.Z@sha256:<digest>` line fails the run: the
refresh never builds `main` instead. A hold also stops a pinned release.

### The refresh on a cleanup-only host

A cleanup-only host runs the same unit and script with a drop-in, because its
scheduled operation is `reap` rather than `apply`:

```sh
# cleanup host
git clone https://github.com/mikomiel/ci-burst.git /opt/ci-burst-src
install -d -m 0700 /var/lib/ci-burst-image
install -m 0755 deploy/ci-burst-refresh.sh /usr/local/sbin/ci-burst-refresh
install -m 0755 deploy/ci-burst-state.py /usr/local/sbin/ci-burst-state
install -m 0644 \
  deploy/ci-burst-refresh.service deploy/ci-burst-refresh.timer \
  /etc/systemd/system/
install -d -m 0755 /etc/systemd/system/ci-burst-refresh.service.d
install -m 0644 deploy/ci-burst-refresh-cleanup.conf \
  /etc/systemd/system/ci-burst-refresh.service.d/cleanup.conf
systemctl daemon-reload
systemctl enable --now ci-burst-refresh.timer
systemctl list-timers 'ci-burst-*'
```

If the host cannot use podman's named network, install
`deploy/ci-burst-reap-host-network.conf` beside the reap unit at the same time and
keep `CI_BURST_SMOKE_NETWORK=host` in the refresh drop-in; see the networking
paragraph below. Without that drop-in, remove the line so the smoke uses the
shipped unit's network.

The cleanup drop-in also sets `CI_BURST_TARGET=reaper` and its own
`CI_BURST_UNITS` list; do not install it on the controller.

The drop-in is what makes the same unit safe on both hosts: the smoke runs
`reap` without `--apply` (it reads this host's configuration, reaches the cleanup
identity and selects expired instances without requesting their termination — a
dry run may list them), the cleanup credentials mount where the scaling
credentials mount on the controller host, the Forgejo token file path is emptied
so no token mount is passed, and the drift report compares that host's own units. The
accepted decision there is `planned`; `wait` or `would_launch` would mean the
smoke ran the wrong command and is refused.

**The smoke network must match the installed reap unit.** A host that keeps the
shipped `ci-burst-reap.service` keeps the script's default (`ci-burst`) and must
not carry the `CI_BURST_SMOKE_NETWORK=host` line. A host whose podman networking
has no egress installs `deploy/ci-burst-reap-host-network.conf`, which moves the
scheduled unit to host networking; the same host sets `host` for the smoke. A
mismatch promotes an image the scheduled unit cannot run, which is the failure
this gate exists to catch.

What a promotion does and does not do:

- it retags `localhost/ci-burst:latest`, which the scheduled units resolve on
  every run, plus an immutable `localhost/ci-burst:sha-<12>`. No run needs a
  restart, and a container already running keeps the layer it started with;
- before `latest` moves, it tags whatever `latest` pointed at as
  `localhost/ci-burst:previous`. That is the rollback handle for the first
  refresh too, when the serving image is a hand-built one with no `sha-<12>` tag
  of its own;
- when the serving image is proven, it keeps only the images that `latest` and
  `previous` name, with the `sha-<12>` tags of those images. It removes each other
  `sha-<12>` tag and then prunes the dangling images of this product. An image is
  about 150 MB. This step runs after a promotion and on a run that finds the wanted
  build already serving, so the next such run tries a refused prune again. If the run cannot read
  the images, it removes nothing. A refusal does not change the exit status. It
  logs `retention_failed: <reason>` at warning level in the journal of the refresh
  unit. Nothing alerts on that line;
- it records the deployed commit in `/var/lib/ci-burst-image/deployed-sha`, and
  writes an authoritative build record after the smoke passes and before
  `latest` moves, at
  `/var/lib/ci-burst-image/builds/images/<image-id>.json` (the image ID without
  its `sha256:` prefix): the build inputs it resolved — the `Dockerfile` sha256
  and its `FROM` line, the base-image digest, the built image ID and the Python
  distribution set read from the candidate with `--network=none` — plus an
  attestation list with the source and tree SHA, the podman version and a UTC
  timestamp of the build; the JSON carries `schema: ci-burst.build-inputs.v2`. A
  source-keyed reference, `/var/lib/ci-burst-image/builds/sha-<12>.json`, names
  the record that source currently builds; it carries
  `schema: ci-burst.build-inputs-ref.v1` with the source SHA, the image ID and
  the record path, and never the inputs themselves. The run logs
  `build_inputs: <record>` for a new record, `build_inputs_kept: <record>` when
  the image already has one, and `build_inputs_ref: <reference>`. A record or
  reference that cannot be written fails the run before promotion, so an image
  that serves is an image whose inputs were recorded;
- it **reports** unit drift instead of installing it: the repository's
  `deploy/` units are compared with the installed ones, and a difference logs
  `units_drift: <names>` (or `units_current`). Installing a changed unit stays
  the manual `install` step in § "Scheduled operation with systemd", because
  installing scheduler units unattended needs atomic generations, rollback
  pairing and admission control — a transaction whose failure modes cost more
  than the rare manual step it would remove. The report exists so the
  difference never grows silently. `CI_BURST_UNITS` narrows the comparison to the
  units a host actually runs, so a cleanup-only host does not report the
  controller's units as missing on every run;
- the smoke proves the role the host actually runs: `plan` on a controller host,
  `reap` without `--apply` on a cleanup-only host. A candidate that cannot read
  this host's configuration or reach this host's own identity never becomes
  `latest`, which is what stops a stale image from silently disabling expiry
  cleanup after a configuration change;
- it publishes nothing: no registry, no git tag, no release, no announcement. A
  merge deploys the controller; [CONTRIBUTING.md](../CONTRIBUTING.md) § Releases
  owns the release boundary, and a merge is still neither a release nor a
  deployment of a released artifact;
- the build context is a tar archive of the fetched commit, not the working
  tree, so an edited or untracked file in the clone can never enter the image
  under a clean commit's name. The clone is only a fetch cache and is never
  reset, cleaned or checked out;
- the build runs with host networking (`podman build --network=host`). The base
  image and the package install are large transfers too, and a bridge whose MTU
  is above the host's path MTU stalls them the same way it stalls the
  controller's own responses. The smoke run uses the same network as the
  scheduled unit on that host — the named `ci-burst` network by default, or host
  networking where the reap unit needs the versioned override — so the gate
  exercises exactly the networking that unit uses;
- a fetch, archive, build or smoke failure keeps the previous image in place and
  logs one line with a reason code (`release_invalid`, `fetch_failed`,
  `archive_failed`, `unpack_failed`, `build_failed`, `pull_failed`,
  `release_mismatch`, `build_inputs_failed`, `smoke_failed`,
  `tag_failed`, `inspect_failed`, `exists_failed`, `previous_tag_failed`,
  `promote_failed`, plus the informational `units_drift`,
  `units_not_installed`, `units_current` and `build_inputs_kept`) in
  `journalctl -u ci-burst-refresh.service`. Only a confirmed absent
  `localhost/ci-burst:latest` (podman's "absent" status) may skip the rollback
  handle; a failed inspection or a storage error fails the run instead. Every exit, also on `TERM`, removes the `candidate` name, so a failed
  run leaves no dangling candidate image, and an image that another tag names
  stays. The next run builds that image again and reuses only the layers that a
  tagged image still holds;
- the smoke run is one execution of the command this host's scheduled unit runs,
  from the candidate, against this host's own configuration and its own
  credentials: `plan` on a controller host (it writes nothing and launches
  nothing), `reap` without `--apply` on a cleanup-only host (it selects expired
  instances but requests no termination). It must **complete with a decision from
  the accepted set for that command** — `wait` or `would_launch` for `plan`,
  `planned` for `reap` — because a refusal document means the candidate cannot
  read this host's configuration, which is exactly what the next scheduled run
  would hit. A new decision is rejected until the script's accepted set is
  extended deliberately. The document is validated with the host's `python3`, which the
  lifecycle test below already requires. One transient failure retries the run
  once after 20 seconds (`CI_BURST_SMOKE_RETRY_SECONDS`), because an unreachable
  Forgejo or AWS is not evidence about the image; a second failure keeps the
  previous image.

### Source identity and image identity

Three identities describe a deployment, and none substitutes for another:

- the **release version** — the source history recorded in `CHANGELOG.md`
  and named by the immutable lightweight release tag;
- the **deployed source SHA** — `/var/lib/ci-burst-image/deployed-sha` and the
  `localhost/ci-burst:sha-<12>` tag. It identifies the source commit the build
  context came from;
- the **image identity** — the image ID that `podman image inspect` reports and
  the authoritative build record under `builds/images/`. It identifies the
  bytes that serve.

An unchanged source SHA can still build different bytes. The base is pinned by
index digest and `uv.lock` pins the dependencies, but file times differ and the
build tools can resolve to other versions. The build record captures the packages
that the candidate holds, so an image can be traced to its inputs. That is recording, not
reproducibility: a rebuild of the same source is expected to produce a new
record, and it may produce a different image ID. If the rebuild resolves
exactly the same image, the record is kept as it is — including its original
timestamps — and only the source-keyed reference moves.

A base-image digest bump or a dependency change is therefore a reviewed input
change in a pull request. It is not a relabel of an unchanged source SHA onto
new bytes; the `sha-<12>` tag always means "built from this commit", never
"built from these inputs". Rollback retags an image that already exists, so it
restores the bytes that tag names without changing the recorded inputs.

The image-keyed record is authoritative and is written once. One image ID
belongs to one source commit: every build carries its commit in the
`org.opencontainers.image.revision` label, and the label is part of the image
configuration that the ID is computed from.

Records are retained, not replaced, and nothing prunes them automatically. Each
record is a few kilobytes of JSON, so the accumulation cost is one file per
image ID; the pruning cost is operator time, because a deleted record cannot be
reconstructed from the image. They are pruned manually: keep the record for the
image IDs that `latest` and `previous` name. The source-keyed reference is safe
to overwrite: it is a pointer, and after a failed promotion it can name a
candidate that never served, which is why the serving image is identified by
`podman image inspect` rather than by the reference.

Rollback retags a previous image, and it must not race a refresh: the timer only
schedules, and a run that started before the operator acted would move `latest`
again. Disable and stop the timer first, then the service, then retag under the
script's own lock.

```sh
systemctl disable --now ci-burst-refresh.timer   # no new runs, from here on
systemctl stop ci-burst-refresh.service          # waits for a run in progress
flock /var/lib/ci-burst-image/refresh.lock sh -c \
  'podman tag localhost/ci-burst:previous localhost/ci-burst:latest &&
   printf "%s\n" "rollback: <reason>" > /var/lib/ci-burst-image/hold'
systemctl enable --now ci-burst-refresh.timer   # honors the hold; no promotion
```

`previous` is whatever `latest` pointed at before the last promotion, including
the hand-built image a fresh install starts with. The refresh keeps no older build.
To go back further, [pin an earlier release](#run-a-release-instead-of-main) and
remove the `hold` file, which also stops a pinned release. The refresh pulls the
image of that release by digest.

A rollback to `previous` restores bytes that this tag already names; it does not
rebuild, so it cannot change the recorded inputs. The record for the bytes that
serve is the one keyed by the image ID that
`podman image inspect localhost/ci-burst:latest` reports, under
`builds/images/`; the source-keyed `builds/sha-<12>.json` only points at it.
If that image-keyed record is absent (an image built by hand before this record
did), treat the source SHA as unknown provenance for those bytes rather than
assuming it describes them.

`systemctl is-active ci-burst-refresh.service` reports the launcher, not a
build: a promotion that already finished has already moved `latest`, so roll
back after it, not against it.

The script is installed by hand from the checkout, so a change to the script
needs that install step repeated; a change to the controller does not. The
cleanup host runs the same unit with the drop-in above, so it keeps the image
current without a human copying one across. Its smoke is its own: a candidate
that cannot read that host's configuration or reach the cleanup identity is never
promoted there, even when the controller host promoted it.

### Verify the container cleanup

The lifecycle test is opt-in; run it on the scaler host. It needs root,
podman, systemd and a local `localhost/ci-burst:latest` image:

```sh
CI_BURST_RUN_CONTAINER_TESTS=1 \
  python3 -m unittest discover -s tests -p 'test_container_lifecycle.py' -v
```

It stops an activating unit, lets `TimeoutStartSec` expire, and requires the
named container to be gone and the name to be reusable. It is skipped in the
credential-free CI job, which has no such host.

## Loopback is not the Forgejo server

Inside the container, `localhost` and `127.0.0.1` name the container itself.
The units publish no port and use the named `ci-burst` network, so
`https://localhost` in `forgejo.base_url` makes the controller call itself and
fail. It does not reach the Forgejo server on the host, even when both run on
the same machine.

Use the server's routable HTTPS name, one that resolves from the container and
matches the certificate the server presents, for example
`https://forgejo.example.com`. Do not work around this with a published port,
host networking or a copied certificate: the configuration refuses a non-HTTPS
URL, and HTTPS verifies the certificate against that name.

## The state directory is not a file to copy

The SQLite ledger is one database file plus its `.lock` and its rollback
journal, and those must stay together in the mounted state directory. One
deployment, one controller (scaler) host and one ledger copy is the supported
topology.

- Do not copy `state.sqlite3`, or the directory, to run a second controller.
  A copied file is a second ledger with its own cost commitment: each copy can
  admit an instance the other cannot see.
- Do not mount the directory into two containers that may run `apply`. The
  writer lock is a file lock on one host, not a distributed lock, and the
  commitment budget is local.
- A writable run upgrades a version-1, version-2, version-3 or version-4
  ledger to schema 5 once, while holding the writer lock. Each upgrade takes
  one copy of the file, checks the copy's size, then migrates in one
  transaction, so no file takes two copies or two commits: a version-1, -2 or
  -3 file is copied to `state.sqlite3.pre-v4.<epoch>` and lands on schema 5
  directly, and a version-4 file is copied to `state.sqlite3.pre-v5.<epoch>`
  and gains one column. If the copy fails the upgrade refuses before its first
  schema write, and a failed transaction rolls back whole, so a failed upgrade
  leaves the file, byte for byte, readable by the release that wrote it. A
  version-1 or version-2 file first gets the schema-3 columns
  `admitted_incidental_per_hour_micros`, `admitted_buffer_micros` and
  `admitted_inputs_backfilled`, an integer that defaults to `0`. Terminal
  operations keep their stored settled cost, a zero marker and no admitted cost
  inputs; nonterminal operations record the configured incidental rate and
  non-compute buffer as a best-effort backfill, because the inputs their
  admission actually used are not recoverable from an earlier file, and are
  marked `admitted_inputs_backfilled = 1`. The mark keeps such a row's stored
  reservation as its commitment floor and is never inferred from the current
  configuration. An upgrade from version 1, 2 or 3 also creates the
  `fleet_observations` table; a version-3 file has no rows to backfill. Every
  upgrade adds the nullable `operations.admitted_lifetime_seconds` column, which records the
  `aws.max_lifetime_seconds` an intent was admitted under, and backfills
  nothing: every existing row keeps `NULL`, so an unresolved intent from an
  earlier schema is refused with `unresolved_intent_lifetime_mismatch` until an
  operator resolves it. Drain before the upgrade: stop admission as in rollback
  step 1, run `status`, and replace the image only when `state.operations` lists
  no operation in state `intent` or `uncertain`; a refused legacy intent stops
  launches until it can be closed. A host whose `ci-burst-refresh.timer`
  follows `origin/main` replaces the image by itself within minutes of a merge,
  so on such a host either drain before the change that brings schema 5 is
  merged, with admission stopped from the final check until the new image is
  promoted, or hold refresh before the merge as the rollback does:
  `systemctl disable --now ci-burst-refresh.timer`, so a reboot does not arm
  it again, then `systemctl stop ci-burst-refresh.service`, which also cancels
  a start that is queued, and confirm the service is inactive. Verify the
  drain, keep admission stopped from that check until the new image is
  promoted, and only then `systemctl enable --now ci-burst-refresh.timer`.
  Keep cleanup running either way. If one is found after the upgrade, keep
  admission stopped, keep cleanup running, do not delete or edit the row, and
  [close it](troubleshooting.md#close-an-unresolved-launch). `plan`, `status` and `export` accept versions 1
  through 5 and never create or migrate the file, so they keep reading an
  earlier schema until the first writable run. The previous release refuses a
  schema it does not know, so rolling the image back after an upgrade needs
  the matching copy: `.pre-v5.` returns the schema-4 file, and `.pre-v4.`
  returns the schema-1, -2 or -3 file as it was found. A
  copy holds nothing written after it. The `apply` pass that performs the
  upgrade counts: it goes on to reconcile and can commit and send a launch in
  the same pass. Restore a copy only while admission is stopped and the
  evidence shows that no `apply`, the upgrading pass included, wrote an
  operation or called the provider after the copy, so `state.operations` still
  lists exactly the rows the copy holds. Once an `apply` has admitted or
  settled an operation, the copy would drop that launch and its spend: keep
  admission stopped, keep the current ledger and the upgraded image, and
  escalate instead of rolling back. The version-1 upgrade also changes the
  operator-visible budget shape: the JSON `budget` block reports `spend`,
  `committed` and `remaining` instead of `consumed`, and
  `ci_burst_ledger_consumed_micros` is replaced by `ci_burst_spend_micros` plus
  commitment, allowance and remaining gauges. A consumer that reads the old key
  or series must be updated with the upgrade.
- `reap` never needs this directory, which is why cleanup keeps working when
  the ledger is unavailable.
- To migrate hosts, stop admission as in rollback step 1, including the
  container, and confirm `podman ps -a --filter name=ci-burst-apply` lists
  nothing before moving the whole directory instead of copying it. A process
  that still holds the ledger can keep writing to it while it is moved. Start
  admission only on the new host.

## Pause and resume

A pause stops every launch request until a time that you give, at most 7 days
ahead. Then it ends by itself. Install the program on the scaler host, after the
current `apply` unit and, where you use them, the `export` and `page` units:

```sh
# scaler host
install -m 0755 deploy/ci-burst-pause.py /usr/local/sbin/ci-burst-pause
```

Run `pause` and `resume` as root on the scaler host: rootful podman keeps its
images in root's store, so another user's podman does not see the image.

```sh
ci-burst-pause pause --reason 'router maintenance' --until 2027-01-05T18:00:00+01:00
ci-burst-pause resume
```

`--until` needs `Z` or a numeric offset. The reason is 1 to 200 printable
characters. It is published on the operator page and in the metrics, so do not
put a secret in it. A second `pause` replaces the reason and the end. A refusal
exits 2 and changes nothing.

`pause` refuses when `ci-burst-apply.service` does not mount the directory or the
image does not have the label `ci-burst.pause-file=1`. It warns when the
`export` or `page` unit lacks the mount.

A pause does not stop:

- a launch request that a pass in progress has already sent; `pause` says whether
  a pass is in progress, and does not wait for it or stop it;
- workers that run;
- reconciliation, expiry, `reap`, `prune-registrations` and `export`;
- the time limits of an unresolved launch intent
  ([Close an unresolved launch](troubleshooting.md#close-an-unresolved-launch)).

`pause` checks only the image and the unit of that moment. A later image
rollback to a version without the label does not read the file, and neither does
a manual `apply` without the mount. Do not rely on a pause after such a
rollback: use step 1 of [Rollback](#rollback). Rollback stays the emergency stop.

On a host with SELinux enforcing, the mount needs the shared label `ro,z`, in a
systemd drop-in that clears and sets `ExecStart`.

## Rollback

The product rollback order is in
[scheduling.md](scheduling.md#scheduler-cleanup-and-rollback). With the units
installed it becomes:

1. Stop admission completely, including the run already in progress.
   Disabling the timer stops future triggers only; a run that is executing can
   still reach the provider, and it can outlive its launcher:

   ```sh
   systemctl disable --now ci-burst-apply.timer
   systemctl stop ci-burst-apply.service
   systemctl is-active ci-burst-apply.service          # launcher state only
   podman rm --force --ignore --time 5 ci-burst-apply  # explicit, idempotent
   podman ps -a --filter name=ci-burst-apply           # must list nothing
   ```

   `inactive` or `failed` describes the launcher, not the container. The CLI
   has no signal handler and would be container PID 1 without an init, so a
   container can outlive a stopped or timed-out unit. The unit passes `--init`
   and also runs the same `podman rm` in `ExecStopPost`, so the explicit command
   is normally a no-op; keep it for a failed cleanup, a manual run, or a systemd
   crash. A container removed here may already have sent a launch request;
   reconcile it in step 4.

2. Keep `ci-burst-reap.timer` enabled and running on the cleanup host.
   Stopping cleanup is not part of rollback; expiry termination is the path
   that removes expired instances while admission is off.
3. Inspect what remains with a manual `status` run using the apply mounts, then
   the ledger if needed: `state`, `slot` and `cloud` in the JSON.
4. Reconcile a launch request that may already have been sent. `apply` commits
   its intent before the provider call, so a run stopped mid-request leaves an
   unresolved operation, not a lost one. If `state.operations` shows an intent
   or an `uncertain` operation, or `cloud.instances` lists an owned instance:
   do not launch a replacement, do not delete the intent and do not start
   `apply` again. `reap --apply` terminates the instance once its expiry tag
   has passed, so keep cleanup running and confirm the terminal state with
   `status`. [Close](troubleshooting.md#close-an-unresolved-launch) an intent that
   left no instance. Removing an owned instance before its expiry needs an operator
   action with the cleanup identity; the product has no ad-hoc terminate
   command. Terminate only resources the evidence proves are owned.
5. Revert the source change through a reviewed pull request. Do not rewrite
   published history.

The image pin is not part of this order. A routine rollback of a worker image moves
the pin back with `promote <previous-version> --rollback`
([warm-image.md](warm-image.md#canary-and-cutover)). When the old image must not run
again, treat it as an incident: a recorded launch intent can still retry on it, so
stop admission as above as well.

### Retiring the cleanup host

Do not remove the last cleanup scheduler on the strength of one manual
`reap --apply` run. `reap` terminates only instances whose expiry tag has
already passed, so that run can succeed without terminating an instance that is
still inside its lifetime. Retiring the host then leaves the instance without
recurring expiry enforcement, for example when its bootstrap failed and it
cannot shut itself down.

Before the cleanup host is retired, do one of these:

- install `ci-burst-reap.service` and `ci-burst-reap.timer` on the replacement
  host, start them, and verify the timer fires and a run succeeds there before
  stopping the old host's timer; or
- resolve every outstanding launch request and confirm with `status` that every
  owned instance is `terminated` (or has aged out of the provider's retained
  visibility) and no operation is unresolved, then remove the last scheduler.

Removing the last cleanup scheduler is safe only when no owned instance can
outlive it. A manual `reap --apply` run does not replace the recurring schedule.

## Not included

- A daemon, published ports, a healthcheck, or readiness probing. One run, one
  exit code.
- Signal-driven shutdown as the cleanup guarantee. The units force-remove their
  named container; `--init` only makes a stop quicker.
- Ledger replication, coordinated failover or a distributed lock.
- Forgejo TLS termination or reverse-proxy configuration. The container only
  needs a name it can resolve and a certificate it can verify.
