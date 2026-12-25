"""Find the VPC routes that cost money without breaking anything.

Runs two ways from this one file:

  * as an SSM Automation runbook in terraform-aws-nat-watch: every day, and after
    a change to subnets, routes, endpoints or NAT gateways. It returns the
    findings, publishes a metric, and sends a message only when the set of
    findings changes.
  * by hand: python nat_watch.py --region us-east-1

It reads AWS and reports. It never changes a route, a NAT gateway, a load
balancer or an attachment. Zones are compared by AZ ID (use1-az4), never by AZ
name (us-east-1a), because each account maps the names to different places.
"""

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
from botocore.config import Config as ClientConfig
from botocore.exceptions import BotoCoreError, ClientError, EndpointConnectionError

SEVERITIES = ("info", "medium", "high")
HOURS_PER_MONTH = 720  # 30 days, so a monthly figure here is a 30-day figure
DAYS_PER_MONTH = 30
GIB = 1024**3


def utc_now():
    return datetime.now(UTC)


@dataclass(frozen=True)
class Config:
    services: tuple = ("s3", "dynamodb")
    idle_days: int = 14
    # us-east-1 list prices, in dollars.
    nat_hourly_price: float = 0.045
    nat_gb_price: float = 0.045
    cross_az_gb_price: float = 0.01
    lambda_allowed_az_ids: dict = field(default_factory=dict)  # VPC id -> AZ IDs

    ignore: tuple = ()  # {"rule": ..., "resource": ...}; resource "*" is every resource
    notify_min_severity: str = "info"
    watched_nat_gateways: tuple = ()  # the ids that have an alarm
    managed_in: str = "the code that installed this"
    makes_endpoints: bool = False  # deleting the module would delete them

    @classmethod
    def from_dict(cls, values):
        unknown = sorted(set(values) - {item.name for item in fields(cls)})
        if unknown:
            raise ValueError(f"unknown setting: {', '.join(unknown)}")
        config = cls(
            **{name: tuple(value) if isinstance(value, list) else value for name, value in values.items()}
        )
        if config.idle_days < 1:
            raise ValueError("idle_days must be 1 or more")
        if config.cross_az_gb_price <= 0:
            raise ValueError("cross_az_gb_price must be above 0")
        if config.notify_min_severity not in SEVERITIES:
            raise ValueError(f"notify_min_severity must be one of {', '.join(SEVERITIES)}")
        for entry in config.ignore:
            if set(entry) != {"rule", "resource"} or entry["rule"] not in CHECKS:
                raise ValueError(f"ignore entries need a known rule and a resource, not {entry}")
        return config

    def ignores(self, rule, resource):
        return any(entry["rule"] == rule and entry["resource"] in (resource, "*") for entry in self.ignore)

    @property
    def nat_month(self):
        """What one NAT gateway costs for a month in one AZ before it carries a byte."""
        return self.nat_hourly_price * HOURS_PER_MONTH

    @property
    def break_even_gb(self):
        """Monthly cross-AZ volume at which a second NAT gateway pays for itself."""
        return self.nat_month / self.cross_az_gb_price


@dataclass(frozen=True)
class Finding:
    rule: str
    severity: str
    resource: str
    message: str
    fix: str
    scope: str = ""  # what tells two findings on one resource apart: a service, an AZ ID
    monthly_cost: float | None = None
    # Set when the module can fix it with nobody watching: the VPC and the route table.
    safe_fix: tuple = ()
    # The runbook a person can start for it, its parameters, and what to know first.
    press: tuple = ()

    @property
    def key(self):
        """What makes this the same finding tomorrow. The severity and the figures can move."""
        return "|".join((self.rule, self.resource, self.scope))


@dataclass(frozen=True)
class NotChecked:
    """Something this run could not judge. Reported, so that it never looks clean."""

    what: str
    why: str
    rules: tuple = ()
    resource: str = ""  # empty means the whole rule was not checked


@dataclass
class Report:
    account: str
    region: str
    findings: list = field(default_factory=list)
    not_checked: list = field(default_factory=list)
    ignored: int = 0
    # True when there is nothing here that any check looks at, None when that could not be read.
    nothing_left: bool | None = False

    def count(self, severity):
        return sum(item.severity == severity for item in self.findings)


@dataclass(frozen=True)
class Traffic:
    """What one NAT gateway processed: upload plus download, which is what AWS bills."""

    total_bytes: float
    days: float

    @property
    def monthly_gb(self):
        return self.total_bytes / GIB / self.days * DAYS_PER_MONTH


# ---------------------------------------------------------------------------
# Reading AWS
# ---------------------------------------------------------------------------


class Unavailable(Exception):
    """A source of data that could not be read. Its argument names the source that failed first."""


@dataclass(frozen=True)
class Source:
    what: str
    action: str
    load: Callable


class Account:
    """One account and Region. Each source is read once, and every failure is kept."""

    def __init__(self, session, config, now):
        self.session = session
        self.region = session.region_name
        self.config = config
        self.now = now
        self.clients = {}
        self.id = self.client("sts").get_caller_identity()["Account"]
        self.loaded = {}
        self.reasons = {}  # source -> why it could not be read
        self.blamed = {}  # source -> the source whose failure stopped it, often itself

    def client(self, service):
        # Standard retries absorb throttling. The short timeouts matter where a
        # service does not exist: the call must fail in seconds, not minutes.
        if service not in self.clients:
            settings = ClientConfig(
                retries={"mode": "standard", "max_attempts": 5}, connect_timeout=5, read_timeout=30
            )
            self.clients[service] = self.session.client(service, config=settings)
        return self.clients[service]

    def pages(self, service, operation, key, **params):
        paginator = self.client(service).get_paginator(operation)
        return [item for page in paginator.paginate(**params) for item in page.get(key, [])]

    def get(self, name):
        if name in self.blamed:
            raise Unavailable(self.blamed[name])
        if name not in self.loaded:
            source = SOURCES[name]
            try:
                self.loaded[name] = source.load(self)
            except Unavailable as error:  # built on another source, and that one failed
                self.blamed[name] = error.args[0]
                raise
            except Exception as error:  # any failure is reported, none ends the run
                self.reasons[name] = reason(error, source.action, self.region)
                self.blamed[name] = name
                raise Unavailable(name) from error
        return self.loaded[name]

    def failure(self, name):
        """The source to blame when this one cannot be read, or None when it can."""
        try:
            self.get(name)
        except Unavailable as error:
            return error.args[0]
        return None


