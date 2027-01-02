#!/bin/sh
# Deploy the current ci-burst main, or one pinned release, to this host as the
# ci-burst image.
#
# A host with $STATE/release runs the published image that the file names, as
# `X.Y.Z@sha256:<digest>`. The tag vX.Y.Z is then the source, and a pull by that
# digest replaces the build. Every other step is the same.
#
# One run compares the deployed commit with that source and promotes nothing
# when they match. Otherwise it builds the image from a tar archive of exactly
# that commit (never from the working tree, so an edited checkout cannot be
# deployed under a clean commit's name), smoke-tests the candidate, and only
# then moves the tag the scheduled units resolve.
#
# A run that has proven the serving image is the promoted one also removes the
# older images, at about 150 MB each. Only the images of latest and previous
# stay; see the retention step below.
#
# The smoke run is one execution from the candidate against this host's own
# configuration and its own credentials, and it must complete with a decision
# rather than refuse. Which command it runs depends on the host's role:
#   * a controller host runs `plan` (observation only: writes nothing, allocates
#     nothing, launches nothing) with the scaling credentials;
#   * a cleanup-only host runs `reap` without `--apply` (inventory and expiry
#     selection, never a termination) with the cleanup credentials and no
#     Forgejo token.
# The distinction matters because a reaper whose image cannot read this host's
# configuration keeps a green timer while expiry cleanup has stopped, which is
# precisely the failure this smoke exists to catch.
#
# The way back is localhost/ci-burst:previous: whatever `latest` pointed at before
# this promotion, including the hand-built image a fresh install starts with. It
# is written before the serving tag moves, so a failure never leaves the host
# with no working image and no way back. localhost/ci-burst:sha-<12> names the
# commit of a build.
#
# No credential is stored by or passed to this script: the clone is a public
# HTTPS clone and the published image is public. Host python3 is required to
# validate the smoke document, as it already is for the documented lifecycle
# test in docs/container.md.
#
# Installed from the checkout:
#   install -m 0755 deploy/ci-burst-refresh.sh /usr/local/sbin/ci-burst-refresh
set -eu

SOURCE=${CI_BURST_SOURCE:-/opt/ci-burst-src}
STATE=${CI_BURST_IMAGE_STATE:-/var/lib/ci-burst-image}
CONFIG=${CI_BURST_CONFIG:-/etc/ci-burst/deployment.toml}
AWS_CREDENTIALS=${CI_BURST_AWS_DIR:-/etc/ci-burst/aws-scaling}
# No colon: an explicitly empty value must stay empty, because a cleanup-only
# host opts out of the token file rather than falling back to one it may
# have inherited from an earlier role. CI_BURST_TOKEN_ENV is accepted for an
# existing deployment drop-in; the default is the mounted token file path.
TOKEN_FILE=${CI_BURST_TOKEN_FILE-/etc/ci-burst/forgejo.token}
if [ "${CI_BURST_TOKEN_FILE+x}" != "x" ] && [ "${CI_BURST_TOKEN_ENV+x}" = "x" ]; then
    TOKEN_FILE=$CI_BURST_TOKEN_ENV
fi
IMAGE=localhost/ci-burst
RELEASE_IMAGE=ghcr.io/mikomiel/ci-burst
SMOKE_RETRY_SECONDS=${CI_BURST_SMOKE_RETRY_SECONDS:-20}
SMOKE_COMMAND=${CI_BURST_SMOKE_COMMAND:-plan}
SMOKE_NETWORK=${CI_BURST_SMOKE_NETWORK:-ci-burst}
# One CA file for both clients of the smoke run, mounted read-only. Empty keeps
# the default roots of the image.
CA_FILE=${CI_BURST_CA_FILE:-}
UNIT_DIR=${CI_BURST_UNIT_DIR:-/etc/systemd/system}

