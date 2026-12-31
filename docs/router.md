# The optional router

A worker needs outbound HTTPS to the SSM endpoint and to the Forgejo instance.
Most VPC designs already provide that path — a NAT gateway, a NAT instance, a
firewall fleet, or a public subnet with a public address. This component is for
the design that has none of them: worker subnets route `0.0.0.0/0` to a single
small instance that rewrites the workers' source address.

You do not need it if a worker in your subnet can already reach
`https://ssm.<region>.amazonaws.com/` and your Forgejo endpoint. The cheapest
way to find out is the canary in step 6: launch one instance from the template
into the subnet and see whether it registers as a runner.

`scripts/check_prerequisites.py` reports the configured route target, whether
its instance is running, and — for a hand-built router whose user data lists its
rules — which CIDRs that text names without commenting them out. It also reports
whether the route target's source/destination check is disabled. The router in
this repository reads its CIDRs from SSM, so no CIDR is declared in its user
data and the check reports its forwarding as **unverified**
(`router_forwarding_unverified`, exit 3) rather than as a pass or as drift: no
read-only AWS call can see that list. It never proves reachability;
only a registration does.

## What it is, and what it is not

It is one EC2 instance that:

- is the default route target for the worker subnets;
- applies `MASQUERADE` and `FORWARD` rules for exactly the configured worker
  CIDRs, on the default interface and on `wg0`, and drops all other forwarded
  traffic;
- optionally terminates a WireGuard tunnel to the network that hosts Forgejo;
- re-applies everything on boot from a systemd unit.

It is not part of the controller, it holds no launch permission, and it reads
exactly one SSM parameter. It never sees a job, a token or a repository.

```text
worker (private subnet)
   │  default route in the worker route table
   ▼
ENI of the router instance
   │  MASQUERADE for each worker CIDR
   ├── default interface ──► internet gateway ──► SSM
   └── wg0 (optional) ─────► the peer network ──► Forgejo
```

The failure this prevents is subtle: without `MASQUERADE`, a forwarded packet
keeps the worker's private source address. It leaves the router, and nothing
comes back, because neither the internet gateway nor the tunnel peer has a
return route for that address. The worker then reports
`Connect timeout on endpoint URL: "https://ssm.<region>.amazonaws.com/"` after
roughly three retry windows and shuts itself down.

