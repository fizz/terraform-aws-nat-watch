"""Find out who is behind a NAT gateway alarm, and only then write to anybody.

record.py turned on a flow log 15 minutes ago. This reads it, deletes it, writes one
message and starts the next check. While the alarm stays on, each check says what
changed since the last one.
"""

import ipaddress
import json
import math
import re
import time
from datetime import UTC, datetime, timedelta

import boto3
from botocore.exceptions import ClientError

GIB = 1024**3
HOURS_PER_MONTH = 720  # 30 days, so a monthly figure here is a 30-day figure
SUBJECT_LIMIT = 100
NOTHING = "none"  # a step's output cannot be left out
NOBODY = "nobody"
FREE = {"s3": "S3", "dynamodb": "DynamoDB"}
PASSED_ON = ("Alarm", "Since", "Again", "TopicArn", "DocumentVersion")

# The fields of the recording, in the order record.py asks for them.
FIELDS = (
    "place",
    "source",
    "destination",
    "way",
    "size",
    "begin",
    "finish",
    "source_service",
    "destination_service",
)


def utc_now():
    return datetime.now(UTC)


def read_alarm(name):
    found = boto3.client("cloudwatch").describe_alarms(AlarmNames=[name])["MetricAlarms"]
    return found[0] if found else None


def handler(event, context):
    if event["State"] == "over":
        return {"sent": NOTHING, "why": "the alarm stopped"}
    if event["State"] == "fire has it":
        come_back(event, event["Last"])
        return {"sent": NOTHING, "why": "the fire alarm of this gateway has it"}

    alarm = read_alarm(event["Alarm"])
    if not alarm:
        stop(event)
        return {"sent": NOTHING, "why": "the alarm is gone"}
    ec2, nat_id = boto3.client("ec2"), gateway_of(alarm)
    own = event["Own"].split(",")
    problem, rows = event["Problem"], []
    try:
        if event["FlowLogId"] != NOTHING:
            logs = ec2.describe_flow_logs(FlowLogIds=[event["FlowLogId"]])["FlowLogs"]
            if logs and logs[0].get("DeliverLogsStatus") == "FAILED":
                reason = logs[0].get("DeliverLogsErrorMessage", "no reason given")
                problem = f"the recording was not delivered: {reason}"
            rows = read_recording(event)
            rows = [row for row in rows if row["src"] not in own and row["dst"] not in own]
    finally:
        stop(event)

    gb, hours, rate_now = burned(alarm)
    story = {
        "event": event,
        "nat": nat_id,
        "price": float(event["PricePerGb"]),
        "gb": gb,
        "hours": hours,
        "rate": rate_now,
        "drill": event["Drill"] == "true",
        "partition": alarm["AlarmArn"].split(":")[1],
        "region": ec2.meta.region_name,
    }
    clients = who(rows, free_ranges(ec2)) if rows else []
    rate = sum(client["rate"] for client in clients)
    if story["drill"]:
        name, (subject, lines) = NOBODY, a_drill(ec2, story, clients, problem)
    elif problem == NOTHING and rate < alarm["Threshold"] / 10:
        name, (subject, lines) = NOBODY, it_is_over(ec2, story, clients)
    elif not clients:
        if problem == NOTHING:
            problem = "nothing went through the gateway while it was being recorded"
        name, (subject, lines) = NOBODY, nobody_named(story, problem)
    else:
        name, (subject, lines) = the_culprit(ec2, story, clients, rate)

    subject = subject[:SUBJECT_LIMIT]
    message = "\n".join([*lines, "", event["Introduction"]])
    boto3.client("sns").publish(TopicArn=event["TopicArn"], Subject=subject, Message=message)
    come_back(event, name)
    return {"sent": subject, "why": problem}


def gateway_of(alarm):
    for query in alarm["Metrics"]:
        for item in query.get("MetricStat", {}).get("Metric", {}).get("Dimensions", []):
            if item["Name"] == "NatGatewayId":
                return item["Value"]
    raise RuntimeError(f"{alarm['AlarmName']} does not watch a NAT gateway")


def stop(event):
    if event["FlowLogId"] == NOTHING:
        return
    try:
        answer = boto3.client("ec2").delete_flow_logs(FlowLogIds=[event["FlowLogId"]])
    except ClientError as error:
        if "NotFound" in error.response["Error"]["Code"]:
            return
        raise
    left = [item for item in answer.get("Unsuccessful", []) if "NotFound" not in item["Error"]["Code"]]
    if left:
        raise RuntimeError(f"{event['FlowLogId']} is still recording: {left[0]['Error']['Message']}")