def reason(error, action, region):
    if isinstance(error, ClientError):
        code = error.response.get("Error", {}).get("Code", "")
        text = error.response.get("Error", {}).get("Message", "")
        if "AccessDenied" in code or "Unauthorized" in code:
            return f"access denied to {action}"
        if code in ("InvalidAction", "UnknownOperationException", "UnsupportedOperation", "OptInRequired"):
            return f"{action} is not available in {region}: {code}"
        return f"{action} failed: {code} {text}".strip()
    if isinstance(error, EndpointConnectionError):
        return f"no endpoint for {action} answered in {region}; the service may not exist in this partition"
    if isinstance(error, (BotoCoreError, Incomplete)):
        return f"{action} failed: {error}"
    return f"{action} gave data this version cannot read: {type(error).__name__}: {error}"


def load_subnets(account):
    return {item["SubnetId"]: item for item in account.pages("ec2", "describe_subnets", "Subnets")}


def load_every_nat(account):
    """In any state. AWS lists a deleted gateway for about an hour more."""
    return account.pages("ec2", "describe_nat_gateways", "NatGateways")


def load_nat_gateways(account):
    found = account.get("every_nat")
    return {item["NatGatewayId"]: item for item in found if item.get("State") == "available"}


def load_endpoints(account):
    found = account.pages("ec2", "describe_vpc_endpoints", "VpcEndpoints")
    return [item for item in found if item.get("State", "").lower() in ("available", "pending")]


def load_attachments(account):
    found = account.pages("ec2", "describe_transit_gateway_vpc_attachments", "TransitGatewayVpcAttachments")
    return [
        item
        for item in found
        if item["State"] in ("available", "modifying", "pending")
        and item.get("VpcOwnerId", account.id) == account.id
    ]


def load_mount_targets(account):
    """Every mount target, with the file system it belongs to."""
    pairs = []
    for system in account.pages("efs", "describe_file_systems", "FileSystems"):
        targets = account.pages(
            "efs", "describe_mount_targets", "MountTargets", FileSystemId=system["FileSystemId"]
        )
        pairs += [(system, item) for item in targets if item["LifeCycleState"] in ("available", "creating")]
    return pairs


def load_gateway_balancers(account):
    """Gateway Load Balancer ARN -> its attributes."""
    client = account.client("elbv2")
    attributes = {}
    for item in account.pages("elbv2", "describe_load_balancers", "LoadBalancers"):
        if item["Type"] == "gateway":
            arn = item["LoadBalancerArn"]
            answer = client.describe_load_balancer_attributes(LoadBalancerArn=arn)
            attributes[arn] = {pair["Key"]: pair["Value"] for pair in answer["Attributes"]}
    return attributes


class Incomplete(Exception):
    """CloudWatch answered, but not with all of the data."""


NAT_NAMESPACE = "AWS/NATGateway"

# AWS bills a NAT gateway for every byte it processes in either direction. These
# two metrics add up to the billed NatGateway-Bytes. BytesOutToDestination, the
# metric most guides use, counts uploads only and misses every download.
NAT_BILLED_METRICS = ("BytesInFromSource", "BytesInFromDestination")


def load_nat_traffic(account):
    gateways = account.get("nat_gateways")
    end = account.now.replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(days=account.config.idle_days)
    queries, owners = [], {}
    for nat_id, gateway in gateways.items():
        for dimensions in nat_dimensions(gateway, account):
            for metric in NAT_BILLED_METRICS:
                query_id = f"q{len(queries)}"
                owners[query_id] = nat_id
                queries.append(
                    {
                        "Id": query_id,
                        "MetricStat": {
                            "Metric": {
                                "Namespace": NAT_NAMESPACE,
                                "MetricName": metric,
                                "Dimensions": dimensions,
                            },
                            "Period": 86400,
                            "Stat": "Sum",
                        },
                    }
                )

    totals = dict.fromkeys(gateways, 0.0)
    for first in range(0, len(queries), 500):  # GetMetricData takes 500 queries a call
        results = account.pages(
            "cloudwatch",
            "get_metric_data",
            "MetricDataResults",
            MetricDataQueries=queries[first : first + 500],
            StartTime=start,
            EndTime=end,
        )
        status = {}
        for result in results:
            totals[owners[result["Id"]]] += sum(result["Values"])
            status[result["Id"]] = result["StatusCode"]  # PartialData until a query's last page
        unfinished = sorted(set(status.values()) - {"Complete"})
        if unfinished or not status:
            raise Incomplete(f"CloudWatch returned {', '.join(unfinished) or 'no results'}")

    return {
        nat_id: Traffic(totals[nat_id], observed_days(gateway, account))
        for nat_id, gateway in gateways.items()
    }


def is_regional(gateway):
    # Only a zonal gateway sits in a subnet. An older boto3 drops AvailabilityMode, so look at both.
    return gateway.get("AvailabilityMode") == "regional" or not gateway.get("SubnetId")


def nat_dimensions(gateway, account):
    """The dimension sets that together hold all of one gateway's traffic.

    A regional NAT gateway reports only per AZ, under two dimensions. Asking by
    NatGatewayId alone returns nothing, which would read as an idle gateway.
    """
    by_id = {"Name": "NatGatewayId", "Value": gateway["NatGatewayId"]}
    if not is_regional(gateway):
        return [[by_id]]
    # It also shrinks out of zones, so ask for every zone the VPC has a subnet in.
    zones = {item["AvailabilityZone"] for item in live_addresses(gateway) if "AvailabilityZone" in item}
    zones |= {
        item["AvailabilityZone"]
        for item in account.get("subnets").values()
        if item["VpcId"] == gateway["VpcId"]
    }
    return [[by_id, {"Name": "AvailabilityZone", "Value": zone}] for zone in sorted(zones)]