# The units this deployment installs by hand. They are compared, never written:
# installing scheduler units unattended needs atomic generations and admission
# control that are disproportionate to how rarely a unit changes. A host with a
# different role overrides the list, so its drift report describes that host
# instead of reporting the other role's units as missing.
UNITS=${CI_BURST_UNITS:-"ci-burst-apply.service ci-burst-apply.timer ci-burst-refresh.service ci-burst-refresh.timer ci-burst-export.service ci-burst-export.timer ci-burst-prune.service ci-burst-prune.timer"}

log() { printf 'ci-burst-refresh: %s\n' "$*"; }
# A retention refusal is worth flagging in the unit's journal: stdout lands at
# info level, so a warning-priority entry is written as well when logger exists.
# Nothing in this script alerts on it; that stays a separate decision because
# the worker-event stream is still unproven (HB-3339).
warn() {
    printf 'ci-burst-refresh: %s\n' "$*" >&2
    if command -v logger >/dev/null 2>&1; then
        logger -t ci-burst-refresh -p user.warning -- "$*" 2>/dev/null || true
    fi
}

# The standard revision label every build carries, and a label of this
# deployment's own. Retention prunes on the second: the first is a convention
# many products follow, so it cannot establish that an image is ours.
REVISION_LABEL=org.opencontainers.image.revision
OWNERSHIP_LABEL=org.ci-burst.build
# A published image has no build label of this host. Its source label names this
# product, so retention prunes a replaced release by that label.
SOURCE_LABEL=org.opencontainers.image.source=https://github.com/mikomiel/ci-burst

# podman renders `.Id` with and without the `sha256:` prefix depending on the
# engine build, so normalise it once, before it becomes a path component, a
# record field or a comparison. A full digest gains the prefix; any other form
# the engine reports keeps its own spelling. Either way the value must stay a
# safe path component: sanitising a different shape could map two identities
# onto one record.
image_identity() {
    case "$1" in
        sha256:*) key=${1#sha256:} ;;
        *) key=$1 ;;
    esac
    case "$key" in
        ""|*[!A-Za-z0-9._-]*) return 1 ;;
    esac
    [ "${#key}" -le 128 ] || return 1
    if [ "${#key}" -eq 64 ]; then
        case "$key" in
            *[!0-9a-f]*) ;;
            *)
                printf 'sha256:%s\n' "$key"
                return 0
                ;;
        esac
    fi
    printf '%s\n' "$1"
}

# The accepted decision depends on the role's command: `plan` reports `wait` or
# `would_launch` when it observed and decided to do nothing; `reap` without
# `--apply` reports `planned` after selecting expired instances without
# requesting their termination, so a nonempty `expired` list is still `planned`.
# A refusal document, an `error`, or any other decision fails the smoke. A
# command this script does not know refuses before anything is built, rather
# than guessing an accepted set for it.
case "$SMOKE_COMMAND" in
    plan) ACCEPTED_DECISIONS="wait would_launch" ;;
    reap) ACCEPTED_DECISIONS="planned" ;;
    *) log "smoke_command_invalid: $SMOKE_COMMAND"; exit 2 ;;
esac

# A configured CA file must be readable before anything is built, so a typo in
# the drop-in fails the run instead of the smoke asking the container for it.
if [ -n "$CA_FILE" ] && { [ ! -f "$CA_FILE" ] || [ ! -r "$CA_FILE" ]; }; then
    log "ca_file_invalid: $CA_FILE"
    exit 2
fi


# --- image retention ---------------------------------------------------------
# After the serving image is proven, untag each sha-<12> tag of this product
# whose image is neither the image of latest nor the image of previous. Then
# prune the dangling images of this product. This is the only irreversible act
# in this script, so an ID that cannot be read removes nothing. A refusal is
# logged and changes neither the exit status nor the promotion.

retention_failed() { warn "retention_failed: $1"; }

