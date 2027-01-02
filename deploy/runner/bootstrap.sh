#!/bin/bash
# Worker from the baked image: no package installs, no toolchain downloads.
set -euo pipefail
umask 077
exec > >(tee -a /dev/ttyS0) 2>&1 || true

TOKEN_FILE=""
cleanup_token() {
  if [ -n "$TOKEN_FILE" ] && [ -e "$TOKEN_FILE" ]; then
    shred -u "$TOKEN_FILE" 2>/dev/null || rm -f "$TOKEN_FILE"
  fi
}
# The capture holds a bounded copy of each poll's output, for classification only.
# A failed removal must not stop the exit trap before sync and shutdown.
CAPTURE=""
cleanup_capture() {
  if [ -n "$CAPTURE" ]; then
    rm -f "$CAPTURE" || true
  fi
}
# The runner account owns this directory, so job code can replace the registration
# file with something `rm -f` refuses. That must not stop the exit trap either.
remove_registration() {
  rm -f /var/lib/forgejo-runner/.runner || echo "WARNING: runner registration file not removed"
}
uptime_seconds() {
  cut -d. -f1 /proc/uptime
}
SPOT_WATCH_PID=""
on_exit() {
  rc=$?
  if [ -n "${SPOT_WATCH_PID}" ]; then
    kill "$SPOT_WATCH_PID" 2>/dev/null || true
    # After a notice the watcher first reports the outcome, which takes about a second.
    wait "$SPOT_WATCH_PID" 2>/dev/null || true
  fi
  echo "bootstrap exiting rc=$rc"
  cleanup_token
  remove_registration
  cleanup_capture
  sync
  shutdown -h now
}
trap on_exit EXIT
systemd-run --on-active=3600 --unit=runner-lifetime /sbin/shutdown -h now
# A job ends at this uptime. The shutdown above cannot come before uptime 3600, so
# 120 seconds stay for the kill delay, the job marker and the clean-up.
JOB_END_UPTIME_SECONDS=3480
# A worker that gets no job ends itself: it polls for a task for the claim window,
# which starts when register returns, and shuts down when the window passes with
# none. These are single literals, not configuration. The status and the message
# are the pinned runner's own empty-poll result (see docs/runner-setup.md); a new
# runner version needs new values here. The capture bound limits what is read from
# a poll, never what the runner may write.
CLAIM_WINDOW_SECONDS=300
POLL_INTERVAL_SECONDS=10
NO_TASK_STATUS=2
NO_TASK_MESSAGE='Error: no task received'
CAPTURE_LIMIT_BYTES=65536

mount -o remount,noatime / || echo "WARNING: noatime remount refused"
echo "STEP mount-options up=$(uptime_seconds)s"

# A baked image must never carry a previous registration.
rm -f /var/lib/forgejo-runner/.runner