def live_addresses(gateway):
    gone = ("failed", "disassociating", "unassigning")
    return [item for item in gateway.get("NatGatewayAddresses", []) if item.get("Status") not in gone]


def nat_zone_ids(gateway, account):
    """The AZ IDs a NAT gateway works in."""
    subnets = account.get("subnets")
    if not is_regional(gateway):
        subnet = subnets.get(gateway.get("SubnetId"))
        return {subnet["AvailabilityZoneId"]} if subnet else set()
    names = {item["AvailabilityZone"]: item["AvailabilityZoneId"] for item in subnets.values()}
    zones = {
        item.get("AvailabilityZoneId") or names.get(item.get("AvailabilityZone"))
        for item in live_addresses(gateway)
    }
    return zones - {None}


def observed_days(gateway, account):
    """Days of traffic behind the figure. A new gateway has fewer than the window."""
    age = (account.now - gateway["CreateTime"]).total_seconds() / 86400
    return min(max(age, 1.0), float(account.config.idle_days))


SOURCES = {
    "subnets": Source("subnets", "ec2:DescribeSubnets", load_subnets),
    "route_tables": Source(
        "route tables",
        "ec2:DescribeRouteTables",
        lambda account: account.pages("ec2", "describe_route_tables", "RouteTables"),
    ),
    "interfaces": Source(
        "network interfaces",
        "ec2:DescribeNetworkInterfaces",
        lambda account: account.pages("ec2", "describe_network_interfaces", "NetworkInterfaces"),
    ),
    "every_nat": Source("NAT gateways", "ec2:DescribeNatGateways", load_every_nat),
    "nat_gateways": Source("NAT gateways", "ec2:DescribeNatGateways", load_nat_gateways),
    "nat_traffic": Source("NAT gateway traffic", "cloudwatch:GetMetricData", load_nat_traffic),
    "endpoints": Source("VPC endpoints", "ec2:DescribeVpcEndpoints", load_endpoints),
    "functions": Source(
        "Lambda functions",
        "lambda:ListFunctions",
        lambda account: account.pages("lambda", "list_functions", "Functions"),
    ),
    "mount_targets": Source(
        "EFS file systems",
        "elasticfilesystem:DescribeFileSystems and DescribeMountTargets",
        load_mount_targets,
    ),
    "attachments": Source(
        "Transit Gateway attachments", "ec2:DescribeTransitGatewayVpcAttachments", load_attachments
    ),
    "gateway_balancers": Source(
        "Gateway Load Balancers",
        "elasticloadbalancing:DescribeLoadBalancers and DescribeLoadBalancerAttributes",
        load_gateway_balancers,
    ),
    "routing": Source("subnet routing", "ec2:DescribeRouteTables", lambda account: Routing(account)),
    "usage": Source("subnet usage", "ec2:DescribeNetworkInterfaces", lambda account: usage(account)),
}


class Routing:
    """Which route table each subnet really uses."""

    def __init__(self, account):
        self.explicit, self.main = {}, {}
        for table in account.get("route_tables"):
            for association in table.get("Associations", []):
                if association.get("SubnetId"):
                    self.explicit[association["SubnetId"]] = table
                elif association.get("Main"):
                    self.main[table["VpcId"]] = table

    def table(self, subnet):
        """The subnet's own association, else the VPC's main table, else None."""
        return self.explicit.get(subnet["SubnetId"]) or self.main.get(subnet["VpcId"])


# Interfaces AWS places in a subnet to receive traffic. They are not a workload
# that would send traffic to S3 or need a file system, so they do not make a
# subnet "used". Names are compared without underscores and in lower case,
# because the API documentation and the API itself spell some of them differently.
PLUMBING_TYPES = {
    "natgateway",
    "loadbalancer",
    "networkloadbalancer",
    "gatewayloadbalancer",
    "gatewayloadbalancerendpoint",
    "vpcendpoint",
    "globalacceleratormanaged",
}
# These report the plain type "interface" and can be told apart only by description.
PLUMBING_DESCRIPTIONS = ("ELB ", "EFS mount target", "VPC Endpoint Interface", "Interface for NAT Gateway")


@dataclass(frozen=True)
class Usage:
    workload: frozenset  # subnets where something of the owner's runs
    nat_clients: frozenset  # those, plus subnets where a transit gateway hands traffic over


def usage(account):
    workload, transit = set(), set()
    for interface in account.get("interfaces"):
        if interface.get("Status") == "available":  # attached to nothing
            continue
        kind = interface.get("InterfaceType", "").replace("_", "").lower()
        if kind == "transitgateway":
            transit.add(interface["SubnetId"])
        elif kind not in PLUMBING_TYPES and not interface.get("Description", "").startswith(
            PLUMBING_DESCRIPTIONS
        ):
            workload.add(interface["SubnetId"])
    return Usage(frozenset(workload), frozenset(workload | transit))


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------

CHECKS = {}


def check(rule, needs):
    """Register a check. It runs only when every source it needs could be read."""

    def register(function):
        CHECKS[rule] = (function, ("subnets", *needs))
        return function

    return register


def own_subnets(account):
    """Subnets this account owns. A subnet shared from elsewhere is its owner's to watch."""
    subnets = account.get("subnets").values()
    return [item for item in subnets if item.get("OwnerId", account.id) == account.id]


def default_nat(table):
    """The NAT gateway that gets this table's 0.0.0.0/0 traffic, or None."""
    for route in table["Routes"]:
        if route.get("DestinationCidrBlock") == "0.0.0.0/0" and route.get("State") != "blackhole":
            return route.get("NatGatewayId")
    return None


def serves(endpoint, service):
    return endpoint["ServiceName"].rsplit(".", 1)[-1] == service