# A subshell, so no variable of the caller changes.
reconcile_image_tags() (
    latest=$(podman image inspect --format '{{.Id}}' "$IMAGE:latest" 2>/dev/null) || latest=
    latest=${latest#sha256:}
    if [ -z "$latest" ]; then
        retention_failed 'cannot read latest, removing nothing'
        exit 0
    fi
    # This listing fails when it cannot read an image, so a previous that it does
    # not show is absent, as on a new host. `podman image exists` cannot replace
    # it: that command reports a damaged image as absent.
    if ! rows=$(podman images --no-trunc --format '{{.ID}}|{{.Repository}}:{{.Tag}}' \
        "$IMAGE" 2>/dev/null); then
        retention_failed 'cannot list the images, removing nothing'
        exit 0
    fi
    previous=
    for row in $rows; do
        if [ "${row#*|}" = "$IMAGE:previous" ]; then
            previous=${row%%|*}
            previous=${previous#sha256:}
        fi
    done

    untagged=0
    for row in $rows; do
        # The listing also shows the names that another product gave to the same
        # image, so the pattern includes the repository.
        name=${row#*|}
        case "$name" in
            "$IMAGE":sha-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]) ;;
            *) continue ;;
        esac
        id=${row%%|*}
        id=${id#sha256:}
        if [ "$id" = "$latest" ] || [ "$id" = "$previous" ]; then
            continue
        fi
        # An image selector, then the one name to remove. Without a name,
        # `podman untag` removes every name of the image.
        if podman untag "$name" "$name" >/dev/null 2>&1; then
            untagged=$((untagged + 1))
        else
            retention_failed "cannot untag $name"
        fi
    done

    # The prune runs also when this pass removed no tag, so a refused prune is
    # retried. The labels are the build label of this deployment and the source
    # label of this product, so the image of another product is never pruned.
    if podman image prune -f --filter "label=$OWNERSHIP_LABEL=refresh" >/dev/null 2>&1 \
        && podman image prune -f --filter "label=$SOURCE_LABEL" >/dev/null 2>&1; then
        log "retention: removed $untagged build tags, pruned owned dangling images"
    else
        retention_failed "prune refused after $untagged build tags were removed"
    fi
)
# --- end image retention -----------------------------------------------------


# The pinned release and the ID of the image that serves it, on one line.
serving_release() {
    printf '%s %s\n' "$release" \
        "$(podman image inspect --format '{{.Id}}' "$IMAGE:latest" 2>/dev/null || true)"
}

install -d -m 0700 "$STATE"
exec 9>"$STATE/refresh.lock"
if ! flock -n 9; then
    log 'busy: another refresh holds the lock'
    exit 0
fi

recorded=
if [ -f "$STATE/deployed-sha" ]; then
    recorded=$(cat "$STATE/deployed-sha" 2>/dev/null || true)
fi

# An unreadable release file is a refusal, never a reason to build main.
release=
channel=main
if [ -e "$STATE/release" ] || [ -L "$STATE/release" ]; then
    [ ! -f "$STATE/release" ] || release=$(cat "$STATE/release" 2>/dev/null || true)
    case "$release" in
        *[!0-9a-fhs.:@]*) release= ;;
    esac
    if ! printf '%s\n' "$release" \
        | grep -Eqx '[0-9]+\.[0-9]+\.[0-9]+@sha256:[0-9a-f]{64}'; then
        log "release_invalid: $STATE/release must hold X.Y.Z@sha256:<digest>"
        exit 2
    fi
    channel=refs/tags/v${release%%@*}
fi

if ! git -C "$SOURCE" fetch --quiet --depth=1 origin "$channel"; then
    log 'fetch_failed'
    exit 2
fi
want=$(git -C "$SOURCE" rev-parse FETCH_HEAD) || { log 'resolve_failed'; exit 2; }
# Record the channel observation only after a successful fetch. The state
# producer reads this file and its mtime, so a failed fetch can never present
# an old commit as freshly checked.
printf '%s\n' "$want" >"$STATE/source-sha.tmp"
mv "$STATE/source-sha.tmp" "$STATE/source-sha"

