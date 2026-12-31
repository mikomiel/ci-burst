#!/bin/bash
# Change the instance type of the ci-burst router and return to the old type after a failure.
#
#   deploy/router/change-type.sh INSTANCE_ID TYPE [IDLE_INSTANCE_ID ...]
#
# Why: the type sets the network baseline that all workers share. docs/router.md, "Router sizes",
# has the bandwidth and price of each type and the steps around this script.
#
# Stop new workers first. The script refuses while another instance of the same VPC is live, because
# workers and image builders reach the network only through the router. Name an instance as
# IDLE_INSTANCE_ID only when it needs no network during the change.
#
# It uses the AWS CLI with your own login and Region (AWS_PROFILE, AWS_REGION). The login needs
# ec2:DescribeInstances, DescribeInstanceTypes, DescribeInstanceStatus, StopInstances, StartInstances
# and ModifyInstanceAttribute.
set -euo pipefail

[ $# -ge 2 ] || { echo "usage: change-type.sh INSTANCE_ID TYPE [IDLE_INSTANCE_ID ...]" >&2; exit 2; }
router=$1 type=$2
shift 2
fail() { echo "change-type: $*; nothing was changed" >&2; exit 1; }
router_field() {
  aws ec2 describe-instances --instance-ids "$router" --output text --query "Reservations[0].Instances[0].$1"
}
architecture() {
  aws ec2 describe-instance-types --instance-types "$1" --output text \
    --query 'InstanceTypes[0].ProcessorInfo.SupportedArchitectures[0]'
}

old=$(router_field InstanceType)
# First the state: a killed run can leave the router stopped with the new type.
state=$(router_field State.Name)
[ "$state" = running ] || fail "the router is $state; start it before you change its type"
[ "$old" != "$type" ] || { echo "The router already has the type $type."; exit 0; }
old_architecture=$(architecture "$old")
new_architecture=$(architecture "$type")
[ "$old_architecture" = "$new_architecture" ] || fail "$type has another architecture than $old"

vpc=$(router_field VpcId)
live=$(aws ec2 describe-instances --output text --query 'Reservations[].Instances[].InstanceId' \
  --filters "Name=vpc-id,Values=$vpc" Name=instance-state-name,Values=pending,running,stopping)
for instance in $live; do
  case " $router $* " in
    *" $instance "*) ;;
    *) fail "$instance is live in the VPC of the router" ;;
  esac
done
address=$(router_field PublicIpAddress)

# Read the result from AWS: a call can fail here after AWS accepted it.
report() {
  local state type now
  aws ec2 wait instance-running --instance-ids "$router" || true
  if ! state=$(router_field State.Name) || ! type=$(router_field InstanceType) ||
    ! now=$(router_field PublicIpAddress); then
    echo "change-type: cannot read the router: check its state, type and address by hand (it had $old and $address)" >&2
    return 1
  fi
  echo "The router is $state with the type $type."
  [ "$now" = "$address" ] ||
    echo "The public address changed from $address to $now: update every peer that uses it."
}

# Also runs after Ctrl-C or a lost session, so that the router does not stay stopped.
recover() {
  trap - ERR
  trap '' INT TERM HUP
  set +e
  echo "change-type: the change did not finish; making sure that the router runs" >&2
  case "$(router_field State.Name || echo unknown)" in
    running | pending | unknown) ;;
    *)
      aws ec2 wait instance-stopped --instance-ids "$router"
      aws ec2 modify-instance-attribute --instance-id "$router" --instance-type "Value=$old"
      aws ec2 start-instances --instance-ids "$router" --output text >/dev/null ||
        { echo "change-type: the start failed: start $router by hand" >&2; exit 1; }
      ;;
  esac
  report >&2
  exit 1
}
trap recover ERR INT TERM HUP
echo "Stopping the router ($old)"
aws ec2 stop-instances --instance-ids "$router" --output text >/dev/null
aws ec2 wait instance-stopped --instance-ids "$router"
aws ec2 modify-instance-attribute --instance-id "$router" --instance-type "Value=$type"
echo "Starting the router ($type)"
aws ec2 start-instances --instance-ids "$router" --output text >/dev/null
trap - ERR INT TERM HUP

report
aws ec2 wait instance-status-ok --instance-ids "$router" ||
  { echo "change-type: the status checks did not pass; to go back, run this script with $old" >&2; exit 1; }
echo "Start one worker as a test: the instance status does not prove the network path."
echo "To go back, run this script again with $old."