def come_back(event, name):
    # aws:loop ends after 100 rounds. A fire can last longer than that.
    boto3.client("ssm").start_automation_execution(
        DocumentName=event["DocumentName"],
        DocumentVersion=event["DocumentVersion"],
        Parameters={
            **{key: [event[key]] for key in PASSED_ON},
            "Wait": [event["Again"]],
            "Last": [name],
        },
    )


def read_recording(event):
    places = event["Recorded"].split(",")
    query = "\n".join(
        [
            f'parse @message "{" ".join("*" for _ in FIELDS)}" as {", ".join(FIELDS)}',
            f"| filter place in [{', '.join(json.dumps(item) for item in places)}] and size > 0",
            "| stats sum(size) as moved, min(begin) as first, max(finish) as last by source as src, "
            "destination as dst, way as direction, source_service as src_service, "
            "destination_service as dst_service",
            "| sort moved desc",
            "| limit 10000",
        ]
    )
    logs = boto3.client("logs")
    query_id = logs.start_query(
        logGroupName=event["LogGroup"],
        startTime=int(event["RecordingSince"]),
        endTime=int(utc_now().timestamp()),
        queryString=query,
    )["queryId"]
    for _ in range(60):
        answer = logs.get_query_results(queryId=query_id)
        if answer["status"] == "Complete":
            return [{item["field"]: item["value"] for item in row} for row in answer["results"]]
        if answer["status"] not in ("Scheduled", "Running"):
            break
        time.sleep(2)
    raise RuntimeError(f"the query over the recording ended as {answer['status']}")


def burned(alarm):
    """GB and hours since an hour before the alarm, and GB an hour right now.

    The alarm counts by the hour on the clock, so 25 minutes can look like two hours.
    """
    start = alarm["StateTransitionedTimestamp"] - timedelta(hours=1)
    queries = [
        {**item, "MetricStat": {**item["MetricStat"], "Period": 300}} if "MetricStat" in item else item
        for item in alarm["Metrics"]
    ]
    pages = (
        boto3.client("cloudwatch")
        .get_paginator("get_metric_data")
        .paginate(
            MetricDataQueries=queries,
            StartTime=start,
            EndTime=utc_now(),
            ScanBy="TimestampDescending",
        )
    )
    values = [value for page in pages for result in page["MetricDataResults"] for value in result["Values"]]
    lately = values[1:4] or values  # the newest five minutes are not complete yet
    rate = sum(lately) / len(lately) * 12 if lately else 0
    return sum(values), max(1, round((utc_now() - start) / timedelta(hours=1))), rate


def free_ranges(ec2):
    """The addresses of S3 and DynamoDB in this Region, where a free endpoint reaches."""
    pages = ec2.get_paginator("describe_prefix_lists").paginate()
    return {
        service: [ipaddress.ip_network(cidr) for cidr in item["Cidrs"]]
        for page in pages
        for item in page["PrefixLists"]
        for service in FREE
        if item["PrefixListName"].endswith(f".{service}")
    }


def who(rows, ranges):
    """Every client with its GB an hour and where that goes, the biggest first."""
    seconds = max(60, max(int(row["last"]) for row in rows) - min(int(row["first"]) for row in rows))
    clients = {}
    for row in rows:
        out = row["direction"] == "ingress"  # into the gateway, so out of the client
        client, remote = (row["src"], row["dst"]) if out else (row["dst"], row["src"])
        service = row["dst_service"] if out else row["src_service"]
        rate = float(row["moved"]) / GIB / seconds * 3600
        found = clients.setdefault(client, dict(address=client, rate=0.0, goes_to=dict()))
        found["rate"] += rate
        target = where_to(remote, service, ranges)
        found["goes_to"][target] = found["goes_to"].get(target, 0.0) + rate
    return sorted(clients.values(), key=lambda client: -client["rate"])


def where_to(remote, service, ranges):
    address = ipaddress.ip_address(remote)
    for name, networks in ranges.items():
        if any(address in network for network in networks if network.version == address.version):
            return ("free", name)
    if service.lower() in FREE:
        return ("elsewhere", service.lower())
    if service in ("-", ""):
        return ("outside", remote)
    return ("aws", service)