# A hold freezes the serving image without stopping the observation: the
# fetch above already refreshed the channel ref, so the deployment-state
# producer can still report how far behind the held artifact is. Removing the
# file resumes promotion on the next run.
if [ -f "$STATE/hold" ]; then
    log "hold: $(cat "$STATE/hold" 2>/dev/null || true)"
    exit 0
fi

if [ "$want" = "$recorded" ]; then
    serving=$(podman image inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$IMAGE:latest" 2>/dev/null || true)
    # One commit can be built here and published, so a release is current only
    # while the image that its promotion recorded serves.
    if [ -n "$release" ] && [ "$(serving_release)" != \
        "$(cat "$STATE/deployed-release" 2>/dev/null || true)" ]; then
        serving='another image'
    fi
    if [ "$serving" = "$want" ]; then
        log "current: $want"
        if ! reconcile_image_tags; then
            warn 'retention_failed: unexpected failure, removing nothing further'
        fi
        exit 0
    fi
    # A rollback retags an older image without rewriting deployed-sha. The
    # serving label is the truth; rebuild the channel image rather than
    # reporting a deployed commit that is not actually serving.
    log "serving_mismatch: recorded $recorded serving ${serving:-unknown}"
fi

work=$(mktemp -d)
record_tmp=
reference_tmp=
pulled=
# Removing the candidate name deletes an image only when no other name holds it,
# so a failed run leaves nothing dangling and never touches latest or previous.
cleanup() {
    rm -rf "$work"
    [ -z "$record_tmp" ] || rm -f "$record_tmp"
    [ -z "$reference_tmp" ] || rm -f "$reference_tmp"
    podman rmi "$IMAGE:candidate" >/dev/null 2>&1 || true
    # The digest name would keep a replaced release on disk.
    [ -z "$pulled" ] || podman rmi "$pulled" >/dev/null 2>&1 || true
}
trap cleanup EXIT
# A trap that only cleans up would let the script continue after the signal.
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir "$work/src"
if ! git -C "$SOURCE" archive --format=tar --output "$work/tree.tar" "$want"; then
    log "archive_failed: $want"
    exit 2
fi
if ! tar -xf "$work/tree.tar" -C "$work/src"; then
    log "unpack_failed: $want"
    exit 2
fi

if [ -n "$release" ]; then
    pulled=$RELEASE_IMAGE@${release#*@}
    if ! podman pull --quiet "$pulled" >/dev/null; then
        log "pull_failed: $release"
        exit 2
    fi
    revision=$(podman image inspect --format "{{ index .Config.Labels \"$REVISION_LABEL\" }}" "$pulled" 2>/dev/null || true)
    if [ "$revision" != "$want" ]; then
        log "release_mismatch: $release is built from ${revision:-unknown}, the tag is $want"
        exit 2
    fi
    if ! podman tag "$pulled" "$IMAGE:candidate"; then
        log "tag_failed: $want"
        exit 2
    fi
else
    # Host networking is for the build only: the base image and the package
    # install download far more than one segment, and a container bridge whose
    # MTU is larger than the host path MTU stalls those transfers with no error.
    # The smoke run below uses the same named network as the scheduled units, so it
    # exercises exactly the networking they use.
    version=$(sed -n 's/^__version__[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$work/src/ci_burst/__init__.py" 2>/dev/null | head -n 1)
    set -- build --quiet --network=host --tag "$IMAGE:candidate" \
        --label "org.opencontainers.image.revision=$want" \
        --label "$OWNERSHIP_LABEL=refresh"
    if [ -n "$version" ]; then
        set -- "$@" --label "org.opencontainers.image.version=$version"
    fi
    if ! podman "$@" "$work/src" >/dev/null; then
        log "build_failed: $want"
        exit 2
    fi
fi

attempt=1
while :; do
    smoke_rc=0
    set -- run --rm --init --replace --network "$SMOKE_NETWORK" --name ci-burst-refresh-smoke \
        --read-only \
        --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m \
        --volume "$CONFIG:/etc/ci-burst/deployment.toml:ro" \
        --volume "$AWS_CREDENTIALS:/etc/ci-burst/aws:ro"
    # A cleanup-only host has no Forgejo token, and its reaper must not need one:
    # the reaper is deliberately independent of Forgejo. An empty or absent token
    # path drops the mount instead of failing the run.
    if [ -n "$TOKEN_FILE" ] && [ -f "$TOKEN_FILE" ]; then
        set -- "$@" --volume "$TOKEN_FILE:/etc/ci-burst/forgejo.token:ro"
    fi
    # The two clients read different CA variables; one mounted file serves both.
    if [ -n "$CA_FILE" ]; then
        set -- "$@" --volume "$CA_FILE:/etc/ci-burst/ca.crt:ro" \
            --env SSL_CERT_FILE=/etc/ci-burst/ca.crt \
            --env AWS_CA_BUNDLE=/etc/ci-burst/ca.crt
    fi
    set -- "$@" "$IMAGE:candidate" "$SMOKE_COMMAND" --config /etc/ci-burst/deployment.toml
    smoke=$(podman "$@" 2>/dev/null) || smoke_rc=$?
    if [ "$smoke_rc" -eq 0 ]; then
        break
    fi
    if [ "$attempt" -ge 2 ]; then
        log "smoke_failed: $want exit $smoke_rc"
        exit 2
    fi
    # One retry, and only for the run itself: an unreachable Forgejo or AWS is
    # not evidence about this image, and it is exactly the case a second look a
    # few seconds later resolves. A second failure still keeps the old image.
    log "smoke_retry: $want exit $smoke_rc"
    attempt=$((attempt + 1))
    sleep "$SMOKE_RETRY_SECONDS"
done
# The smoke gate accepts only a completed, non-refusal decision for this host's
# role. A refusal document (`decision: refused`, or `error`) means the candidate
# cannot read this host's configuration, which is exactly what the next scheduled
# run would hit. A new decision needs this list updated deliberately, in the same
# change that introduces it.
# The smoke has no ledger, so it does not judge host state.
if ! printf '%s' "$smoke" | ACCEPTED_DECISIONS="$ACCEPTED_DECISIONS" python3 -c '
import json
import os
import sys

document = json.load(sys.stdin)
if not isinstance(document, dict):
    raise SystemExit(1)
if "error" in document:
    raise SystemExit(1)
accepted = set(os.environ.get("ACCEPTED_DECISIONS", "").split())
if document.get("decision") not in accepted:
    raise SystemExit(1)
' 2>/dev/null; then
    log "smoke_failed: $want did not print an accepted $SMOKE_COMMAND decision"
    exit 2
fi

short=$(printf '%s' "$want" | cut -c1-12)

# A source commit identifies the source, not the bytes. The base image and the
# Python dependency set are resolved when the image is built, so two builds of
# one commit can differ. Record what this build actually resolved, and do it
# before any promotion tag moves, so the image on the host can be traced to its
# inputs instead of to the commit alone.
candidate=$(podman image inspect --format '{{.Id}}' "$IMAGE:candidate") || {
    log "inspect_failed: $IMAGE:candidate"
    exit 2
}
if [ -z "$candidate" ]; then
    log "inspect_failed: $IMAGE:candidate"
    exit 2
fi

# The record is keyed by image identity, because one source SHA can be built
# more than once: a retry after an interrupted promotion is exactly that. A
# source-keyed record would let that retry replace the record of the image
# still serving. The engine generates the image ID but it becomes a path
# component, so it is normalised and validated as path-safe rather than
# sanitised: sanitising could map two different IDs onto one file and defeat
# the immutability this exists for.
raw_candidate=$candidate
candidate=$(image_identity "$raw_candidate") || {
    log "build_inputs_failed: unusable image identity: $raw_candidate"
    exit 2
}
image_key=${candidate#sha256:}

tree=$(git -C "$SOURCE" rev-parse "$want^{tree}") || {
    log "build_inputs_failed: cannot resolve the tree of $want"
    exit 2
}
dockerfile_sha256=$(sha256sum "$work/src/Dockerfile" | awk '{print $1}')
if [ -z "$dockerfile_sha256" ]; then
    log "build_inputs_failed: cannot hash the build's Dockerfile"
    exit 2
fi
from_line=$(sed -n '/^FROM /{p;q;}' "$work/src/Dockerfile" 2>/dev/null) || from_line=
if [ -z "$from_line" ]; then
    log "build_inputs_failed: no FROM line in the build's Dockerfile"
    exit 2
fi
from_ref=$(printf '%s\n' "$from_line" | awk '{print $NF}')
case "$from_ref" in
    *@sha256:*)
        # A digest-pinned FROM carries the base digest itself.
        base_digest=${from_ref##*@}
        ;;
    *)
        # For an unpinned line the engine may still report what it resolved.
        # Record nothing rather than inventing a digest when it cannot.
        base_digest=$(podman image inspect --format '{{.Digest}}' "$from_ref" 2>/dev/null || true)
        ;;
esac
engine=$(podman --version 2>/dev/null || true)

# Read the dependency set from inside the candidate, with no network path.
distributions="$work/python-distributions.txt"
if ! podman run --rm --network=none --entrypoint python "$IMAGE:candidate" \
        -m pip list --format=freeze >"$distributions" 2>/dev/null; then
    log "build_inputs_failed: cannot read the candidate's Python distributions"
    exit 2
fi

# The image-keyed record is the authoritative copy; the source-keyed file is a
# reference to whichever image this source most recently recorded, so a retry
# moves the reference and never the inputs. Both names are published by a
# rename inside their own directory and both are written before promotion.
#
# Every build carries its commit as the revision label, and the label is part of
# the configuration the image ID is computed from. An ID therefore belongs to one
# commit, and an existing record already describes these bytes.
records="$STATE/builds/images"
if ! mkdir -p "$records"; then
    log "build_inputs_failed: cannot create $records"
    exit 2
fi
record="$records/$image_key.json"
reference="$STATE/builds/sha-$short.json"
reference_tmp=$(mktemp "$STATE/builds/.sha-$short.XXXXXX") || {
    log "build_inputs_failed: cannot create a temporary reference"
    exit 2
}
if [ -e "$record" ]; then
    log "build_inputs_kept: $record"
else
    record_tmp=$(mktemp "$records/.$image_key.XXXXXX") || {
        log "build_inputs_failed: cannot create a temporary record"
        exit 2
    }
    if ! SOURCE_SHA="$want" TREE_SHA="$tree" DOCKERFILE_SHA256="$dockerfile_sha256" \
            FROM_LINE="$from_line" BASE_DIGEST="$base_digest" IMAGE_ID="$candidate" \
            ENGINE="$engine" CREATED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
            python3 - "$distributions" >"$record_tmp" <<'PY'
import json
import os
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    distributions = [line.strip() for line in handle if line.strip()]

document = {
    "schema": "ci-burst.build-inputs.v2",
    "image_id": os.environ["IMAGE_ID"],
    "dockerfile_sha256": os.environ["DOCKERFILE_SHA256"],
    "from": os.environ["FROM_LINE"],
    "base_digest": os.environ["BASE_DIGEST"] or None,
    "python_distributions": distributions,
    "attestations": [
        {
            "source_sha": os.environ["SOURCE_SHA"],
            "tree_sha": os.environ["TREE_SHA"],
            "engine": os.environ["ENGINE"] or "unknown",
            "created_at": os.environ["CREATED_AT"],
        }
    ],
}
json.dump(document, sys.stdout, indent=2, sort_keys=True)
sys.stdout.write("\n")
PY
    then
        log "build_inputs_failed: cannot render $record"
        exit 2
    fi
    chmod 0644 "$record_tmp"
    if ! mv -f "$record_tmp" "$record"; then
        log "build_inputs_failed: cannot publish $record"
        exit 2
    fi
    record_tmp=
    log "build_inputs: $record"
fi

if ! SOURCE_SHA="$want" IMAGE_ID="$candidate" RECORD="images/$image_key.json" \
        python3 - >"$reference_tmp" <<'PY'
import json
import os
import sys

document = {
    "schema": "ci-burst.build-inputs-ref.v1",
    "source_sha": os.environ["SOURCE_SHA"],
    "image_id": os.environ["IMAGE_ID"],
    "record": os.environ["RECORD"],
}
json.dump(document, sys.stdout, indent=2, sort_keys=True)
sys.stdout.write("\n")
PY
then
    log "build_inputs_failed: cannot render $reference"
    exit 2
fi
chmod 0644 "$reference_tmp"
if ! mv -f "$reference_tmp" "$reference"; then
    log "build_inputs_failed: cannot publish $reference"
    exit 2
fi
reference_tmp=
log "build_inputs_ref: $reference"

if ! podman tag "$IMAGE:candidate" "$IMAGE:sha-$short"; then
    log "tag_failed: $want"
    exit 2
fi

# The way back is captured before the serving tag moves, and captured from
# `latest` rather than assumed: the first refresh after a manual install
# replaces an image that has no sha tag of its own. An inspection failure is
# not "no image": only a confirmed absent tag may skip the handle.
current=
exists_rc=0
podman image exists "$IMAGE:latest" || exists_rc=$?
case "$exists_rc" in
    0)
        raw_current=$(podman image inspect --format '{{.Id}}' "$IMAGE:latest") || {
            log "inspect_failed: $IMAGE:latest"
            exit 2
        }
        if [ -z "$raw_current" ]; then
            log "inspect_failed: $IMAGE:latest"
            exit 2
        fi
        # Normalise the same way as the candidate, so the previous tag is only
        # written when the serving image really is a different identity.
        current=$(image_identity "$raw_current") || current=$raw_current
        ;;
    1)
        # `podman image exists` documents 1 as "absent"; that is the only status
        # that may skip the handle. Anything else is a storage error, and a
        # storage error is not an absent image.
        current=
        ;;
    *)
        log "exists_failed: $IMAGE:latest exit $exists_rc"
        exit 2
        ;;