@check("missing-gateway-endpoint", needs=("routing", "endpoints", "usage"))
def missing_gateway_endpoint(account):
    routing = account.get("routing")
    for subnet in own_subnets(account):
        subnet_id, vpc_id = subnet["SubnetId"], subnet["VpcId"]
        table = routing.table(subnet)
        if table is None:
            yield NotChecked(
                f"routes of {subnet_id}",
                "it has no route table this account can see",
                resource=subnet_id,
            )
            continue
        nat_id = default_nat(table)
        if nat_id is None:
            continue
        table_id = table["RouteTableId"]
        in_vpc = [item for item in account.get("endpoints") if item["VpcId"] == vpc_id]
        for service in account.config.services:
            gateways = [
                item for item in in_vpc if item["VpcEndpointType"] == "Gateway" and serves(item, service)
            ]
            if any(table_id in item.get("RouteTableIds", []) for item in gateways):
                continue
            if gateways:
                endpoint_id = gateways[0]["VpcEndpointId"]
                fix = f"Associate the {service} gateway endpoint {endpoint_id} with {table_id}."
            else:
                fix = (
                    f"Create a gateway endpoint for com.amazonaws.{account.region}.{service} "
                    f"in {vpc_id} and associate it with {table_id}. It has no charge."
                )
            interface = next((item for item in in_vpc if private_dns_covers(item, service)), None)
            used = subnet_id in account.get("usage").workload
            if interface:
                severity = "info"
                message = (
                    f"{subnet_id} reaches {service} through the interface endpoint "
                    f"{interface['VpcEndpointId']}, which charges by the hour and by the GB. "
                    "A gateway endpoint does the same for no charge."
                )
            elif used:
                severity = "medium"
                message = (
                    f"{subnet_id} sends its {service} traffic through {nat_id}, because {table_id} "
                    f"has no {service} gateway endpoint.{nat_volume(account, nat_id, service)}"
                )
            else:
                severity = "info"
                message = (
                    f"{subnet_id} would send {service} traffic through {nat_id}, because {table_id} "
                    f"has no {service} gateway endpoint. Nothing that would use it runs there now."
                )
            safe = not interface and fits_a_safe_fix(account, table, subnet, gateways)
            yield Finding(
                "missing-gateway-endpoint",
                severity,
                subnet_id,
                message,
                fix,
                scope=service,
                safe_fix=(vpc_id, table_id) if safe else (),
                press=()
                if interface
                else (
                    "add-endpoint",
                    (
                        ("VpcId", vpc_id),
                        ("RouteTableIds", table_id),
                        ("Services", service),
                        ("OnlyIfEmpty", "false"),
                    ),
                    f"Open connections to {service} drop once and have to retry, so pick the moment.",
                ),
            )


def fits_a_safe_fix(account, table, subnet, gateways):
    """True when adding the endpoint cannot break anything.

    The change drops open connections, so nothing at all may be attached to any
    subnet on this route table. And an endpoint with a policy of its own can
    refuse requests that the NAT gateway lets through.
    """
    routing = account.get("routing")
    neighbours = {
        item["SubnetId"]
        for item in account.get("subnets").values()
        if (routing.table(item) or {}).get("RouteTableId") == table["RouteTableId"]
    }
    if any(item["SubnetId"] in neighbours for item in account.get("interfaces")):
        return False
    if any(account.config.ignores("missing-gateway-endpoint", item) for item in neighbours):
        return False
    return not gateways or lets_everything_through(gateways[0])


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


def private_dns_covers(endpoint, service):
    """True when in-VPC clients already resolve the service to this interface endpoint."""
    return (
        endpoint["VpcEndpointType"] == "Interface"
        and serves(endpoint, service)
        and endpoint.get("PrivateDnsEnabled", False)
        and not endpoint.get("DnsOptions", {}).get("PrivateDnsOnlyForInboundResolverEndpoint", False)
    )


def nat_volume(account, nat_id, service):
    """The NAT gateway's whole volume. The metrics do not say how much of it is one service."""
    if account.failure("nat_traffic") or nat_id not in account.get("nat_traffic"):
        return ""
    volume = account.get("nat_traffic")[nat_id].monthly_gb
    price = volume * account.config.nat_gb_price
    return (
        f" That NAT gateway processes about {volume:,.0f} GB a month for all destinations, "
        f"${price:,.2f} in processing. The part that goes to {service} in this Region would cost nothing."
    )


def client_subnets(account, nat_id):
    """Subnets that are in use and have any route to this NAT gateway."""
    routing, clients = account.get("routing"), account.get("usage").nat_clients
    for subnet in own_subnets(account):
        table = routing.table(subnet)
        if table is None or subnet["SubnetId"] not in clients:
            continue
        if any(route.get("NatGatewayId") == nat_id for route in table["Routes"]):
            yield subnet


@check("nat-cross-az", needs=("nat_gateways", "routing", "usage", "nat_traffic"))
def nat_cross_az(account):
    config = account.config
    for nat_id, gateway in account.get("nat_gateways").items():
        if is_regional(gateway) and gateway.get("AutoProvisionZones") != "disabled":
            continue  # AWS extends it to each zone that has interfaces
        home = nat_zone_ids(gateway, account)
        if not home:
            yield NotChecked(f"the AZ of {nat_id}", "its subnet is not visible", resource=nat_id)
            continue
        remote = {}
        for subnet in client_subnets(account, nat_id):
            if subnet["AvailabilityZoneId"] not in home:
                remote.setdefault(subnet["AvailabilityZoneId"], []).append(subnet["SubnetId"])

        volume = account.get("nat_traffic")[nat_id].monthly_gb
        cost = volume * config.cross_az_gb_price
        limit, price = f"{config.break_even_gb:,.0f} GB", money(config.nat_month)
        for zone, subnets in sorted(remote.items()):
            # The metrics cover the whole gateway, not one subnet, so this is a ceiling.
            message = (
                f"Traffic from {', '.join(sorted(subnets))} in {zone} goes through {nat_id} "
                f"in {', '.join(sorted(home))}. "
                f"That gateway processes about {volume:,.0f} GB a month from every subnet it serves, "
                f"so up to {money(cost)} of it is cross-AZ transfer. "
            )
            if volume < config.break_even_gb:
                severity = "info"
                message += (
                    f"Below {limit} a month one NAT gateway is the cheaper choice: a second costs {price}."
                )
                fix = (
                    "None needed for cost. A second one is still right if "
                    f"{zone} must keep its internet access when the other zone fails."
                )
            else:
                severity = "medium"
                message += f"A second NAT gateway costs {price} a month and pays for itself above {limit}."
                fix = f"Measure how much comes from {zone}, for example with VPC flow logs. Above {limit}, "
                if is_regional(gateway):
                    fix += f"associate an address in {zone} with {nat_id}."
                else:
                    fix += f"add a NAT gateway in {zone} and point the route tables there at it."
            yield Finding("nat-cross-az", severity, nat_id, message, fix, scope=zone, monthly_cost=cost)