# ---- say it --------------------------------------------------------------------


def the_culprit(ec2, story, clients, rate):
    event, price, worst = story["event"], story["price"], clients[0]
    person = describe(ec2, story["nat"], worst["address"])
    (kind, target), amount = max(worst["goes_to"].items(), key=lambda item: item[1])
    cause, advice = explain(ec2, story, person, kind, target)
    cost = f"${worst['rate'] * price:,.2f} an hour"
    so_far = f"${story['gb'] * price:,.2f}"
    if event["Last"] == person["name"]:
        subject = f"Still {person['name']}, {so_far} so far: {cause}"
    else:
        subject = f"{person['name']} is burning {cost}: {cause}"
    if len(subject) > SUBJECT_LIMIT - 12:  # the cause has to survive a long name
        subject = subject.replace(person["name"], person["name"][:30], 1)

    lines = [
        f"What it is: {person['long']} moves {size_text(worst['rate'])} an hour through {story['nat']}. "
        f"That is {worst['rate'] / rate:.0%} of what the gateway carries, and {amount / worst['rate']:.0%} "
        f"of it is {place_name(kind, target)}.",
        f"Why it matters: a NAT gateway charges ${price:g} for every GB. This costs {cost}, or "
        f"${worst['rate'] * price * HOURS_PER_MONTH:,.0f} a month if nobody stops it. "
        f"So far: {so_far} in {story['hours']} hour{'' if story['hours'] == 1 else 's'}.",
        *advice,
    ]
    # With the free endpoint this traffic never reaches the gateway, whatever the zone.
    if not cause.startswith("free "):
        lines += another_zone(ec2, story, person, worst["rate"])
    if person["ask"]:
        lines.append(f"Who to ask: {person['ask']}")
    if event["Last"] == person["name"]:
        lines.append("Nothing changed since the last message.")
    elif event["Last"] != NOBODY:
        lines.append(f"Last time it was {event['Last']}.")
    if len(clients) > 1:
        lines += ["", "The next ones:"]
        for client in clients[1:5]:
            other = describe(ec2, story["nat"], client["address"])
            (kind, target), _ = max(client["goes_to"].items(), key=lambda item: item[1])
            lines.append(
                f"  {other['name']}: {size_text(client['rate'])} an hour, "
                f"{money(client['rate'] * price)}, {place_name(kind, target)}"
            )
    return person["name"], (subject, [*lines, "", "This looks again later, and stops when the alarm does."])


def explain(ec2, story, person, kind, target):
    """The cause for the subject, and what to do about it."""
    todo = "What to do about it: "
    if kind == "free":
        table_id = person["table"]
        if table_id and not has_endpoint(ec2, person["vpc"], table_id, target):
            return f"free {FREE[target]} endpoint missing", how_to_fix(story, person, target)
        return f"{FREE[target]} in this Region", [
            f"{todo}{FREE[target]} is free through a gateway endpoint, in the VPC where the client runs. "
            "Check that VPC's route tables: this account cannot see one there that is missing it."
            if not table_id
            else f"{todo}{table_id} already has the free {FREE[target]} endpoint, so find out why this "
            "traffic does not take it. A route to the same addresses that is more specific wins."
        ]
    if kind == "elsewhere":
        return f"{FREE[target]} in another Region", [
            f"{todo}the free endpoint only reaches {FREE[target]} in {story['region']}. Keep a copy of the "
            "data here, or run the job where the data is."
        ]
    if kind == "aws":
        return f"to AWS {target}", [
            f"{todo}find out what it moves. Most AWS services have an interface endpoint, which costs less "
            "for each GB and something for every hour, so it pays off for traffic that keeps coming."
        ]
    return f"{target}, outside AWS", [
        f"{todo}no endpoint covers that address. Ask whether it has to move this much, this often, and "
        "keep a copy here if it is the same data every time."
    ]


