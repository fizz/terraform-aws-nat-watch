"""Is this NAT gateway really unused? The last look before a runbook deletes it.

The report can be days old when somebody presses the button. So this asks
CloudWatch again, up to now, and stops the run at the first byte. Everything
after it is a plain API call: see remove.tf.
"""

from datetime import UTC, datetime, timedelta

import boto3

HOURS_PER_MONTH = 720  # 30 days, so a monthly figure here is a 30-day figure
ADDRESS_PER_HOUR = 0.005  # a public IPv4 address costs this, used or not
METRICS = ("BytesInFromSource", "BytesInFromDestination")


def utc_now():
    return datetime.now(UTC)


def handler(event, context):
    nat_id, days = event["NatGatewayId"], int(event["IdleDays"])
    ec2 = boto3.client("ec2")
    found = ec2.describe_nat_gateways(NatGatewayIds=[nat_id])["NatGateways"]
    gateway = next((item for item in found if item["NatGatewayId"] == nat_id), None)
    if not gateway or gateway["State"] != "available":
        raise RuntimeError(f"{nat_id} is {gateway['State'] if gateway else 'gone'}, so nothing was deleted")
    if utc_now() - gateway["CreateTime"] < timedelta(days=days):
        raise RuntimeError(f"{nat_id} is too new to call unused: it is younger than {days} days")
    zones = zones_of(ec2, gateway)
    moved = bytes_through(nat_id, zones, days)
    if moved:
        raise RuntimeError(
            f"{nat_id} is in use: {moved:,.0f} bytes in the last {days} days. Nothing was deleted"
        )

    addresses = [item for item in gateway.get("NatGatewayAddresses", []) if item.get("AllocationId")]
    release = event["ReleaseAddresses"] == "true" and bool(addresses)
    cost = float(event["PricePerHour"]) * max(1, len(zones)) * HOURS_PER_MONTH
    return {
        # A step's output cannot be left out, and a loop needs a list.
        "Addresses": sorted({item["AllocationId"] for item in addresses}) if release else ["none"],
        "HasAddresses": "true" if release else "false",
        "Subject": f"Deleted {nat_id}: ${cost:,.2f} a month for nothing",
        "Message": "\n".join(
            [
                f"What it was: {nat_id} in {gateway['VpcId']}, a NAT gateway unused for {days} days.",
                f"Why it matters: it cost ${cost:,.2f} a month. That has stopped.",
                "What we did about it: somebody started the runbook. It looked once more, and deleted it.",
                *about_addresses(addresses, release),
                *about_routes(ec2, nat_id),
                "If it is in your Terraform, take it out there too, or the next apply makes a new one.",
                "",
                event["Introduction"],
            ]
        ),
    }


def zones_of(ec2, gateway):
    """The zones a regional gateway can be in. It reports its traffic only per zone."""
    if gateway.get("AvailabilityMode") != "regional" and gateway.get("SubnetId"):
        return []
    pages = ec2.get_paginator("describe_subnets").paginate(
        Filters=[{"Name": "vpc-id", "Values": [gateway["VpcId"]]}]
    )
    zones = {
        item["AvailabilityZone"]
        for page in pages
        for item in page["Subnets"]
        if item["VpcId"] == gateway["VpcId"]
    }
    zones |= {
        item["AvailabilityZone"]
        for item in gateway.get("NatGatewayAddresses", [])
        if item.get("AvailabilityZone")
    }
    if not zones:
        raise RuntimeError(f"no zones found for {gateway['NatGatewayId']}, so its traffic cannot be read")
    return sorted(zones)


def bytes_through(nat_id, zones, days):
    by_id = {"Name": "NatGatewayId", "Value": nat_id}
    places = [[by_id, {"Name": "AvailabilityZone", "Value": zone}] for zone in zones] or [[by_id]]
    queries = [
        {
            "Id": f"q{place}x{number}",
            "MetricStat": {
                "Metric": {"Namespace": "AWS/NATGateway", "MetricName": metric, "Dimensions": dimensions},
                "Period": 86400,
                "Stat": "Sum",
            },
        }
        for place, dimensions in enumerate(places)
        for number, metric in enumerate(METRICS)
    ]
    end, total, status = utc_now(), 0.0, {}
    pages = (
        boto3.client("cloudwatch")
        .get_paginator("get_metric_data")
        .paginate(MetricDataQueries=queries, StartTime=end - timedelta(days=days), EndTime=end)
    )
    for page in pages:
        for result in page["MetricDataResults"]:
            total += sum(result["Values"])
            status[result["Id"]] = result["StatusCode"]
    if len(status) < len(queries) or set(status.values()) != {"Complete"}:
        raise RuntimeError(f"CloudWatch did not return all the figures of {nat_id}. Nothing was deleted")
    return total


def about_addresses(addresses, release):
    if not addresses:
        return []
    names = ", ".join(item.get("PublicIp", item["AllocationId"]) for item in addresses)
    if release:
        return [f"Its public address {names} was released too, so take it off any allow list."]
    cost = ADDRESS_PER_HOUR * HOURS_PER_MONTH * len(addresses)
    return [f"Its public address {names} was kept, and still costs ${cost:,.2f} a month."]


def about_routes(ec2, nat_id):
    pages = ec2.get_paginator("describe_route_tables").paginate(
        Filters=[{"Name": "route.nat-gateway-id", "Values": [nat_id]}]
    )
    tables = sorted(
        table["RouteTableId"]
        for page in pages
        for table in page["RouteTables"]
        if any(route.get("NatGatewayId") == nat_id for route in table["Routes"])
    )
    if not tables:
        return []
    return [
        f"Still to do: these route tables point at it, so whatever starts there has no way out: "
        f"{', '.join(tables)}. Delete the route, or point it at another NAT gateway."
    ]