def hourly_cost(gateway, account):
    """The standing charge for a month. A regional gateway pays it once per AZ."""
    return account.config.nat_month * max(len(nat_zone_ids(gateway, account)), 1)


def is_idle(gateway, account):
    """No bytes for the whole window. A gateway younger than the window has not had the chance."""
    window = timedelta(days=account.config.idle_days)
    traffic = account.get("nat_traffic")[gateway["NatGatewayId"]]
    return traffic.total_bytes == 0 and account.now - gateway["CreateTime"] >= window


@check("nat-no-traffic", needs=("nat_gateways", "nat_traffic"))
def nat_no_traffic(account):
    for nat_id, gateway in account.get("nat_gateways").items():
        if is_idle(gateway, account):
            yield Finding(
                "nat-no-traffic",
                "medium",
                nat_id,
                f"CloudWatch shows no bytes through {nat_id} in {gateway['VpcId']} for the last "
                f"{account.config.idle_days} days. It is billed by the hour whether or not anything uses it.",
                "Delete it if nothing is meant to use it, then release its Elastic IP address, "
                "which is billed on its own.",
                monthly_cost=hourly_cost(gateway, account),
                press=(
                    "remove-nat",
                    (("NatGatewayId", nat_id),),
                    "It looks once more first, and stops if anything went through. The public address it "
                    "releases does not come back. If the gateway is in your Terraform, delete it there.",
                ),
            )


@check("watched-nat-gone", needs=("every_nat",))
def watched_nat_gone(account):
    """An alarm on a deleted gateway has no data, and no data counts as OK."""
    here = {
        item["NatGatewayId"]
        for item in account.get("every_nat")
        if item.get("State") in ("available", "pending")
    }
    for nat_id in sorted(set(account.config.watched_nat_gateways) - here):
        yield Finding(
            "watched-nat-gone",
            "medium",
            nat_id,
            f"There is no {nat_id} in this Region, but it has alarms. They say OK and can never go off.",
            "If it was deleted, take it out of nat_gateways and apply. If another one took its place, "
            "put that id there. If it was never here, the id is wrong. "
            f"The code: {account.config.managed_in}",
        )


@check("nat-no-used-subnet", needs=("nat_gateways", "routing", "usage"))
def nat_no_used_subnet(account):
    for nat_id, gateway in account.get("nat_gateways").items():
        if account.now - gateway["CreateTime"] < timedelta(days=1):
            continue  # its routes may still be on the way
        if any(client_subnets(account, nat_id)):
            continue
        if not account.failure("nat_traffic") and is_idle(gateway, account):
            continue  # nat-no-traffic says the same with better evidence
        yield Finding(
            "nat-no-used-subnet",
            "info",
            nat_id,
            f"No subnet that is in use right now has a route to {nat_id} in {gateway['VpcId']}.",
            "Delete it if that is permanent. Ignore this if the workloads behind it scale to zero.",
            monthly_cost=hourly_cost(gateway, account),
        )


@check("lambda-outside-allowed-az", needs=("functions",))
def lambda_outside_allowed_az(account):
    subnets = account.get("subnets")
    for item in account.get("functions"):
        name, network = item["FunctionName"], item.get("VpcConfig", {})
        allowed = account.config.lambda_allowed_az_ids.get(network.get("VpcId"))
        if not allowed:
            continue
        unknown = sorted(set(network["SubnetIds"]) - set(subnets))
        if unknown:
            yield NotChecked(
                f"zones of Lambda function {name}", f"cannot see {', '.join(unknown)}", resource=name
            )
            continue
        zones = {subnets[subnet_id]["AvailabilityZoneId"] for subnet_id in network["SubnetIds"]}
        outside = sorted(zones - set(allowed))
        if outside:
            yield Finding(
                "lambda-outside-allowed-az",
                "medium",
                name,
                f"Lambda function {name} can run in {', '.join(outside)}. "
                f"The zones allowed for {network['VpcId']} are {', '.join(sorted(allowed))}, so what it "
                "sends to resources there crosses zones.",
                f"Remove its subnets in {', '.join(outside)}, or allow those AZ IDs for the VPC.",
            )


def used_zones(account, vpc_id):
    """AZ IDs where this VPC has something running."""
    workload = account.get("usage").workload
    return {
        item["AvailabilityZoneId"]
        for item in own_subnets(account)
        if item["VpcId"] == vpc_id and item["SubnetId"] in workload
    }


@check("efs-missing-mount-target", needs=("usage", "mount_targets"))
def efs_missing_mount_target(account):
    zones = {}
    for system, target in account.get("mount_targets"):
        if "AvailabilityZoneId" in system:
            continue  # a One Zone file system can have only one mount target
        zones.setdefault((system["FileSystemId"], target["VpcId"]), set()).add(target["AvailabilityZoneId"])
    for (system_id, vpc_id), present in sorted(zones.items()):
        for zone in sorted(used_zones(account, vpc_id) - present):
            yield Finding(
                "efs-missing-mount-target",
                "medium",
                system_id,
                f"{system_id} has no mount target in {zone}, where {vpc_id} has subnets in use. A client "
                f"there that mounts it pays ${account.config.cross_az_gb_price}/GB each way to another zone.",
                f"If anything in {zone} mounts it, add a mount target there. A mount target has no charge.",
                scope=zone,
            )


