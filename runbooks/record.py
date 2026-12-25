"""Is the alarm still on? Then record who uses the NAT gateway.

The gateway's metrics say how much. Only a flow log says who. investigate.py reads
this one 15 minutes later and deletes it.
"""

import json
from datetime import UTC, datetime, timedelta

import boto3
from botocore.exceptions import ClientError

NOTHING = "none"  # a step's output cannot be left out

# What to keep of each connection. investigate.py reads them in this order.
FIELDS = (
    "pkt-srcaddr",
    "pkt-dstaddr",
    "flow-direction",
    "bytes",
    "start",
    "end",
    "pkt-src-aws-service",
    "pkt-dst-aws-service",
)


def utc_now():
    return datetime.now(UTC)


def handler(event, context):
    found = {key: NOTHING for key in ("FlowLogId", "Problem", "Recorded", "Own")}
    found |= {"State": "over", "RecordingSince": str(int(utc_now().timestamp()))}
    alarm = read_alarm(event["Alarm"])
    if not alarm or alarm["StateValue"] != "ALARM":
        return found
    # It stopped and went off again. That started a run of its own, so this one
    # ends. The event has whole seconds, so it can be a moment older than the alarm.
    if alarm["StateTransitionedTimestamp"] > datetime.fromisoformat(event["Since"]) + timedelta(minutes=1):
        return found
    # A big transfer sets off both alarms at once. One message is enough.
    if event["Alarm"].endswith("-smoke"):
        fire = read_alarm(event["Alarm"].removesuffix("-smoke") + "-fire")
        if fire and fire["StateValue"] == "ALARM":
            return {**found, "State": "fire has it"}
    found["State"] = "burning"
    try:
        interfaces, own = places_of(gateway_of(alarm))
        # A regional gateway has no network interface of its own to record.
        found["Recorded"] = ",".join(interfaces) or gateway_of(alarm)
        found["Own"] = ",".join(own) or NOTHING
        found["FlowLogId"] = record(event, interfaces, gateway_of(alarm))
    except (ClientError, RuntimeError) as error:
        found["Problem"] = str(error)
    return found


def record(event, interfaces, nat_id):
    tags = {**json.loads(event["TagsJson"]), "NatWatch": event["Name"]}
    answer = boto3.client("ec2").create_flow_logs(
        ResourceType="NetworkInterface" if interfaces else "RegionalNatGateway",
        ResourceIds=interfaces or [nat_id],
        TrafficType="ALL",
        LogDestinationType="cloud-watch-logs",
        LogGroupName=event["LogGroup"],
        DeliverLogsPermissionArn=event["RecorderRoleArn"],
        LogFormat=" ".join(
            "${" + name + "}" for name in ["interface-id" if interfaces else "resource-id", *FIELDS]
        ),
        MaxAggregationInterval=60,
        TagSpecifications=[
            {
                "ResourceType": "vpc-flow-log",
                "Tags": [{"Key": key, "Value": value} for key, value in sorted(tags.items())],
            }
        ],
    )
    if not answer.get("FlowLogIds"):
        reasons = [f"{item['Error']['Code']}: {item['Error']['Message']}" for item in answer["Unsuccessful"]]
        raise RuntimeError("; ".join(reasons))
    return answer["FlowLogIds"][0]


def read_alarm(name):
    found = boto3.client("cloudwatch").describe_alarms(AlarmNames=[name])["MetricAlarms"]
    return found[0] if found else None


def gateway_of(alarm):
    for query in alarm["Metrics"]:
        for item in query.get("MetricStat", {}).get("Metric", {}).get("Dimensions", []):
            if item["Name"] == "NatGatewayId":
                return item["Value"]
    raise RuntimeError(f"{alarm['AlarmName']} does not watch a NAT gateway")


def places_of(nat_id):
    """The gateway's network interfaces and all its own addresses."""
    addresses = [
        address
        for gateway in boto3.client("ec2").describe_nat_gateways(NatGatewayIds=[nat_id])["NatGateways"]
        if gateway["NatGatewayId"] == nat_id
        for address in gateway.get("NatGatewayAddresses", [])
    ]
    interfaces = [item["NetworkInterfaceId"] for item in addresses if item.get("NetworkInterfaceId")]
    own = {item[key] for item in addresses for key in ("PrivateIp", "PublicIp") if item.get(key)}
    return sorted(set(interfaces)), sorted(own)
