#!/bin/bash
# Create one AWS identity of ci-burst and install its key on the host that uses it.
#
#   deploy/iam/create-identity.sh USER POLICY_FILE SSH_HOST DIRECTORY [apply]
#
# Why: the scaler, the reaper and the image builder each need their own IAM user with one policy.
# By hand, the secret key passes through a terminal, a file or a clipboard. Here it goes from AWS
# to the host over SSH and is never printed. docs/deployment.md, "Create the identities", has the steps.
#
# Without "apply" the script changes nothing and prints the plan. POLICY_FILE is a copy of an example
# in deploy/iam/ with your own account, Region and ids. The script refuses an existing user or
# directory, so it cannot replace a key in use. After a failure it removes what it created.
#
# It uses the AWS CLI with your own administrator login (AWS_PROFILE), jq, and root on SSH_HOST.
# shellcheck disable=SC2029 # ssh gets the local values on purpose
set -euo pipefail

if [ $# -lt 4 ] || [ $# -gt 5 ] || [ "${5:-apply}" != apply ]; then
  echo "usage: create-identity.sh USER POLICY_FILE SSH_HOST DIRECTORY [apply]" >&2
  exit 2
fi
user=$1 policy=$2 host=$3 directory=$4
fail() { echo "create-identity: $*; nothing was changed" >&2; exit 1; }

# The two names become part of a remote command.
[[ $user =~ ^[A-Za-z0-9_-]+$ ]] || fail "the user name may have only letters, digits, - and _"
[[ $host != -* ]] || fail "the SSH host must not start with -"
[[ $directory =~ ^/[A-Za-z0-9/_-]+$ ]] || fail "the directory must be an absolute path of plain characters"
command -v jq >/dev/null || fail "jq is not installed"
statements=$(jq -r '.Statement[] | "  \(.Effect) \(.Sid): \([.Action] | flatten | join(", "))"' "$policy") ||
  fail "$policy is not a policy"
! grep -qE '123456789012|0123456789abcdef0|example-ci-burst' "$policy" || fail "$policy still has example values"
account=$(aws sts get-caller-identity --query Account --output text) || fail "the AWS login does not work"
other=$(grep -owE '[0-9]{12}' "$policy" | grep -vx "$account" | head -n 1 || true)
[ -z "$other" ] || fail "$policy names the account $other, but the login is in $account"
if found=$(aws iam get-user --user-name "$user" 2>&1); then
  fail "the user $user exists"
elif [[ $found != *NoSuchEntity* ]]; then
  fail "cannot check the user $user: $found"
fi
code=0
ssh "$host" "test ! -e $directory" || code=$?
[ "$code" != 1 ] || fail "$directory exists on $host"
[ "$code" = 0 ] || fail "cannot reach $host"

arn=arn:aws:iam::$account:policy/$user
echo "User $user with the policy $arn:"
echo "$statements"
echo "Its key goes to $host:$directory/credentials."
[ "${5:-}" = apply ] || { echo "This was the plan. To do it, add: apply"; exit 0; }

made=() key_id=""
undo() {
  trap - ERR
  trap '' INT TERM HUP
  set +e
  echo "create-identity: a step failed; removing what this run created. Check $user in AWS afterwards" >&2
  local step left=0
  for step in "${made[@]}"; do
    case "$step" in
      directory) ssh "$host" "rm -f $directory/credentials && { test ! -e $directory || rmdir $directory; }" ;;
      key) aws iam delete-access-key --user-name "$user" --access-key-id "$key_id" ;;
      attachment) aws iam detach-user-policy --user-name "$user" --policy-arn "$arn" ;;
      user) aws iam delete-user --user-name "$user" ;;
      policy) aws iam delete-policy --policy-arn "$arn" ;;
    esac || { echo "create-identity: could not remove the $step" >&2; left=1; }
  done
  [ "$left" = 0 ] || echo "create-identity: remove the rest of $user in AWS and on $host by hand" >&2
  exit 1
}
trap undo ERR INT TERM HUP

aws iam create-policy --policy-name "$user" --policy-document "file://$policy" >/dev/null
made=(policy)
aws iam create-user --user-name "$user" >/dev/null
made=(user "${made[@]}")
aws iam attach-user-policy --user-name "$user" --policy-arn "$arn"
made=(attachment "${made[@]}")
key=$(aws iam create-access-key --user-name "$user" \
  --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text)
key_id=${key%%$'\t'*}
made=(directory key "${made[@]}")
# printf is part of the shell, so the key is in no argument list. 10001 is the user of the controller image.
printf '[default]\naws_access_key_id = %s\naws_secret_access_key = %s\n' "$key_id" "${key##*$'\t'}" |
  ssh "$host" "set -e; umask 077; install -d -o root -g 10001 -m 0750 $directory
    cat >$directory/credentials; chown root:10001 $directory/credentials; chmod 0640 $directory/credentials"
unset key
trap - ERR INT TERM HUP
echo "Installed $host:$directory/credentials. To check a right that the user must not have:"
echo "aws iam simulate-principal-policy --policy-source-arn arn:aws:iam::$account:user/$user --action-names ssm:GetParameter"