@check("tgw-attachment-missing-az", needs=("usage", "attachments"))
def tgw_attachment_missing_az(account):
    subnets = account.get("subnets")
    for item in account.get("attachments"):
        attachment_id, vpc_id = item["TransitGatewayAttachmentId"], item["VpcId"]
        present = {subnets[name]["AvailabilityZoneId"] for name in item["SubnetIds"] if name in subnets}
        for zone in sorted(used_zones(account, vpc_id) - present):
            yield Finding(
                "tgw-attachment-missing-az",
                "high",
                attachment_id,
                f"{attachment_id} has no subnet in {zone}, where {vpc_id} has subnets in use. "
                f"Resources in {zone} cannot reach {item['TransitGatewayId']}.",
                f"Add a subnet in {zone} to the attachment, unless nothing there needs the transit gateway.",
                scope=zone,
            )


def firewall_endpoints(account):
    """Gateway Load Balancer endpoints by id."""
    found = account.get("endpoints")
    return {item["VpcEndpointId"]: item for item in found if item["VpcEndpointType"] == "GatewayLoadBalancer"}


def firewall_routes(account, attachment):
    """(subnet, endpoint) for each attachment subnet that routes to a firewall endpoint."""
    routing, subnets, firewalls = account.get("routing"), account.get("subnets"), firewall_endpoints(account)
    for subnet_id in attachment["SubnetIds"]:
        subnet = subnets.get(subnet_id)
        table = routing.table(subnet) if subnet else None
        for route in table["Routes"] if table else []:
            if route.get("GatewayId") in firewalls:
                yield subnet, firewalls[route["GatewayId"]]


@check("tgw-appliance-mode", needs=("attachments", "endpoints", "routing"))
def tgw_appliance_mode(account):
    inspected = {item["VpcId"] for item in firewall_endpoints(account).values()}
    for item in account.get("attachments"):
        attachment_id, vpc_id = item["TransitGatewayAttachmentId"], item["VpcId"]
        if vpc_id not in inspected or item.get("Options", {}).get("ApplianceModeSupport") == "enable":
            continue
        on_path = any(firewall_routes(account, item))
        yield Finding(
            "tgw-appliance-mode",
            "high" if on_path else "medium",
            attachment_id,
            f"{attachment_id} has appliance mode off, and {vpc_id} has Gateway Load Balancer endpoints. "
            + (
                "Its subnets route to one, so the two directions of a connection can reach different "
                "firewalls, and a stateful firewall drops what it sees only half of."
                if on_path
                else "Its subnets do not route to one now. If they do later, connections can break."
            ),
            f"Set ApplianceModeSupport to enable on {attachment_id}. It has no charge.",
        )


@check("gwlb-endpoint-other-az", needs=("attachments", "endpoints", "routing"))
def gwlb_endpoint_other_az(account):
    subnets = account.get("subnets")
    seen = set()
    for item in account.get("attachments"):
        for subnet, endpoint in firewall_routes(account, item):
            subnet_id, endpoint_id = subnet["SubnetId"], endpoint["VpcEndpointId"]
            homes = {
                subnets[name]["AvailabilityZoneId"]
                for name in endpoint.get("SubnetIds", [])
                if name in subnets
            }
            zone = subnet["AvailabilityZoneId"]
            if not homes or zone in homes or (subnet_id, endpoint_id) in seen:
                continue
            seen.add((subnet_id, endpoint_id))
            yield Finding(
                "gwlb-endpoint-other-az",
                "medium",
                subnet_id,
                f"The transit gateway subnet {subnet_id} in {zone} routes to the firewall endpoint "
                f"{endpoint_id} in {', '.join(sorted(homes))}, so inspected traffic crosses zones.",
                f"Give {subnet_id} its own route table that points to an endpoint in {zone}.",
                scope=endpoint_id,
            )


@check("gwlb-cross-zone", needs=("gateway_balancers",))
def gwlb_cross_zone(account):
    for arn, attributes in account.get("gateway_balancers").items():
        if attributes.get("load_balancing.cross_zone.enabled") == "true":
            yield Finding(
                "gwlb-cross-zone",
                "medium",
                arn,
                "This Gateway Load Balancer spreads traffic over the firewalls in every zone, so part of it "
                "crosses zones on the way to the firewall and again on the way back.",
                "Turn off cross-zone load balancing if each zone has enough firewall capacity of its own.",
            )


def nothing_left(account):
    """Is there nothing here that any check looks at? None when that could not be read."""
    if account.config.makes_endpoints:
        return False
    names = ["every_nat", "attachments", "gateway_balancers", "mount_targets"]
    if account.config.lambda_allowed_az_ids:
        names.append("functions")
    if any(account.failure(name) for name in names):
        return None
    gateways = [item for item in account.get("every_nat") if item.get("State") in ("available", "pending")]
    return not gateways and not any(account.get(name) for name in names[1:])


def run_checks(session, config=None, now=None):
    account = Account(session, config or Config(), now or utc_now())
    report = Report(account=account.id, region=account.region)
    stopped = {}  # failed source -> the rules it stopped
    for rule, (function, needs) in CHECKS.items():
        if rule == "lambda-outside-allowed-az" and not account.config.lambda_allowed_az_ids:
            continue  # nobody has said which zones are right, so there is nothing to judge
        failures = {account.failure(name) for name in needs} - {None}
        for name in failures:
            stopped.setdefault(name, []).append(rule)
        if failures:
            continue
        try:
            for item in function(account):
                if account.config.ignores(rule, item.resource):
                    report.ignored += 1
                elif isinstance(item, NotChecked):
                    report.not_checked.append(replace(item, rules=(rule,)))
                else:
                    report.findings.append(item)
        except Exception as error:  # a defect in one check must not hide the results of the others
            report.not_checked.append(
                NotChecked(rule, f"the check failed: {type(error).__name__}: {error}", (rule,))
            )

    report.nothing_left = nothing_left(account)
    for name, why in account.reasons.items():
        report.not_checked.append(NotChecked(SOURCES[name].what, why, tuple(stopped.get(name, ()))))
    order = {severity: rank for rank, severity in enumerate(SEVERITIES)}
    report.findings.sort(key=lambda item: (-order[item.severity], item.rule, item.resource, item.scope))
    return report


