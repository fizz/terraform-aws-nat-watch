# terraform-aws-nat-watch

Watches one AWS account and Region for VPC routes that work but cost money: S3 traffic through a NAT gateway, a NAT gateway in the wrong zone, a NAT gateway nobody uses. It adds the free endpoint to a new subnet, tells you who is behind a NAT gateway alarm, gives you the button that deletes an unused NAT gateway, and reports the rest.

The story behind it: [My NAT gateway was in perfect health and had never moved a byte](https://ferkakta.dev/put-out-alarms-not-fires/).

## What it catches

A new subnet gets a route table. The route table has a default route to a NAT gateway and no S3 gateway endpoint. Everything works. S3 answers, jobs finish, no alarm fires. Each GB of S3 traffic now costs $0.045 when it could cost nothing, and the first sign is a bill days later.

AWS describes this in two posts, [part 1](https://aws.amazon.com/blogs/publicsector/part-1-best-practices-for-reducing-cross-az-and-nat-gateway-charges-in-amazon-vpc/) and [part 2](https://aws.amazon.com/blogs/publicsector/part-2-best-practices-for-reducing-cross-az-charges-when-using-aws-transit-gateway/). In their example one job read 10 TB from S3 and added about $550 in network charges. The posts end in checklists. A checklist works on the day someone reads it. This module goes through it every day, and again a few minutes after anyone changes a subnet, a route, an endpoint or a NAT gateway.

| Rule | What it means | Severity |
|---|---|---|
| `missing-gateway-endpoint` | A subnet's default route is a NAT gateway, and its route table has no gateway endpoint for S3 or DynamoDB | medium; info if nothing runs in the subnet |
| `nat-cross-az` | A subnet in use sends its traffic to a NAT gateway in another zone | medium above the break-even volume, info below it |
| `nat-no-traffic` | A NAT gateway processed no bytes for 14 days | medium |
| `nat-no-used-subnet` | No subnet in use has a route to the NAT gateway | info |
| `lambda-outside-allowed-az` | A Lambda function can run in a zone you did not allow for its VPC | medium |
| `efs-missing-mount-target` | An EFS file system has no mount target in a zone where its VPC has subnets in use | medium |
| `tgw-attachment-missing-az` | A Transit Gateway attachment has no subnet in a zone where its VPC has subnets in use, so nothing there can reach the transit gateway | high |
| `tgw-appliance-mode` | Appliance mode is off on the attachment of a VPC that has Gateway Load Balancer endpoints | high if the attachment's subnets route to one, else medium |
| `gwlb-endpoint-other-az` | An attachment subnet routes to a Gateway Load Balancer endpoint in another zone | medium |
| `gwlb-cross-zone` | A Gateway Load Balancer has cross-zone load balancing on | medium |
| `watched-nat-gone` | A NAT gateway in `nat_gateways` does not exist, so its alarms say OK forever | medium |

Each finding has the rule, a severity, the resource id, one or two plain sentences, a suggested fix, and a monthly cost when there is something to base one on.

Zones are compared by AZ ID (`use1-az4`), never by name (`us-east-1a`). AWS maps the names differently in each account, so the same name can be two places.

## Usage

```hcl
module "nat_watch" {
  source  = "fizz/nat-watch/aws"
  version = "~> 1.0"

  managed_in = "https://github.com/your-org/infra/tree/main/network"

  emails         = ["network@example.com", "finops@example.com"]
  fire_topic_arn = aws_sns_topic.pager.arn

  nat_gateways = {
    main = { id = aws_nat_gateway.main.id }
  }
}
```

That creates the checker, an SNS topic, and two alarms for the NAT gateway: smoke and fire. AWS sends each address a confirmation email, and the address receives nothing until someone confirms it. [examples/complete](examples/complete/main.tf) shows every part.

**The change trigger needs CloudTrail.** API calls reach EventBridge only if a CloudTrail trail records management events in the Region. Without one, the daily check still runs. Set `check_on_change = false` if you have no trail.

### Run it by hand

The checker is one Python file that needs only boto3. It runs without the module, and by hand it writes nothing to AWS.

```console
$ python runbooks/nat_watch.py --region us-east-1
SEVERITY  RULE                      RESOURCE                  SCOPE     $/MONTH
medium    missing-gateway-endpoint  subnet-0123456789abcdef0  s3
medium    nat-no-traffic            nat-0123456789abcdef1               $32.40
info      nat-cross-az              nat-0123456789abcdef0     use1-az6  $0.90
...
Not checked: EFS file systems (access denied to elasticfilesystem:DescribeFileSystems and DescribeMountTargets)
```

The last line means that your own AWS sign-in could not read EFS, so the script skipped that check. The role that the module creates has this permission.

`--json` prints JSON. `--config` takes a file with the settings in the module's `config_json` output. The exit status is 0 when nothing was found, 1 for findings, and 2 for an error or anything that was not checked. Use Python 3.12 or later and a current boto3.

## Who is burning it

"Your NAT gateway processed 400 GB" is not something you can act on. So when an alarm goes off, a runbook finds out who it is before it writes to you. It records the gateway's traffic for 15 minutes with a flow log, deletes the flow log, and sends this:

```text
batch-worker-7 is burning $18.00 an hour: free S3 endpoint missing

What it is: batch-worker-7 (i-0abc, 10.0.1.5, subnet-0def) moves 400 GB an hour through nat-0123.
That is 97% of what the gateway carries, and 99% of it is S3 in this Region.
Why it matters: a NAT gateway charges $0.045 for every GB. This costs $18.00 an hour, or
$12,960 a month if nobody stops it. So far: $27.00 in 2 hours.
What to do about it: S3 is free through a gateway endpoint. rtb-0456 has none. This runbook adds it.
Its open connections to S3 drop once and have to retry, so pick the moment.

  Open this and press Execute:
  https://us-east-1.console.aws.amazon.com/systems-manager/automation/execute/...

Who to ask: Owner=data-team
```

The message comes about 20 minutes after the alarm. CloudWatch's own email comes first, in case the runbook can't run. If the traffic stopped in the meantime, the message says that it's over and what it cost.

The runbook then checks again for as long as the alarm stays on, and says who it is now:

| Alarm | Goes off above | Checks again |
|---|---|---|
| smoke | `nat_gb_per_hour`, 10 GB an hour | once a day |
| fire | ten times that | every 4 hours |

Change the times with `check_again_hours`. A quiet alarm costs nothing extra. The recording holds addresses and byte counts, never contents, and its log group keeps them for one day.

Send the fire alarms to something that interrupts a person, with `fire_topic_arn`. Without it they are one more email, and every plan warns you. A plan also warns you when only one address gets the alerts, because an inbox stops being read when its owner leaves.

Whoever gets an alert may never have heard of this module. `managed_in` is required for that reason: every message, alarm and runbook says what it is, which account it is in, and where the code that installed it lives.

## What it handles by itself

A new subnet with no free S3 or DynamoDB endpoint works perfectly, and pays a NAT gateway $0.045 a GB for traffic that costs nothing the other way. AWS tells of [one job that cost $550](https://aws.amazon.com/blogs/publicsector/part-1-best-practices-for-reducing-cross-az-and-nat-gateway-charges-in-amazon-vpc/) like that. So the module adds the endpoint, about 5 minutes after the subnet is made, and then tells you it did.

It does this only where nothing can break:

- Nothing at all is attached to any subnet on that route table. The change drops open connections, so there must be none. It looks again just before it acts.
- The endpoint that is already there lets everything through. One with a policy of its own can refuse a bucket that works today, so that one is left to you.
- The route has to show up before it says "handled".

Everything else is reported, with a link that opens the `<name>-add-endpoint` runbook filled in. Press Execute at a moment when a dropped S3 connection does no harm.

If the endpoint is in your Terraform, add the route table there too, or your next apply takes it out again. The message says so. To have everything reported and nothing changed, set `handle_new_subnets = false`.

## A NAT gateway nobody uses

It costs $32.40 for a 30-day month and does nothing for it. The report says so and gives you the button:

```text
[medium] nat-no-traffic nat-0123456789abcdef1 (about $32.40 a month)
  CloudWatch shows no bytes through nat-0123456789abcdef1 in vpc-0abc for the last 14 days.
  ...
  This does it for you. It looks once more first, and stops if anything went through.
    https://us-east-1.console.aws.amazon.com/systems-manager/automation/execute/nat-watch-remove-nat...
```

Only a person can start this one, because a released public address does not come back. The runbook asks CloudWatch again, up to that minute, and stops at the first byte. Then it deletes the gateway, waits until it's gone, releases its address, and sends you what it did and which route tables still point at it. To keep the address, set `ReleaseAddresses` to `false`.

If the gateway is in your Terraform, delete it there. If no role in your account may be able to delete a NAT gateway, set `offer_nat_removal = false`.

## If the traffic belongs there

Raise the limit for that gateway. The message tells you who it is and what it costs, and you decide that it's worth the money.

A second NAT gateway is almost never the fix. See [the arithmetic](#when-a-second-nat-gateway-is-worth-it).

## Fire drill

A new alarm that has never gone off is a guess. Set it off on purpose:

```hcl
fire_drill = true
```

Apply, and every NAT gateway alarm goes off, marked `FIRE DRILL`. The investigation runs too, and its message names whoever uses the gateway the most at that moment. It comes back every half an hour until you turn the drill off, because an alarm that is always on can't tell you about a real fire. When a message has reached somebody, set it back to `false` and apply again. The alarms go back to the real limits. Every plan warns you while the drill is on.

A gateway with a wrong id stays silent in a drill, because it has no data. The daily check reports it as `watched-nat-gone`. The drill does not tell you whether your limit is a good one.

## The NAT alarm adds two metrics

The usual advice is an alarm on `BytesOutToDestination`. That metric counts what you send out. AWS bills what the NAT gateway processes in both directions, and most NAT traffic is downloads: image pulls, package installs, reads from S3.

The metrics next to the bill, measured in two accounts:

| | Account 1 | Account 2 |
|---|---|---|
| `BytesInFromSource` (upload) | 7.7 GB | 6.9 GB |
| `BytesInFromDestination` (download) | 21.3 GB | 10.4 GB |
| **Sum** | **29.0 GB** | **17.3 GB** |
| **Billed `NatGateway-Bytes`** | **29.0 GB** | **17.3 GB** |
| Share that `BytesOutToDestination` saw | 27% | 40% |

So the alarm uses metric math: `BytesInFromSource` plus `BytesInFromDestination`, over an hour, in GB. The default smoke limit is 10 GB an hour, which is about $324 if it lasts a month. A NAT gateway that reports no data does not alarm.

**A regional NAT gateway needs its zones.** It reports each metric under `NatGatewayId` and `AvailabilityZone` together. An alarm that names only the gateway has no data and never fires. List the zones, by name:

```hcl
nat_gateways = {
  regional = {
    id                 = aws_nat_gateway.regional.id
    availability_zones = ["us-east-1a", "us-east-1b"]
  }
}
```

Include every zone the VPC uses. The alarm does not see a zone that is not in the list.

## When a second NAT gateway is worth it

Common advice is one NAT gateway in each zone. For cost alone, that is often wrong. In us-east-1 a second one costs $32.40 for a 30-day month before it carries a byte. Crossing a zone to reach the first costs $0.01/GB. The second pays for itself above **3,240 GB a month**.

`nat-cross-az` does that sum with your `prices`. Below the break-even it says that one NAT gateway is the cheaper choice, at `info`. Above it, it says `medium`.

The volume it uses is a ceiling. CloudWatch counts bytes for the whole NAT gateway, not for each subnet, so the finding says "up to". Measure one zone's share with VPC flow logs before you build anything. [terraform-aws-vpc-flow-logs](https://github.com/fizz/terraform-aws-vpc-flow-logs) keeps them. This module doesn't need it: it makes its own short recording, and only during an alarm. It tells you who is burning it now, and the logs tell you who did last month.

An alarm message can be exact, because it has the recording. When the machine it names is in another zone than the gateway, the message says what the crossing costs and how many hours at that speed would pay for a second gateway.

No runbook adds one. A gateway costs money every hour, the new address has to go on other people's allow lists, and moving the route drops open connections. Next to the $0.045/GB for processing, the crossing is the small part of the bill, so moving less comes first. Add it where your network is defined.

Cost is not the only reason to have two. If a zone must keep its internet access when another fails, it needs its own.

A regional NAT gateway in automatic mode extends itself to each zone that has network interfaces, so this rule skips it. In manual mode it is judged by the zones it has addresses in.

## What counts as in use

Several rules ask whether a subnet is in use. It is if it has an attached network interface that belongs to something of yours: an instance, a task, a pod, a function, a database. Interfaces that AWS puts there to receive traffic do not count: NAT gateways, load balancers, VPC endpoints and EFS mount targets.

Transit Gateway interfaces count for the NAT rules, because a central egress VPC sends other VPCs' traffic through them. They do not count for `missing-gateway-endpoint`, because a gateway endpoint serves only traffic that starts in its own VPC.

## Messages

You get a message when a finding is new, when it gets worse than it has been, and when it is resolved. You do not get the same list every day. The first run sends what it finds even when none of it needs a fix, and that tells you the email arrives. The full list is in the output of each run, which Systems Manager keeps for 30 days. The counts are in the `Findings` metric in the `NatWatch` namespace, by `Severity`.

To compare with the last run, the checker keeps one item in a small DynamoDB table. An SSM parameter would be simpler, but it stops at 4 KB, which is about 50 findings.

**Not checked is not clean.** If a call is denied, fails, or does not exist in your partition, the report says `Not checked:` with the reason. The findings that depend on it stay open. They are not reported as resolved. The `NotChecked` metric counts these.

**A runbook that fails says so.** No report looks the same as good news, so a run that fails or times out sends its own message.

**It knows when it is done.** After `idle_days` with no NAT gateway, Transit Gateway attachment, Gateway Load Balancer or EFS file system, it sends one last message: there is nothing left to watch, here is the link to the code to delete, and here is the ARN of everything it made, in case that code is gone. Everything it makes has the tag `NatWatch`. It stays while it provides `gateway_endpoints`, because removing the module would remove them. It waits that long because a parked environment is empty too. It does not delete itself, because your next apply would bring it back.

**Workloads that scale to zero.** A subnet with nothing in it looks unused. The checker remembers the worst severity of each open finding, so `missing-gateway-endpoint` on such a subnet is sent once, not every morning. Rules that look only at subnets in use (`nat-cross-az`, `nat-no-used-subnet`, `efs-missing-mount-target`, `tgw-attachment-missing-az`) do come and go with the workload. Set `notify_min_severity = "medium"` to drop the info ones, or use `ignore`.

To leave out a finding you accept:

```hcl
ignore = [
  { rule = "nat-cross-az", resource = "nat-0123456789abcdef0" },
  { rule = "gwlb-cross-zone", resource = "*" }, # everywhere
]
```

## Gateway endpoints

The module can create the missing endpoints. It is off by default, and it is the only thing the module can add to your network. Gateway endpoints have no charge.

```hcl
gateway_endpoints = {
  main = {
    vpc_id          = aws_vpc.main.id
    route_table_ids = aws_route_table.private[*].id
    services        = ["s3", "dynamodb"]
  }
}
```

**If you already have an endpoint for that service, do not use this.** AWS refuses a second one on the same route table. Do one of these instead:

- **The endpoint is in your Terraform.** Add the missing route table to its `route_table_ids`, or add an `aws_vpc_endpoint_route_table_association`. Use one way or the other for an endpoint, not both.
- **Nobody manages it.** Import it into this module. List every route table it has now as well as the new ones, because the apply removes any you leave out. Read the plan before you apply it: it must create and destroy nothing.

  ```hcl
  import {
    to = module.nat_watch.aws_vpc_endpoint.gateway["main-s3"]
    id = "vpce-0123456789abcdef0"
  }
  ```

Adding an endpoint changes the route to S3. Connections that are open at that moment can drop, and S3 then sees private addresses, so bucket policies that allow the NAT gateway's public IP stop matching. Check those policies first.

## Budgets

An alarm sees a bad hour. A budget sees a slow month. Both limits are in GB, not dollars:

```hcl
usage_budgets = {
  nat_gateway_gb = 2000
  cross_az_gb    = 5000
}
```

The module derives the usage type from the provider's Region: `USW2-NatGateway-Bytes` in us-west-2, plain `NatGateway-Bytes` in us-east-1. The codes come from [AWS Region billing codes](https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-region-billing-codes.html). Compare the `budget_usage_types` output with Cost Explorer, and set `nat_gateway_usage_types` or `cross_az_usage_types` if yours differ.

### GovCloud

GovCloud has no AWS Budgets, and `usage_budgets` is refused there at plan time. But GovCloud usage is on the bill of a commercial account, under its own Region code. So put the budget there, with a provider for that account:

```hcl
module "govcloud_budgets" {
  source    = "fizz/nat-watch/aws//modules/usage-budgets"
  version   = "~> 1.0"
  providers = { aws = aws.billing } # the commercial account that gets the bill

  usage_region   = "us-gov-east-1"
  nat_gateway_gb = 500
  emails         = ["finops@example.com"]
}
```

You need a sign-in for each side, and no role crosses from one partition to the other. AWS Budgets writes to `emails` directly, because it can't reach a topic in GovCloud. In an account that pays for several others, add `account_ids` with the commercial account paired with your GovCloud account. The GovCloud account id itself is not on the bill.

## What it costs to run

At us-east-1 list prices, about **$0.20 a month, plus $0.40 for each NAT gateway**.

| Part | A month |
|---|---|
| Two alarms for a NAT gateway | $0.10 for each metric: $0.40 zonal, $0.40 for each zone if regional |
| The daily check | $0.12: two runbook steps a day at $0.002 |
| Checks after a change | $0.002 for each network call that EventBridge sees, and $0.004 for each check |
| Four custom metrics | about $0.05 with one run a day, because they are prorated by the hour; at most $1.20 |
| DynamoDB, metric reads | cents |
| Budgets, gateway endpoints | nothing |

The checks are Systems Manager Automation runbooks that EventBridge starts. They run in AWS's network, so what they read and write never goes through your NAT gateway.

## What it does not do

- **By itself it changes one thing: it adds free gateway endpoints to route tables.** Only where [nothing can break](#what-it-handles-by-itself), and never with `handle_new_subnets = false`. It deletes a NAT gateway only when [a person starts that runbook](#a-nat-gateway-nobody-uses). It does not touch your other routes, load balancers or attachments. During an alarm it turns on one flow log of its own for 15 minutes, and deletes it.
- **It sees traffic only while an alarm is on.** The daily check reads routes and CloudWatch totals. When an alarm names a Kubernetes node, the pod behind it is yours to find: pods usually leave the VPC with their node's address.
- **One account, one Region.** Deploy a copy for each. Subnets shared from another account are left to the account that owns them.

Limits to know about:

- Only the IPv4 default route `0.0.0.0/0` counts for `missing-gateway-endpoint`. Two half-routes, or a default route through a transit gateway to a central NAT, are not followed. In a hub and spoke network each spoke still needs its own gateway endpoints, and this does not check that.
- An instance, task or pod can start in an empty subnet with no call that starts a check. The daily run finds it.
- The checker does not cover FSx, S3 Files mount targets, or the zones of interface endpoints.
- One Zone EFS file systems are skipped, because they can have only one mount target.
- It does not know which clients mount a file system or need the transit gateway. Those findings say "if", and `ignore` is there for them.
- Estimates use the prices you give, a 720-hour month, and 1 GB = 2^30 bytes.

## Other tools

These three are one-time audits. They are good at it, and they look at things this does not. Run one to clean up. Use this to hear about the next one.

- [aws-vpc-endpoint-audit](https://github.com/moveeeax/aws-vpc-endpoint-audit) goes much further into endpoints: interface endpoints that nothing can reach, private DNS turned off, open endpoint policies. Use it to review endpoints you have, or as a gate in CI.
- [aws-nat-gateway-audit](https://github.com/moveeeax/aws-nat-gateway-audit) lists NAT gateways with their cost, across many Regions at once, as a table, JSON or CSV. Use it for a one-time inventory, or for gateways that are nearly idle, not only those at zero.
- [crossaz](https://github.com/leegun2000/crossaz) looks inside an EKS cluster and finds which service-to-service paths are billed for crossing zones. This module cannot see that. Use it if your cross-AZ charge comes from Kubernetes.

AWS Compute Optimizer and Cost Optimization Hub also [recommend deleting unused NAT gateways](https://aws.amazon.com/blogs/aws-cloud-financial-management/announcing-unused-nat-gateway-recommendations-in-aws-compute-optimizer/). If you already read those, `nat-no-traffic` tells you nothing new.

## How a burst of changes becomes one check

One `terraform apply` can make dozens of network calls in a minute. Each one starts a small runbook that tries to take a turn, with a conditional write to the table. The first gets it, and starts a check that sleeps for 5 minutes. The rest find the turn taken and stop. The check gives the turn back before it reads anything, so a change made during the check starts another one.

## Inputs

| Name | Description | Default |
|---|---|---|
| `name` | Name for everything the module creates | `"nat-watch"` |
| `tags` | Tags for every resource | `{}` |
| `create_sns_topic` | Create the topic | `true` |
| `sns_topic_arn` | An existing topic, when `create_sns_topic` is false | `null` |
| `topic_kms_key_arn` | The key of an encrypted existing topic | `null` |
| `managed_in` | Where the code that installs this module lives, best as a link to the folder, for whoever gets the alert | required |
| `handle_new_subnets` | Add the free endpoint without asking where nothing runs yet | `true` |
| `emails` | Addresses subscribed to the created topic | `[]` |
| `nat_gateways` | NAT gateways to alarm on: `id`, `gb_per_hour`, `fire_gb_per_hour`, `availability_zones` | `{}` |
| `nat_gb_per_hour` | The smoke limit in GB an hour; fire is ten times this | `10` |
| `fire_topic_arn` | A louder topic for the fire alarms | `null` |
| `create_investigator` | Find out who is behind an alarm, and check again while it stays on | `true` |
| `check_again_hours` | Hours until the next check: `smoke`, `fire` | `24`, `4` |
| `fire_drill` | Set off every NAT gateway alarm on purpose | `false` |
| `create_checker` | Deploy the checker | `true` |
| `schedule_expression` | When it runs | `"cron(0 13 * * ? *)"` |
| `check_on_change` | Also run after a network change | `true` |
| `services` | Services that must have a gateway endpoint | `["s3", "dynamodb"]` |
| `idle_days` | Days without a byte before a NAT gateway is reported | `14` |
| `offer_nat_removal` | Create the runbook that deletes an unused NAT gateway, for a person to start | `true` |
| `prices` | `nat_gateway_hour`, `nat_gateway_gb`, `cross_az_gb`, in dollars | `0.045`, `0.045`, `0.01` |
| `lambda_allowed_az_ids` | VPC id to the AZ IDs where its functions belong | `{}` |
| `ignore` | Findings to leave out: `rule`, `resource` | `[]` |
| `notify_min_severity` | Lowest severity that sends a message | `"info"` |
| `gateway_endpoints` | Gateway endpoints to create: `vpc_id`, `route_table_ids`, `services` | `{}` |
| `usage_budgets` | Monthly GB limits | `{}` |

An existing topic needs a policy that lets `cloudwatch.amazonaws.com` and `events.amazonaws.com` publish, and `budgets.amazonaws.com` if you use budgets. The module does not edit the policy of a topic it did not create.

## Outputs

| Name | Description |
|---|---|
| `sns_topic_arn` | The topic everything reports to |
| `nat_alarm_names` | The NAT gateway alarms |
| `gateway_endpoint_ids` | The endpoints created |
| `budget_usage_types` | The usage types each budget counts |
| `runbook_names` | The runbooks. Each run keeps its output for 30 days, every finding included |
| `config_json` | The checker's settings, for `--config` |

## Requirements

Terraform 1.9 or later and the AWS provider 6.21 or later. ARNs follow the partition, so it works in GovCloud, except for budgets.

The tests use mocked providers and a fake AWS account. They need no credentials:

```sh
terraform init -backend=false
terraform test
uv run pytest
```

## License

MIT