def another_zone(ec2, story, person, rate):
    """When would a NAT gateway in the client's own zone be cheaper? The recording knows its speed."""
    event = story["event"]
    gateways = ec2.describe_nat_gateways(NatGatewayIds=[story["nat"]])["NatGateways"]
    home = gateways[0].get("SubnetId") if gateways else None
    if not home or not person["subnet"]:  # a regional gateway is in no single zone
        return []
    wanted = [home, person["subnet"]]
    zones = {
        item["SubnetId"]: item["AvailabilityZone"]
        for item in ec2.describe_subnets(Filters=[{"Name": "subnet-id", "Values": wanted}])["Subnets"]
    }
    here, there = zones.get(person["subnet"]), zones.get(home)
    if not here or not there or here == there:
        return []
    crossing, month = float(event["CrossZonePrice"]), float(event["NatHourPrice"]) * HOURS_PER_MONTH
    enough = month / crossing
    hours = math.ceil(enough / rate)
    text = (
        f"It also crosses a zone: {person['name']} is in {here} and the gateway in {there}. "
        f"That adds ${crossing:g} for every GB, or {money(rate * crossing)} an hour. "
        f"A second NAT gateway, in {here}, costs ${month:,.2f} a month "
        f"and pays for itself above {enough:,.0f} GB a month. "
    )
    if hours > HOURS_PER_MONTH:
        return [text + "At this speed it never gets there, so one gateway is cheaper."]
    return [
        f"{text}At this speed that takes {hours} hour{'' if hours == 1 else 's'}. "
        "If it runs longer than that every month, add one where your network is defined. "
        "There is no button for it: a gateway costs money every hour, and it changes the "
        "address that others see."
    ]


def how_to_fix(story, person, service):
    drops = f"Its open connections to {FREE[service]} drop once and have to retry, so pick the moment."
    todo = f"What to do about it: {FREE[service]} is free through a gateway endpoint. "
    todo += f"{person['table']} has none."
    document = story["event"]["FixDocument"]
    if document == NOTHING:
        return [f"{todo} Add one. {drops}"]
    values = {
        "VpcId": person["vpc"],
        "RouteTableIds": person["table"],
        "Services": service,
        "OnlyIfEmpty": "false",
    }
    command = " ".join(f"{key}={value}" for key, value in values.items())
    lines = [f"{todo} This runbook adds it. {drops}", ""]
    if story["partition"] == "aws":
        region = story["region"]
        lines += [
            "  Open this and press Execute:",
            f"  https://{region}.console.aws.amazon.com/systems-manager/automation/execute/{document}"
            f"?region={region}#" + "&".join(f"{key}={value}" for key, value in values.items()),
            "",
            "  Or run this:",
        ]
    lines += [
        f"  aws ssm start-automation-execution --document-name {document} "
        f"--region {story['region']} --parameters {command}",
        "",
    ]
    return lines


def a_drill(ec2, story, clients, problem):
    """No price and no blame. A drill proves that a message gets through, and that a name can be found."""
    lines = ["What it is: a fire drill. The alarm goes off whatever the traffic. Nothing is burning."]
    if clients:
        first = describe(ec2, story["nat"], clients[0]["address"])
        subject = f"it works. The busiest one right now is {first['name']}"
        lines.append(
            "Why it matters: this message got through, and it found who uses "
            f"{story['nat']} the most right now: "
            f"{first['long']}, at {size_text(clients[0]['rate'])} an hour. "
            "In a real one, this is who you would ask."
        )
    elif problem == NOTHING:
        subject = f"it works. Nobody is using {story['nat']} right now"
        lines.append(
            "Why it matters: this message got through. Nothing used the gateway in the 15 minutes it was "
            "recorded, so there was nobody to name."
        )
    else:
        subject = "the alarm works, but nobody could be named"
        lines.append(
            f"Why it matters: a real one could not name anybody either. The recording failed: {problem}"
        )
    lines.append(
        "What to do about it: set fire_drill = false and apply again. Until then the alarm stays on, so it "
        "cannot tell you about a real one."
    )
    return f"FIRE DRILL: {subject}", lines


def it_is_over(ec2, story, clients):
    cost = f"${story['gb'] * story['price']:,.2f}"
    lines = [
        f"What it was: {size_text(story['gb'])} went through {story['nat']} in {story['hours']} "
        f"hour{'' if story['hours'] == 1 else 's'}, and it stopped before anybody could be caught at it.",
        f"Why it matters: it cost {cost}. That is all it costs, unless it comes back.",
        "What we are doing about it: watching. If it comes back while this alarm is on, the next message "
        "says who it is.",
    ]
    if clients:
        first = describe(ec2, story["nat"], clients[0]["address"])
        lines.append(f"The biggest one left is {first['long']}, at {size_text(clients[0]['rate'])} an hour.")
    return f"Over by itself: {story['nat']} burned {cost}, nothing to do", lines