# ---------------------------------------------------------------------------
# What changed since the last run
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Change:
    new: list  # findings that are new, or worse than they have been since they appeared
    resolved: list  # keys
    not_checked: list  # entries the last run did not have
    state: dict  # what to remember for the next run


def compare(previous, report, config):
    """Compare this run with what the last one remembered.

    A finding that could not be checked this time is kept, not resolved. The
    worst severity seen is what is remembered, so a subnet whose workload scales
    to zero at night is announced once and not every morning.
    """
    rank = SEVERITIES.index
    lowest = rank(config.notify_min_severity)
    known = {
        key: severity
        for key, severity in previous.get("findings", {}).items()
        if not config.ignores(*key.split("|")[:2])
    }
    unjudged = {(rule, entry.resource) for entry in report.not_checked for rule in entry.rules}

    findings, new = {}, []
    for item in report.findings:
        before = known.pop(item.key, None)
        findings[item.key] = item.severity if before is None else max(before, item.severity, key=rank)
        if rank(item.severity) >= lowest and (before is None or rank(item.severity) > rank(before)):
            new.append(item)

    resolved = []
    for key, severity in known.items():
        rule, resource, _ = key.split("|")
        if (rule, "") in unjudged or (rule, resource) in unjudged:
            findings[key] = severity
        elif rank(severity) >= lowest:
            resolved.append(key)

    what = [entry.what for entry in report.not_checked]
    return Change(
        new=new,
        resolved=resolved,
        not_checked=[
            entry for entry in report.not_checked if entry.what not in previous.get("not_checked", [])
        ],
        state={"findings": findings, "not_checked": what},
    )


def farewell(previous, report, config, now):
    """What to remember about an empty account, and whether to say goodbye today.

    It waits as long as a NAT gateway may be idle, because a parked environment
    has nothing in it either, and comes back on Monday.
    """
    if report.nothing_left is False:
        return {}, False
    memory = {key: previous[key] for key in ("empty_since", "goodbye") if key in previous}
    if report.nothing_left is None:
        return memory, False
    since = datetime.fromisoformat(memory.setdefault("empty_since", now.isoformat()))
    due = not memory.get("goodbye") and now - since >= timedelta(days=config.idle_days)
    return {**memory, "goodbye": True} if due else memory, due


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def money(value):
    return "" if value is None else f"${value:,.2f}"


def finding_lines(item):
    cost = f" (about {money(item.monthly_cost)} a month)" if item.monthly_cost else ""
    title = " ".join(part for part in (item.rule, item.resource, item.scope) if part)
    return [f"[{item.severity}] {title}{cost}", f"  {item.message}", f"  Fix: {item.fix}", ""]


def button_lines(item, region, press):
    """What to press, for a finding that has a runbook."""
    if not item.press or item.press[0] not in press:
        return []
    document, values = press[item.press[0]], [f"{key}={value}" for key, value in item.press[1]]
    lines = [f"  This does it for you. {item.press[2]}"]
    if not region.startswith(("us-gov-", "cn-")):  # their consoles are somewhere else
        lines += [
            f"    https://{region}.console.aws.amazon.com/systems-manager/automation/execute/{document}"
            f"?region={region}#{'&'.join(values)}"
        ]
    lines += [
        f"    aws ssm start-automation-execution --document-name {document} --region {region} "
        f"--parameters {','.join(values)}",
        "",
    ]
    return lines


def not_checked_line(entry):
    return f"Not checked: {entry.what} ({entry.why})"


MESSAGE_LIMIT = 200_000  # bytes. SNS refuses a message above 256 KB.


def message_text(name, report, change, introduction, press):
    blocks = [[f"{name} in {report.region}, account {report.account}", ""]]
    offered = set()  # two subnets on one route table need one endpoint
    for item in change.new:
        button = [] if item.press in offered else button_lines(item, report.region, press)
        offered.add(item.press)
        blocks.append([*finding_lines(item)[: -1 if button else None], *button])
    blocks += [[f"Resolved: {key.replace('|', ' ').strip()}"] for key in change.resolved]
    blocks += [[not_checked_line(entry)] for entry in change.not_checked]
    lines, size = [], 0
    for position, block in enumerate(blocks):
        size += sum(len(line.encode()) + 1 for line in block)
        if size > MESSAGE_LIMIT:
            lines.append(f"{len(blocks) - position} more in the output of this run.")
            break
        lines += block
    return "\n".join([*lines, "", introduction])


def what_it_made(session, name):
    """Each ARN that has the module's tag. IAM roles cannot be found this way."""
    try:
        pages = session.client("resourcegroupstaggingapi").get_paginator("get_resources")
        found = pages.paginate(TagFilters=[{"Key": "NatWatch", "Values": [name]}])
        arns = sorted(item["ResourceARN"] for page in found for item in page["ResourceTagMappingList"])
    except (BotoCoreError, ClientError) as error:
        print(f"could not list what this made: {error}")
        arns = []
    if not arns:
        return [f"If that code is gone, everything it made has {name} in its name."]
    return [
        "If that code is gone, this is what it made:",
        *(f"  {arn}" for arn in arns),
        f"Its IAM roles and budgets are not in that list. Their names start with {name}-.",
    ]


def goodbye_text(name, report, config, introduction, made):
    return "\n".join(
        [
            f"What it is: {name} has had nothing to watch in {report.region}, account {report.account}, for "
            f"{config.idle_days} days. There is no NAT gateway, Transit Gateway attachment, Gateway Load "
            "Balancer or EFS file system.",
            "Why it matters: it still runs every day, for nothing, and one day somebody has to find out "
            "what it was for.",
            f"What to do about it: delete it here, and apply: {config.managed_in}",
            *made,
            "This is sent once. If there is a NAT gateway here again, it goes back to work by itself.",
            "",
            introduction,
        ]
    )