esac
if [ -n "$current" ] && [ "$current" != "$candidate" ]; then
    if ! podman tag "$current" "$IMAGE:previous"; then
        log "previous_tag_failed: $want"
        exit 2
    fi
fi

# Report unit drift without touching a unit. A merged change to a unit is
# installed by hand (docs/container.md § "Scheduled operation with systemd"); the
# one thing this run must not do is let that difference stay invisible.
report_unit_drift() {
    drifted=""
    missing=""
    for unit in $UNITS; do
        source_file="$work/src/deploy/$unit"
        target_file="$UNIT_DIR/$unit"
        if [ ! -f "$source_file" ]; then
            continue
        fi
        if [ ! -f "$target_file" ]; then
            missing="$missing $unit"
        elif ! cmp -s "$source_file" "$target_file"; then
            drifted="$drifted $unit"
        fi
    done
    if [ -n "$drifted" ] || [ -n "$missing" ]; then
        log "units_drift:${drifted}${missing:+ missing:${missing}}"
        log "units_not_installed: run the install step in docs/container.md"
    else
        log 'units_current'
    fi
}

report_unit_drift

if ! podman tag "$IMAGE:candidate" "$IMAGE:latest"; then
    log "promote_failed: $want"
    exit 2
fi
podman rmi "$IMAGE:candidate" >/dev/null 2>&1 || true

printf '%s\n' "$want" >"$STATE/deployed-sha.tmp"
mv "$STATE/deployed-sha.tmp" "$STATE/deployed-sha"
if [ -n "$release" ]; then
    serving_release >"$STATE/deployed-release.tmp"
    mv "$STATE/deployed-release.tmp" "$STATE/deployed-release"
else
    rm -f "$STATE/deployed-release"
fi
log "promoted: $want"
if ! reconcile_image_tags; then
    warn 'retention_failed: unexpected failure, removing nothing further'
fi
