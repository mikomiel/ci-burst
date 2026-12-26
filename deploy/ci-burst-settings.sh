#!/bin/sh
# Preview or apply a change of an operator setting in the deployment TOML.
# docs/panel.md, "Change a setting", owns the steps.
#
#   ci-burst-settings SETTING=VALUE [...] [--expect SETTING=VALUE] [--allow-raise] [--apply]
#
# The container has no network, no credential and no writable host path. It
# returns text, and only this script writes the file, only with --apply.
#
# Installed from the checkout:
#   install -m 0755 deploy/ci-burst-settings.sh /usr/local/sbin/ci-burst-settings
set -eu
umask 077

fail() { printf 'ci-burst-settings: %s; nothing was changed\n' "$*" >&2; exit 2; }

config=$(realpath -e -- "${CI_BURST_CONFIG:-/etc/ci-burst/deployment.toml}") || fail 'cannot find the configuration file'
mounted=/etc/ci-burst/deployment.toml

apply=
for argument do
    shift
    case "$argument" in
        --apply) apply=1 ;;
        # A closed list: the output of another option, such as --help, must never become the file.
        --allow-raise|--expect|[a-z]*=*) set -- "$@" "$argument" ;;
        *) fail 'usage: SETTING=VALUE [...] [--expect SETTING=VALUE] [--allow-raise] [--apply]' ;;
    esac
done

settings() {
    podman run --rm --init --network none --read-only \
        --tmpfs /tmp:rw,nosuid,nodev,noexec,size=32m \
        --volume "$config:$mounted:ro" \
        localhost/ci-burst:latest settings --config "$mounted" "$@" 9<&-
}

if [ -z "$apply" ]; then
    settings "$@"
    exit
fi

# The lock of deploy/runner/image/worker_image.py. Every writer replaces the
# file, so a lock on a file that lost its name protects nothing.
exec 9<"$config"
flock -n 9 || fail 'an image command or another settings change holds the lock on the file (an image build can hold it for hours). To stop new workers now, use docs/container.md, "Rollback", step 1'
[ "$config" -ef /proc/self/fd/9 ] || fail 'another command has just replaced the file: try again'
before=$(sha256sum <"$config")
lines=$(wc -l <"$config")

staged=$(mktemp "$config.XXXXXX")
trap 'rm -f -- "$staged"' EXIT
trap 'exit 1' HUP INT TERM
# One run gives the preview, on stderr, and the text that it describes.
if ! settings --render "$@" >"$staged"; then
    cat "$staged" >&2
    fail 'the settings command failed'
fi
# An edit keeps the number of lines, so another number is an incomplete text.
[ "$(wc -l <"$staged")" -eq "$lines" ] || fail 'the new text is incomplete'
chown --reference="$config" -- "$staged"
chmod --reference="$config" -- "$staged"
sync -- "$staged"
[ "$(sha256sum <"$config")" = "$before" ] || fail 'the file changed during this run: try again'
mv -f -- "$staged" "$config"
printf 'ci-burst-settings: applied to %s\n' "$config"