def subject_text(name, report, change):
    parts = [
        f"{len(items)} {label}"
        for items, label in (
            (change.new, "new"),
            (change.resolved, "resolved"),
            (change.not_checked, "not checked"),
        )
        if items
    ]
    return f"{name} {report.region}: {', '.join(parts)}"


def table_text(report):
    lines = []
    if report.findings:
        rows = [("SEVERITY", "RULE", "RESOURCE", "SCOPE", "$/MONTH")]
        rows += [
            (item.severity, item.rule, item.resource, item.scope, money(item.monthly_cost))
            for item in report.findings
        ]
        widths = [max(len(row[column]) for row in rows) for column in range(5)]
        lines += [
            "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
            for row in rows
        ]
        lines.append("")
        for item in report.findings:
            lines += finding_lines(item)
    else:
        lines.append("No findings.")
    lines += [not_checked_line(entry) for entry in report.not_checked]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Runbook
# ---------------------------------------------------------------------------


def hand_over(session, report, event):
    """Start the fix for what is safe to fix, and take it off this report.

    The fix sends its own message. If it does not work, that run fails and says
    so, and the next check finds the same thing and tries again.
    """
    if not event["FixDocument"]:
        return
    safe = [item for item in report.findings if item.safe_fix]
    for vpc_id in sorted({item.safe_fix[0] for item in safe}):
        items = [item for item in safe if item.safe_fix[0] == vpc_id]
        try:
            session.client("ssm").start_automation_execution(
                DocumentName=event["FixDocument"],
                DocumentVersion=event["FixVersion"],
                Parameters={
                    "VpcId": [vpc_id],
                    "RouteTableIds": sorted({item.safe_fix[1] for item in items}),
                    "Services": sorted({item.scope for item in items}),
                    "OnlyIfEmpty": ["true"],
                },
            )
        except (BotoCoreError, ClientError) as error:
            print(f"the fix did not start, so it is reported instead: {error}")
            continue
        report.findings = [item for item in report.findings if item not in items]


def handler(event, context):
    """Check everything. The event has the settings, never what changed."""
    name, table = event["Name"], event["StateTable"]
    config = Config.from_dict(json.loads(event["ConfigJson"]))
    session = boto3.Session()
    dynamodb = session.client("dynamodb")
    # Before reading anything: a change made from here on has to start another check.
    dynamodb.delete_item(TableName=table, Key={"Id": {"S": "turn"}})
    report = run_checks(session, config)
    hand_over(session, report, event)
    publish_metric(session, event["MetricNamespace"], name, report)

    item = dynamodb.get_item(TableName=table, Key={"Id": {"S": "last-run"}}, ConsistentRead=True).get("Item")
    previous = json.loads(item["Data"]["S"]) if item else {}
    change = compare(previous, report, config)
    memory, leaving = farewell(previous, report, config, utc_now())
    if leaving:
        session.client("sns").publish(
            TopicArn=event["TopicArn"],
            Subject=f"{name} {report.region}: nothing left to watch, you can remove it",
            Message=goodbye_text(name, report, config, event["Introduction"], what_it_made(session, name)),
        )
    if change.new or change.resolved or change.not_checked:
        session.client("sns").publish(
            TopicArn=event["TopicArn"],
            Subject=subject_text(name, report, change),
            Message=message_text(name, report, change, event["Introduction"], json.loads(event["PressJson"])),
        )
    # Saved after the message is out. If publishing fails, the next run sends it.
    dynamodb.put_item(
        TableName=table, Item={"Id": {"S": "last-run"}, "Data": {"S": json.dumps({**change.state, **memory})}}
    )
    return output(report)


OUTPUT_LIMIT = 80_000  # bytes. aws:executeScript refuses more than 100 KB.


def output(report):
    """What the run leaves behind: the counts, and as many findings as fit, worst first."""
    findings, size = [], 0
    for item in report.findings:
        size += len(json.dumps(json.dumps(asdict(item)))) + 2  # it is JSON inside JSON
        if size > OUTPUT_LIMIT:
            break
        findings.append(asdict(item))
    return {
        **{severity: report.count(severity) for severity in SEVERITIES},
        "ignored": report.ignored,
        "left_out": len(report.findings) - len(findings),
        "findings_json": json.dumps(findings),
        "not_checked_json": json.dumps([asdict(entry) for entry in report.not_checked]),
    }


def publish_metric(session, namespace, name, report):
    watch = {"Name": "Name", "Value": name}
    data = [
        {
            "MetricName": "Findings",
            "Dimensions": [watch, {"Name": "Severity", "Value": severity}],
            "Value": report.count(severity),
            "Unit": "Count",
        }
        for severity in SEVERITIES
    ]
    data.append(
        {
            "MetricName": "NotChecked",
            "Dimensions": [watch],
            "Value": len(report.not_checked),
            "Unit": "Count",
        }
    )
    session.client("cloudwatch").put_metric_data(Namespace=namespace, MetricData=data)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def main(arguments=None):
    parser = argparse.ArgumentParser(
        description="Find VPC routes that cost money without breaking anything. Reads AWS, writes nothing.",
        epilog="Exit status: 0 nothing found, 1 findings, 2 an error or something that was not checked.",
    )
    parser.add_argument("--region", help="the Region to check; the profile's Region if left out")
    parser.add_argument("--profile", help="the AWS profile to use")
    parser.add_argument("--config", type=Path, help="a JSON file of settings, as in the config_json output")
    parser.add_argument("--json", action="store_true", help="print JSON instead of a table")
    options = parser.parse_args(arguments)

    try:
        config = Config.from_dict(json.loads(options.config.read_text()) if options.config else {})
        session = boto3.Session(region_name=options.region, profile_name=options.profile)
        report = run_checks(session, config)
    except (BotoCoreError, ClientError, OSError, ValueError) as error:
        print(f"nat-watch: {error}", file=sys.stderr)
        return 2

    print(json.dumps(asdict(report), indent=2) if options.json else table_text(report))
    if report.not_checked:
        return 2
    return 1 if report.findings else 0


if __name__ == "__main__":
    sys.exit(main())