def nobody_named(story, problem):
    rate = story["rate"]
    cost = f"${rate * story['price']:,.2f} an hour"
    return f"{story['nat']} is burning {cost}, and nobody could be named", [
        f"What it is: {size_text(rate)} an hour goes through {story['nat']}.",
        f"Why it matters: that costs {cost}, or ${rate * story['price'] * HOURS_PER_MONTH:,.0f} a month if "
        "nobody stops it.",
        f"What to do about it: look for whoever moves it by hand. The recording did not work: {problem}",
    ]


def place_name(kind, target):
    if kind == "free":
        return f"{FREE[target]} in this Region"
    if kind == "elsewhere":
        return f"{FREE[target]} in another Region"
    return f"AWS {target}" if kind == "aws" else f"{target}, outside AWS"


def size_text(gb):
    for unit in ("GB", "MB", "KB"):
        if gb >= 1 or unit == "KB":
            return f"{gb:,.0f} {unit}" if gb >= 10 else f"{gb:,.{2 if unit == 'GB' else 1}f} {unit}"
        gb *= 1024


def money(dollars):
    return f"${dollars:,.2f}" if dollars >= 0.01 else "less than a cent"


def describe(ec2, nat_id, address):
    """Who has this address: the name a person would use, and where to find it."""
    person = {"name": address, "long": address, "ask": "", "vpc": "", "subnet": "", "table": ""}
    pages = ec2.get_paginator("describe_network_interfaces").paginate(
        Filters=[{"Name": "addresses.private-ip-address", "Values": [address]}]
    )
    found = [item for page in pages for item in page["NetworkInterfaces"]]
    gateways = ec2.describe_nat_gateways(NatGatewayIds=[nat_id])["NatGateways"]
    home = gateways[0]["VpcId"] if gateways else ""
    # Two VPCs can use the same address. The gateway's own VPC wins, and nobody guesses.
    found = [item for item in found if item["VpcId"] == home] or found
    if len(found) != 1:
        return person
    interface = found[0]
    tags = {item["Key"]: item["Value"] for item in interface.get("TagSet", [])}
    description, details = interface.get("Description", ""), [address]
    instance_id = interface.get("Attachment", {}).get("InstanceId")
    function = re.match(
        r"AWS Lambda VPC ENI-(.+?)(-[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12})?$", description
    )
    if instance_id:
        for page in ec2.get_paginator("describe_instances").paginate(InstanceIds=[instance_id]):
            for item in [instance for group in page["Reservations"] for instance in group["Instances"]]:
                if item["InstanceId"] == instance_id:
                    tags.update({tag["Key"]: tag["Value"] for tag in item.get("Tags", [])})
        name = tags.get("Name") or instance_id
        details.insert(0, instance_id)
    elif function:
        name = function.group(1)
        details.insert(0, "Lambda function")
    else:
        name = tags.get("aws:ecs:serviceName") or tags.get("Name") or description or address
        details.insert(0, interface["NetworkInterfaceId"])
        if description and description != name:
            details.insert(0, description)
    owners = ("owner", "team", "contact", "project", "service", "application")
    subnet_id = interface["SubnetId"]
    return {
        "name": name,
        "long": f"{name} ({', '.join([*details, subnet_id])})",
        "ask": ", ".join(f"{key}={value}" for key, value in sorted(tags.items()) if key.lower() in owners),
        "vpc": interface["VpcId"],
        "subnet": subnet_id,
        "table": table_of(ec2, interface["VpcId"], subnet_id),
    }


def table_of(ec2, vpc_id, subnet_id):
    """The subnet's own route table, or the VPC's main one."""
    main = ""
    pages = ec2.get_paginator("describe_route_tables").paginate(
        Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]
    )
    for table in [item for page in pages for item in page["RouteTables"] if item["VpcId"] == vpc_id]:
        for association in table.get("Associations", []):
            if association.get("SubnetId") == subnet_id:
                return table["RouteTableId"]
            if association.get("Main"):
                main = table["RouteTableId"]
    return main


def has_endpoint(ec2, vpc_id, table_id, service):
    pages = ec2.get_paginator("describe_vpc_endpoints").paginate(
        Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]
    )
    return any(
        item["VpcEndpointType"] == "Gateway"
        and item["ServiceName"].endswith(f".{service}")
        and table_id in item.get("RouteTableIds", [])
        for page in pages
        for item in page["VpcEndpoints"]
    )