To see when the router is down, set
[`aws.router_instance_id`](configuration.md#router-instance-id) and use the
[sample alert](observation.md#sample-alerts).

## Artefacts

| File | Role |
| --- | --- |
| [`deploy/router/userdata.sh`](../deploy/router/userdata.sh) | first-boot script; the EC2 instance's user data |
| [`deploy/router/change-type.sh`](../deploy/router/change-type.sh) | changes the [size of the router](#router-sizes) and keeps the router running after a failure |
| [`deploy/router/iam-policy.json`](../deploy/router/iam-policy.json) | the router's only permission: read one SSM parameter |

The script carries no deployment value and no secret, so the same bytes work in
every deployment. Everything specific is in the parameter.

## 1. Choose the worker CIDRs

These are the CIDRs of the subnets your deployment's `[[aws.availability_zones]]`
entries use. Every one of them must be forwarded; a subnet that is configured as
a candidate but missing from this list becomes a launch that never registers.

## 2. Write the configuration parameter

As an operator with `ssm:PutParameter`, create one SecureString. The optional
WireGuard block is the same text you would put in `/etc/wireguard/wg0.conf`:

```json
{
  "worker_cidrs": ["192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24"],
  "wireguard_config": "[Interface]\nPrivateKey = <key>\nAddress = <address>\n\n[Peer]\nPublicKey = <peer>\nAllowedIPs = <what the router may reach>\nEndpoint = <peer>:<port>\n"
}
```

```sh
aws ssm put-parameter --region <region> --name /ci-burst/router/config \
  --type SecureString --value file://router-config.json
```

The key lives in the parameter, never in user data. `ec2:DescribeInstanceAttribute`
returns user data to anyone holding that permission, and a WireGuard private key
in it is a leaked credential. Rotate the key when you move from a hand-built
router to this component.

## 3. Create the identity

Replace the account, region and parameter name placeholders in
[`deploy/router/iam-policy.json`](../deploy/router/iam-policy.json), attach it to
an IAM role, and give the instance an instance profile for that role. Nothing
else — no launch, no tag, no terminate.

## 4. Launch the router

The instance needs:

- **a public IPv4 address on the instance**, so the router itself can reach the
  package mirrors and SSM. A default route to an internet gateway is not enough:
  without an associated public address the gateway drops the router's own
  traffic. A subnet that auto-assigns public addresses,
  `--associate-public-ip-address`, or an Elastic IP all satisfy this, and the
  launch below asks for the address explicitly;
- a security group that allows **all** inbound from every worker CIDR and all
  outbound — the same shape as the NAT-instance security group in the AWS
  documentation;
- **source/destination checking disabled**, or forwarded packets are dropped;
- the instance profile from step 3;
- the user data from this repository.

```sh
aws ec2 run-instances --region <region> \
  --image-id <debian-image> --instance-type t4g.nano \
  --subnet-id <router-subnet> --security-group-ids <router-sg> \
  --associate-public-ip-address \
  --iam-instance-profile Name=<router-profile> \
  --user-data file://deploy/router/userdata.sh \
  --tag-specifications 'ResourceType=instance,Tags=[{Key=Name,Value=ci-burst-router}]'
aws ec2 modify-instance-attribute --region <region> \
  --no-source-dest-check --instance-id <instance-id>
```

`t4g.nano` is enough only when the workers download little
([Network limit](#network-limit)). It is also one instance: a single point of
failure for every worker's egress. If that matters, run one router per
availability zone and point each candidate's route at the router in its own
zone.

## 5. Point the route table at it

Add, or replace, the default route in the route table the worker subnets use:

```sh
aws ec2 replace-route --region <region> --route-table-id <worker-route-table> \
  --destination-cidr-block 0.0.0.0/0 --network-interface-id <router-eni>
```

Record the previous target first. The route target is the router's **network
interface**, not its instance id.

## 6. Verify with one canary per candidate

A clean `check_prerequisites` is not proof; a registration is. For each
configured candidate, use an operator identity (the scaler policy allows only
tagged Spot launches), launch one instance from the pinned template into that
candidate's subnet and watch for its runner:

```sh
aws ec2 run-instances --region <region> \
  --launch-template LaunchTemplateId=<id>,Version=<version> \
  --subnet-id <candidate-subnet> \
  --tag-specifications 'ResourceType=instance,Tags=[{Key=Name,Value=ci-burst-net-canary}]'
```

Within about 40 seconds the worker must appear in the repository's runner list
as `burst-ip-<private-ip-dashed>`. Its console output is the diagnostic when it
does not: `STEP mount-options` followed by `STEP register` is a working path.
`Connect timeout on endpoint URL` is a symptom of an unreachable path, not
proof of one cause — a missing forwarding rule for that CIDR, source/destination
checking still enabled, a security group or network ACL that does not admit the
subnet, or a router with no internet path of its own all look the same from the
worker.

Terminate the canary when the test is done. The reaper does not manage it
because it carries no `ci-burst:managed` tag. It ends itself after its
lifetime, or, with a template version whose bootstrap has the claim window,
when that window passes without a job, about five minutes after it registers.

## 7. Prove it survives a reboot

The rules are a systemd unit, not a first-boot side effect. Reboot the instance
and confirm the tunnel and the rules return without logging in:

```sh
aws ec2 reboot-instances --region <region> --instance-ids <instance-id>
```

A reboot request is acknowledged, not completed, so wait for it to finish and
for the instance's status checks to pass again, then confirm from the console
output that the log begins at a new boot — if it still shows the previous boot,
the reboot has not happened and neither has the test. Then repeat the canary for
**every** configured candidate, not one: a router that cannot come back after a
reboot is a fleet that loses egress at the next host maintenance.

## 8. Replacing or removing the router

- **Replacing:** launch the replacement, disable its source/destination check,
  `replace-route` the default route to its interface, run the canaries, then
  stop and later terminate the old instance. Keep the old one stopped, not
  terminated, until both canaries pass. If the configuration has
  [`aws.router_instance_id`](configuration.md#router-instance-id), write the new id
  before you stop the old instance.
- **Removing:** point the route at whatever provides the path instead, delete
  the parameter and the role, remove `aws.router_instance_id` from the
  configuration, terminate the instance. Every worker keeps the
  configuration it started with, so nothing needs restarting.

## Cost and limits

The router has three cost parts. None of them is in the controller's tracked
cost:

- **The instance.** A `t4g.nano` runs all the time, so it is billed every
  hour, also when no worker runs.
- **The public IPv4 address.** AWS bills each AWS-provided public IPv4
  address per hour, also the address that the instance receives at launch.
  For a `t4g.nano`, this charge can be higher than the instance charge.
- **The forwarded traffic.** When a worker and the router are in different
  Availability Zones, AWS bills the traffic between them as regional data
  transfer. AWS bills it on both sides: once where the traffic leaves a zone
  and once where it enters the other zone. All the downloads of a job go
  through the router. With many short jobs, this charge can be larger than the
  router's own charges.

To reduce the cross-zone traffic, put the router in the zone where most
workers start. This does not remove the charge: the controller spreads a batch
across the candidate zones, so the workers in the other zones still send their
traffic across zones. To avoid this charge, keep every candidate in the
router's zone, or run one router in each candidate zone and route each
candidate subnet to the router in its own zone, as the section on the single
point of failure describes. Each router adds one instance and one public IPv4
address. Reduce the bytes first: a worker image
with warm package caches downloads less for each job, and that removes the
charge for those bytes in every design.

The router forwards new connections only from the configured worker CIDRs, and
the replies to them. It drops all other forwarded traffic, also a new connection
from the tunnel to a worker. It turns forwarding on only after the rules are in
place, so after a failure during boot it forwards nothing.

The router does not limit where a worker connects to, and it does not inspect or
log traffic. Limit the destinations behind the tunnel at the WireGuard peer: allow
the router's tunnel address to reach only the Forgejo address and port. To filter
internet traffic, use a firewall appliance in place of this router.

An existing router does not get a changed `userdata.sh`, because user data runs
only at the first boot. To get the change,
[replace the router](#8-replacing-or-removing-the-router).

### Network limit

A `t4g.nano` has a network baseline of 0.032 Gbit/s (32 Mbit/s) in each
direction, for all workers together. It can burst above that only while it has
network I/O credits. An instance gets the maximum credits at launch, bursts
typically for 5 to 60 minutes and earns credits while it uses less than its
baseline
([AWS: instance network bandwidth](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-instance-network-bandwidth.html)).
So this size is enough only when the workers download little: keep job
dependencies in the worker image.

At the limit, the router's CloudWatch `NetworkIn` stays flat near 1.2 GB per
5 minutes. Remedies, in this order:

1. Put the downloads in the [worker image](warm-image.md).
2. Run fewer workers at a time.
3. As a temporary measure,
   [replace the router](#8-replacing-or-removing-the-router) with a fresh
   instance of the same size. It starts with full credits. Existing connections
   break during the change.
4. Use a larger type only when measured traffic still needs it
   ([Router sizes](#router-sizes)).

### Router sizes

The baseline is the bandwidth that the type keeps without network I/O credits,
in each direction and for all workers together. The prices are on-demand Linux
prices for `eu-north-1`, read from the public AWS price list on 2026-12-25, for
730 hours and without tax. They do not include the public IPv4 address, the
disk or the traffic. Check the price for your region before you choose.

| Type | Baseline | USD per month |
|---|---|---|
| `t4g.nano` | 32 Mbit/s | 3.14 |
| `t4g.micro` | 64 Mbit/s | 6.28 |
| `t4g.small` | 128 Mbit/s | 12.56 |
| `t4g.medium` | 256 Mbit/s | 25.11 |
| `c6g.medium` | 500 Mbit/s | 26.64 |
| `c7g.medium` | 520 Mbit/s | 28.25 |
| `c8g.medium` | 520 Mbit/s | 31.06 |
| `c6gn.medium` | 1600 Mbit/s | 33.95 |

Choose a larger type when the router stays at its baseline after the downloads
went into the worker image. Every download then takes longer, and each worker is
billed for the time that it waits.

To change the type:

1. [Stop new workers](container.md#rollback), turn off the
   [scheduled image refresh](warm-image.md#scheduled-refresh) if you use it, and
   wait until no worker and no image builder runs. They have no network path while
   the router is stopped.
2. Run [`change-type.sh`](../deploy/router/change-type.sh) from the checkout, with
   your own AWS login. It refuses while another instance of the VPC is live or
   when the new type has another architecture. After a failure or an interruption
   it tries to start the router again, with the old type when the new one did not
   start. The last lines show the type and the state that AWS reports. If that start
   also fails, or the script was killed, start the instance by hand. The script
   refuses a router that does not run, also when it already has the new type.

   ```sh
   AWS_REGION=<region> deploy/router/change-type.sh <instance-id> t4g.micro
   ```

3. Start one worker as a test. Then admit new workers and turn on the image refresh
   again. The WireGuard and forwarding units start at boot, but the instance status
   does not prove the path.

The public address stays the same only when it is an Elastic IP address. The
script says when it changed.