PARAM=/ci-burst/runner/registration-token
TOKEN_FILE=$(mktemp /run/runner-token.XXXXXX)
chmod 600 "$TOKEN_FILE"
# The token and its permission exist in the Region of the worker.
IMDS_TOKEN=$(curl -fsS --max-time 5 --retry 3 -X PUT \
  -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' \
  http://169.254.169.254/latest/api/token)
REGION=$(curl -fsS --max-time 5 --retry 3 -H "X-aws-ec2-metadata-token: $IMDS_TOKEN" \
  http://169.254.169.254/latest/meta-data/placement/region)
aws ssm get-parameter --region "$REGION" --name "$PARAM" \
  --with-decryption --query Parameter.Value --output text > "$TOKEN_FILE"

/usr/local/bin/forgejo-runner register --no-interactive \
  -c /etc/forgejo-runner/config.yml \
  --instance ${FORGEJO_BASE_URL:?} \
  --token "$(cat "$TOKEN_FILE")" \
  --name "burst-$(hostname)" \
  --labels ${WORKER_LABELS:?} \
  --ephemeral
CLAIM_DEADLINE=$(( $(date +%s) + CLAIM_WINDOW_SECONDS ))
cleanup_token
# The registration id is read now, while the file is still root-owned and before
# the job account can touch it. Reading it at notice time would let job code
# replace the file with a FIFO and block the watcher forever. A file over 4096
# bytes is rejected rather than truncated, so a malformed suffix cannot hide
# behind the bound. The id is published in the marker; the file also holds the
# registration token, which is never read or printed.
RUNNER_FILE=/var/lib/forgejo-runner/.runner
RUNNER_SIZE=$(stat -c '%s' "$RUNNER_FILE" 2>/dev/null) || RUNNER_SIZE=""
RUNNER_UUID=""
if [ -n "$RUNNER_SIZE" ] && [ "$RUNNER_SIZE" -le 4096 ]; then
  RUNNER_UUID=$(jq -ser 'if length == 1
               and (.[0] | type) == "object"
               and (.[0].uuid | type) == "string"
               and (.[0].uuid | test("^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"))
               and (.[0].uuid | test("[\n\r]") | not)
             then .[0].uuid
             else empty
             end' "$RUNNER_FILE" 2>/dev/null) || RUNNER_UUID=""
fi
RUNNER_UUID=${RUNNER_UUID:-}
if [[ ! "$RUNNER_UUID" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]]; then
  RUNNER_UUID=unknown
fi
# No -R: a walk over the warm cache delays the job.
chown runner:runner /var/lib/forgejo-runner "$RUNNER_FILE"
echo "STEP register up=$(uptime_seconds)s"

# Only root may read the metadata service: a job step may reach another account.
# Without kernel IPv6 there is no IPv6 path to block.
for address in 169.254.169.254 169.254.170.2; do
  iptables -I OUTPUT -d "$address" -m owner ! --uid-owner 0 -j REJECT
done
if [ -e /proc/net/if_inet6 ]; then
  ip6tables -I OUTPUT -d fd00:ec2::254 -m owner ! --uid-owner 0 -j REJECT
fi

# A job step runs as the same account as the runner, whose status and output decide
# whether a poll was empty. Limit ptrace to descendants, so a step cannot attach to its
# parent runner, write its memory and make it print the no-task message. The image's
# kernel default allows that. A worker that cannot confirm the limit polls once: a
# forged empty poll then ends the worker instead of starting another poll.
PTRACE_LIMITED=no
PTRACE_SCOPE=$(cat /proc/sys/kernel/yama/ptrace_scope 2>/dev/null) || PTRACE_SCOPE=""
if [ "$PTRACE_SCOPE" = 0 ]; then
  sysctl -q -w kernel.yama.ptrace_scope=1 || echo "WARNING: ptrace limit refused"
  PTRACE_SCOPE=$(cat /proc/sys/kernel/yama/ptrace_scope 2>/dev/null) || PTRACE_SCOPE=""
fi
case "$PTRACE_SCOPE" in
  1|2|3) PTRACE_LIMITED=yes ;;
  *) echo "WARNING: ptrace not limited, polling once" ;;
esac

# AWS sends a two-minute notice before it reclaims a Spot instance. The job account
# cannot reach the metadata service, so root reads the notice here. The controller turns
# the marker into a worker-event. The marker says that the notice was observed, not that
# the job ended. It is deliberately not a job step: the head controls its own steps, so
# the evidence has to come from the worker. A failed metadata read is not fatal: the
# instance lifetime and the job timeout still bound the worker.
#
# The flag stops the claim loop: a poll after the notice could claim a job that the
# instance cannot finish. Only root can write in /run.
SPOT_NOTICE=/run/runner-spot-notice
# Signals the runner of the poll and nothing else: its program and mode match, and
# its parent is the root-owned runuser. A copy that a job starts has another parent.
end_one_job() {
  local cmdline pid program mode parent signalled=1
  for cmdline in /proc/[0-9]*/cmdline; do
    [ -r "$cmdline" ] || continue
    pid=${cmdline#/proc/}
    pid=${pid%/cmdline}
    [ "$(stat -c '%U' "/proc/$pid" 2>/dev/null)" = runner ] || continue
    { read -r -d '' program && read -r -d '' mode; } 2>/dev/null < "$cmdline" || continue
    [ "$program" = /usr/local/bin/forgejo-runner ] || continue
    [ "$mode" = one-job ] || continue
    parent=$(sed -n 's/^PPid:\t//p' "/proc/$pid/status" 2>/dev/null) || parent=""
    if [ -z "$parent" ] || [ "$parent" = 1 ] \
      || [ "$(stat -c '%U' "/proc/$parent" 2>/dev/null)" = runner ]; then
      continue
    fi
    if kill -TERM "$pid" 2>/dev/null; then
      RUNNER_PID=$pid
      signalled=0
    fi
  done
  return "$signalled"
}
spot_watch() {
  local token body action host
  host=$(hostname)
  while :; do
    token=$(curl -fsS --max-time 2 -X PUT \
      -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' \
      http://169.254.169.254/latest/api/token) || token=""
    if [ -n "$token" ]; then
      # Without a notice this path is a 404, so curl must not print the error.
      if body=$(curl -fs --max-time 2 -H "X-aws-ec2-metadata-token: $token" \
        http://169.254.169.254/latest/meta-data/spot/instance-action); then
        action=$(printf '%s' "$body" | jq -r '.action // empty' 2>/dev/null) || action=""
        case "$action" in
          terminate|stop|hibernate) ;;
          *) action=unknown ;;
        esac
        echo "bootstrap spot-interruption action=$action host=$host runner=$RUNNER_UUID"
        # The exit trap ends this watcher, which must finish its report first.
        SECONDS=0 SPOT_STOP=no
        trap 'SPOT_STOP=yes' TERM
        # After the marker: the claim loop ends the worker once it sees the flag.
        touch "$SPOT_NOTICE" || true
        # The watcher starts before the job, so try until the runner exists or the
        # notice window ends.
        for _ in $(seq 1 120); do
          if end_one_job; then
            return 0
          fi
          if [ "$SPOT_STOP" = yes ] || [ "$SECONDS" -ge 120 ]; then
            return 1
          fi
          sleep 1
        done
        return 1
      fi
    fi
    sleep 5
  done
}
# The runner reports the result only after every process that holds the output of the
# step ended, and it kills only the step's process group. This ends the rest of the
# job account, whose only use is this one job. All four uids must match, so a process
# with the rights of another account is never signalled.
end_leftovers() {
  local status pid uid
  uid=$(id -u runner) && [ "$uid" -gt 0 ] || return 0
  for status in /proc/[0-9]*/status; do
    pid=${status#/proc/}
    pid=${pid%/status}
    case "$pid" in 1|"$RUNNER_PID"|"$BASHPID") continue ;; esac
    if grep -qsE "^Uid:([[:space:]]$uid){4}\$" "$status"; then
      kill -KILL "$pid" 2>/dev/null || true
    fi
  done
}
# The marker names the state of the runner process, never the job result. It comes 10
# seconds before the end of the window, so that it reaches the console.
report_runner_end() {
  local outcome stop leftovers_at=$((SECONDS + 5))
  while :; do
    # Read before the check: the exit trap sends its signal after the runner ended.
    stop=$SPOT_STOP outcome=ended
    [ -e "/proc/$RUNNER_PID" ] || break
    outcome=running
    if [ "$stop" = yes ] || [ "$SECONDS" -ge 110 ]; then
      break
    fi
    [ "$SECONDS" -lt "$leftovers_at" ] || end_leftovers
    sleep 1
  done
  echo "bootstrap spot-runner outcome=$outcome"
}
# The server deletes the registration when a job is cancelled. The runner then gets no
# cancellation: it runs the job to its end and logs these errors each second. A short
# burst is normal at the end of a job, so only 30 seconds without a gap of more than 10
# count. The pattern starts at msg=" because the runner escapes a quote inside a message.
registration_watch() {
  local now first=0 last=0
  # This shell must not hold the pipe to head open: the poll would wait for it.
  exec >&9 9>&-
  # grep reads all output, so a slow loop cannot block the runner.
  grep -aE --line-buffered 'msg="Report(Log|State) error: unauthenticated: unregistered runner"' \
    | while read -r _; do
      now=$(uptime_seconds)
      [ "$((now - last))" -le 10 ] || first=$now
      last=$now
      [ "$((now - first))" -ge 30 ] || continue
      echo "bootstrap registration-gone: ending the job"
      # The claim loop starts no poll after this flag.
      touch "$SPOT_NOTICE" || true
      end_one_job || true
      # The runner may retry its last report for long, so the next signal includes it.
      for _ in 1 2 3; do
        sleep 10
        RUNNER_PID="" end_leftovers
      done
      break
    done
}
spot_watch && report_runner_end &
SPOT_WATCH_PID=$!

install -d -o runner -g runner -m 0700 /var/lib/forgejo-runner/work
cd /var/lib/forgejo-runner
umask 0022
# 0022 matches the persistent fleet's systemd UMask; the 077 above protects only the token
JOB_RC=0
# One poll runs the runner's one-job mode without its wait option: it asks the
# queue once and returns at once when no task is queued, so an idle worker never
# blocks in it. The job timeout covers the poll, not the pause between polls.
run_poll() {
  timeout --signal=TERM --kill-after=60 "$((JOB_END_UPTIME_SECONDS - $(uptime_seconds)))" \
    runuser -u runner -- env \
      HOME=/var/lib/forgejo-runner \
      XDG_CACHE_HOME=/var/lib/forgejo-runner/cache \
      UV_CACHE_DIR=/var/lib/forgejo-runner/cache/uv \
      NPM_CONFIG_CACHE=/var/lib/forgejo-runner/cache/npm \
      npm_config_cache=/var/lib/forgejo-runner/cache/npm \
      PIP_CACHE_DIR=/var/lib/forgejo-runner/cache/pip \
      CI_PROFILE_CACHE_ROOT=/var/lib/forgejo-runner/cache/validation \
      /usr/local/bin/forgejo-runner one-job -c /etc/forgejo-runner/config.yml
}
# True while a process holds the job account's uid in any of its four uids. The uid is
# not taken from the owner of the process directory: a process that clears its dumpable
# flag has a root-owned directory but keeps its own credentials. A process table that
# cannot be read counts as alive, so a doubt ends the claim loop.
job_account_alive() {
  local uid status key real effective saved fsuid seen=no
  uid=$(id -u runner) || return 0
  for status in /proc/[0-9]*/status; do
    [ -r "$status" ] || continue
    while read -r key real effective saved fsuid _; do
      if [ "$key" = "Uid:" ]; then
        seen=yes
        if [ "$real" = "$uid" ] || [ "$effective" = "$uid" ] \
          || [ "$saved" = "$uid" ] || [ "$fsuid" = "$uid" ]; then
          return 0
        fi
        break
      fi
    done 2>/dev/null < "$status"
  done
  [ "$seen" = yes ] || return 0
  return 1
}
# A poll is empty only with the documented status, the documented message as a complete
# line and no process of the job account left. The status must be from 2 to 123 because
# the runner of a claimed job can also end with 0, 1, 124 or a status of 128 or more.
# Every other outcome is a finished attempt: a doubt ends the loop and never extends it.
poll_is_empty() {
  local status=$1 size data LC_ALL=C
  [ "$status" -ge 2 ] && [ "$status" -le 123 ] || return 1
  [ "$status" = "$NO_TASK_STATUS" ] || return 1
  size=$(stat -c '%s' "$CAPTURE" 2>/dev/null) || return 1
  [ "$size" -le "$CAPTURE_LIMIT_BYTES" ] || return 1
  if job_account_alive; then
    return 1
  fi
  data=$(cat "$CAPTURE" 2>/dev/null && printf x) || return 1
  data=${data%x}
  # A byte count that differs from the file size means the read dropped a NUL.
  [ "${#data}" -eq "$size" ] || return 1
  case $'\n'"$data" in
    *$'\n'"$NO_TASK_MESSAGE"$'\n'*) return 0 ;;
  esac
  return 1
}
# The window also closes when under a minute is left for a job: the job timeout must
# stay above 0. An unreadable clock or uptime counts as passed, so a doubt ends the loop.
claim_deadline_passed() {
  ! { [ "$(date +%s)" -lt "$CLAIM_DEADLINE" ] \
    && [ "$(uptime_seconds)" -lt "$((JOB_END_UPTIME_SECONDS - 60))" ]; }
}
# No job ran, so this path prints neither the job step nor a one-job marker. A window
# that ended on schedule must not read as a failure, so the status is 0.
claim_timeout() {
  echo "STEP claim-timeout up=$(uptime_seconds)s"
  exit 0
}
# The claim loop. Descriptor 9 is a copy of the console, which the runner does not
# inherit. tee -p keeps draining after the capture reaches its bound or the watcher
# ends, so neither stops the runner. The deadline is never checked during a poll,
# which may hold a job.
exec 9>&1
CAPTURE=$(mktemp /run/runner-capture.XXXXXX) || CAPTURE=""
claim_deadline_passed && claim_timeout
while :; do
  # No job attempt ends here, so only the interruption marker reports this ending.
  [ ! -e "$SPOT_NOTICE" ] || exit 0
  POLL_STATUSES=(0)
  run_poll 9>&- 2>&1 \
    | tee -pa /dev/fd/9 >(registration_watch) \
    | head -c "$((CAPTURE_LIMIT_BYTES + 1))" > "${CAPTURE:-/dev/null}" \
    || POLL_STATUSES=("${PIPESTATUS[@]}")
  JOB_RC=${POLL_STATUSES[0]:-1}
  poll_is_empty "$JOB_RC" || break
  [ "$PTRACE_LIMITED" = yes ] || claim_timeout
  claim_deadline_passed && claim_timeout
  sleep "$POLL_INTERVAL_SECONDS"
  claim_deadline_passed && claim_timeout
done
echo "STEP job up=$(uptime_seconds)s"
case "$JOB_RC" in
  0) echo "bootstrap one-job completed rc=0" ;;
  124|137) echo "bootstrap one-job timeout rc=$JOB_RC" ;;
  *) echo "bootstrap one-job failed rc=$JOB_RC" ;;
esac
exit "$JOB_RC"
