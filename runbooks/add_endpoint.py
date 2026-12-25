"""Add the free gateway endpoint that a route table is missing, and say so.

The checker starts this for route tables with nothing behind them, where no
connection can break. A person can start it for any route table.
"""

import json
import time

import boto3

SUBJECT_LIMIT = 100


def handler(event, context):
    ec2 = boto3.client("ec2")
    vpc_id, wanted = event["VpcId"], sorted(set(event["RouteTableIds"]))
    here = [{"Name": "vpc-id", "Values": [vpc_id]}]
    tables = {
        item["RouteTableId"]: item
        for item in pages(ec2, "describe_route_tables", "RouteTables", here)
        if item["VpcId"] == vpc_id
    }
    strangers = [table_id for table_id in wanted if table_id not in tables]
    if strangers:
        raise ValueError(f"{', '.join(strangers)} is not a route table of {vpc_id}")
    subnets = [
        item["SubnetId"]
        for item in pages(ec2, "describe_subnets", "Subnets", here)
        if item["VpcId"] == vpc_id and table_of(item["SubnetId"], tables) in wanted
    ]

    todo, reasons = [], []
    endpoints = pages(ec2, "describe_vpc_endpoints", "VpcEndpoints", here)
    for service in sorted(set(event["Services"])):
        found = [
            item
            for item in endpoints
            if item["VpcId"] == vpc_id
            and item["VpcEndpointType"] == "Gateway"
            and item["ServiceName"].rsplit(".", 1)[-1] == service
            and item.get("State", "").lower() in ("available", "pending")
        ]
        covered = {table_id for item in found for table_id in item.get("RouteTableIds", [])}
        missing = [table_id for table_id in wanted if table_id not in covered]
        if not missing:
            continue
        if found and not lets_everything_through(found[0]):
            reasons.append(
                f"{found[0]['VpcEndpointId']} has a policy of its own, so it can refuse {service} requests "
                "that work today. Read the policy first."
            )
            continue
        todo.append((service, missing, found[0]["VpcEndpointId"] if found else None))

    if todo and event["OnlyIfEmpty"] == "true":
        moved_in = [
            item["NetworkInterfaceId"]
            for item in pages(ec2, "describe_network_interfaces", "NetworkInterfaces", here)
            if item["SubnetId"] in subnets
        ]
        if moved_in:
            reasons.append(
                f"{', '.join(moved_in[:5])} runs there now, and the change drops its open connections to "
                f"{' and '.join(service for service, _, _ in todo)}. Run this again with OnlyIfEmpty false "
                "at a good moment."
            )
            todo = []

    added, created = [], []
    for service, missing, endpoint_id in todo:
        if endpoint_id:
            ec2.modify_vpc_endpoint(VpcEndpointId=endpoint_id, AddRouteTableIds=missing)
        else:
            tags = {"Name": f"{event['Name']}-{service}", **json.loads(event["TagsJson"])}
            endpoint_id = ec2.create_vpc_endpoint(
                VpcId=vpc_id,
                VpcEndpointType="Gateway",
                ServiceName=f"com.amazonaws.{ec2.meta.region_name}.{service}",
                RouteTableIds=missing,
                TagSpecifications=[
                    {
                        "ResourceType": "vpc-endpoint",
                        "Tags": [{"Key": key, "Value": value} for key, value in sorted(tags.items())],
                    }
                ],
            )["VpcEndpoint"]["VpcEndpointId"]
            created.append(endpoint_id)
        wait_for_routes(ec2, endpoint_id, missing)
        added += [(service, table_id, endpoint_id) for table_id in missing]

    if added or reasons:
        subject, message = write(event, added, created, reasons, subnets)
        boto3.client("sns").publish(
            TopicArn=event["TopicArn"], Subject=subject[:SUBJECT_LIMIT], Message=message
        )
    return {"added": [f"{service} {table_id}" for service, table_id, _ in added], "not_added": reasons}


def pages(ec2, operation, key, filters):
    return [item for page in ec2.get_paginator(operation).paginate(Filters=filters) for item in page[key]]


def table_of(subnet_id, tables):
    """The subnet's own route table, or the VPC's main one."""
    main = None
    for table_id, table in tables.items():
        for association in table.get("Associations", []):
            if association.get("SubnetId") == subnet_id:
                return table_id
            if association.get("Main"):
                main = table_id
    return main


def lets_everything_through(endpoint):
    """True for the policy AWS writes when nobody gives one."""
    statements = json.loads(endpoint.get("PolicyDocument") or "{}").get("Statement", [])
    return bool(statements) and all(
        item.get("Effect") == "Allow"
        and item.get("Principal") in ("*", {"AWS": "*"})
        and item.get("Action") == "*"
        and item.get("Resource") == "*"
        and not item.get("Condition")
        for item in statements
    )


def wait_for_routes(ec2, endpoint_id, table_ids):
    """The API answers before the route is there. Nothing is handled until it is."""
    without = table_ids
    for _ in range(12):
        tables = ec2.describe_route_tables(RouteTableIds=table_ids)["RouteTables"]
        without = [
            table["RouteTableId"]
            for table in tables
            if table["RouteTableId"] in table_ids
            and not any(
                route.get("GatewayId") == endpoint_id and route.get("State") == "active"
                for route in table["Routes"]
            )
        ]
        if not without:
            return
        time.sleep(5)
    raise RuntimeError(f"{endpoint_id} was asked to serve {', '.join(without)}, but the route is not there")


def write(event, added, created, reasons, subnets):
    """What it is, why it matters, and what is being done about it."""
    where = ", ".join(sorted(set(event["RouteTableIds"])))
    affected = ", ".join(subnets[:10]) or "no subnet yet"
    price = f"${float(event['PricePerGb']):g}"
    lines = []
    if added:
        services = " and ".join(sorted({service for service, _, _ in added}))
        subject = f"Handled: {where} had no free {services} endpoint"
        lines += [
            f"What it was: {where} had no gateway endpoint for {services}. It serves {affected}.",
            f"Why it matters: everything there would have reached {services} through a NAT gateway, at "
            f"{price} a GB. Nothing fails when that happens. You find out from the bill.",
            "What we did about it: added the endpoint, which is free. The routes are in place.",
            "",
            *[f"  {service}: {table_id} now uses {endpoint_id}" for service, table_id, endpoint_id in added],
            "",
        ]
        old = sorted({endpoint_id for _, _, endpoint_id in added} - set(created))
        if old:
            lines.append(
                f"If {', '.join(old)} is in your Terraform, add {where} to its route tables. "
                "Without that, the next apply takes it out again."
            )
        if created:
            lines.append(
                f"{', '.join(created)} is new and in nobody's Terraform. Import it, or leave it: it is free."
            )
    else:
        subject = f"Not handled, needs you: {where} has no free endpoint"
        lines += [
            f"What it is: {where} has no gateway endpoint for {' or '.join(sorted(event['Services']))}. "
            f"It serves {affected}.",
            f"Why it matters: that traffic goes through a NAT gateway, at {price} a GB. The endpoint "
            "is free.",
        ]
    lines += [f"What we left alone: {reason}" for reason in reasons]
    return subject, "\n".join([*lines, "", event["Introduction"]])
