"""A small fake AWS account.

The tests run the real boto3 clients and paginators. Only the last step, the
HTTP call, is replaced: it answers from the lists on FakeAws. Every request and
every response is validated against the shapes botocore ships, so a fixture
cannot use a field the API does not have.
"""

import json
from datetime import UTC, datetime, timedelta

import boto3
import nat_watch
import pytest
from botocore.client import BaseClient
from botocore.exceptions import ClientError
from botocore.validate import ParamValidator

ACCOUNT = "123456789012"
REGION = "us-east-1"
NOW = datetime(2026, 1, 31, 12, 0, tzinfo=UTC)
GIB = 1024**3
VPC = "vpc-0aaa"

# AZ names on purpose do not line up with AZ IDs: in this account us-east-1a is use1-az4.
AZ_NAME = {"use1-az4": "us-east-1a", "use1-az6": "us-east-1b", "use1-az1": "us-east-1c"}

# What AWS writes on an endpoint nobody gave a policy.
OPEN_POLICY = {
    "Version": "2008-10-17",
    "Statement": [{"Effect": "Allow", "Principal": "*", "Action": "*", "Resource": "*"}],
}

# operation -> (attribute on FakeAws, key in the response, request token, response token)
LISTS = {
    "GetResources": ("tagged", "ResourceTagMappingList", "PaginationToken", "PaginationToken"),
    "DescribeSubnets": ("subnets", "Subnets", "NextToken", "NextToken"),
    "DescribeRouteTables": ("route_tables", "RouteTables", "NextToken", "NextToken"),
    "DescribeNatGateways": ("nat_gateways", "NatGateways", "NextToken", "NextToken"),
    "DescribeVpcEndpoints": ("vpc_endpoints", "VpcEndpoints", "NextToken", "NextToken"),
    "DescribeNetworkInterfaces": ("interfaces", "NetworkInterfaces", "NextToken", "NextToken"),
    "DescribeTransitGatewayVpcAttachments": (
        "attachments",
        "TransitGatewayVpcAttachments",
        "NextToken",
        "NextToken",
    ),
    "DescribeFileSystems": ("file_systems", "FileSystems", "Marker", "NextMarker"),
    "DescribeMountTargets": ("mount_targets", "MountTargets", "Marker", "NextMarker"),
    "DescribeLoadBalancers": ("load_balancers", "LoadBalancers", "Marker", "NextMarker"),
    "ListFunctions": ("functions", "Functions", "Marker", "NextMarker"),
}


def client_error(operation, code="UnauthorizedOperation", message="You are not authorized."):
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


class FakeAws:
    def __init__(self):
        self.page_size = 100
        self.errors = {}
        self.calls = []
        self.subnets = []
        self.route_tables = []
        self.nat_gateways = []
        self.vpc_endpoints = []
        self.interfaces = []
        self.attachments = []
        self.file_systems = []
        self.mount_targets = []
        self.load_balancers = []
        self.load_balancer_attributes = {}
        self.functions = []
        self.nat_bytes = {}  # (nat id, AZ name or None) -> {metric name: bytes per day}
        self.metric_status = "Complete"
        self.state = {}
        self.published = []
        self.metrics = []
        self.started = []
        self.tagged = []

    # ---- building blocks -------------------------------------------------

    def subnet(self, subnet_id, az_id, vpc=VPC, owner=ACCOUNT):
        self.subnets.append(
            {
                "SubnetId": subnet_id,
                "VpcId": vpc,
                "AvailabilityZoneId": az_id,
                "AvailabilityZone": AZ_NAME[az_id],
                "OwnerId": owner,
            }
        )

    def route_table(self, table_id, routes, subnets=(), main=False, vpc=VPC):
        associations = [
            {"Main": False, "SubnetId": subnet_id, "RouteTableId": table_id} for subnet_id in subnets
        ]
        if main:
            associations.append({"Main": True, "RouteTableId": table_id})
        self.route_tables.append(
            {
                "RouteTableId": table_id,
                "VpcId": vpc,
                "OwnerId": ACCOUNT,
                "Associations": associations,
                "Routes": routes,
            }
        )

    def nat(self, nat_id, subnet_id=None, vpc=VPC, age_days=90, bytes_per_day=None, **extra):
        gateway = {
            "NatGatewayId": nat_id,
            "VpcId": vpc,
            "State": "available",
            "CreateTime": NOW - timedelta(days=age_days),
            "NatGatewayAddresses": [],
            **extra,
        }
        if subnet_id:
            gateway["SubnetId"] = subnet_id
            self.interface(f"eni-{nat_id}", subnet_id, vpc=vpc, kind="nat_gateway")
        self.nat_gateways.append(gateway)
        if bytes_per_day is not None:
            self.nat_bytes[(nat_id, None)] = bytes_per_day

    def interface(self, interface_id, subnet_id, vpc=VPC, kind="interface", description="", status="in-use"):
        self.interfaces.append(
            {
                "NetworkInterfaceId": interface_id,
                "SubnetId": subnet_id,
                "VpcId": vpc,
                "InterfaceType": kind,
                "Description": description,
                "Status": status,
            }
        )

    def gateway_endpoint(self, endpoint_id, service, tables, vpc=VPC, state="available", policy=None):
        self.vpc_endpoints.append(
            {
                "VpcEndpointId": endpoint_id,
                "VpcEndpointType": "Gateway",
                "VpcId": vpc,
                "ServiceName": f"com.amazonaws.{REGION}.{service}",
                "State": state,
                "RouteTableIds": list(tables),
                "PolicyDocument": json.dumps(policy or OPEN_POLICY),
            }
        )
        for table in self.route_tables:
            if table["RouteTableId"] in tables:
                self.endpoint_route(table, endpoint_id)

    def endpoint_route(self, table, endpoint_id):
        table["Routes"].append(
            {"DestinationPrefixListId": "pl-0aaa", "GatewayId": endpoint_id, "State": "active"}
        )

    def firewall_endpoint(self, endpoint_id, subnet_id, vpc=VPC):
        self.vpc_endpoints.append(
            {
                "VpcEndpointId": endpoint_id,
                "VpcEndpointType": "GatewayLoadBalancer",
                "VpcId": vpc,
                "ServiceName": f"com.amazonaws.vpce.{REGION}.vpce-svc-0fff",
                "State": "available",
                "SubnetIds": [subnet_id],
            }
        )

    def attachment(self, attachment_id, subnets, vpc=VPC, appliance="disable", owner=ACCOUNT):
        self.attachments.append(
            {
                "TransitGatewayAttachmentId": attachment_id,
                "TransitGatewayId": "tgw-0aaa",
                "VpcId": vpc,
                "VpcOwnerId": owner,
                "State": "available",
                "SubnetIds": list(subnets),
                "Options": {"ApplianceModeSupport": appliance},
            }
        )

    # ---- the fake API ----------------------------------------------------

    def call(self, client, operation, params):
        model = client.meta.service_model.operation_model(operation)
        if model.input_shape is not None:
            check(params, model.input_shape, f"{operation} request")
        self.calls.append((operation, params))
        if operation in self.errors:
            raise self.errors[operation]
        response = self.answer(operation, params)
        if model.output_shape is not None:
            check(response, model.output_shape, f"{operation} response")
        return response

    def answer(self, operation, params):
        if operation in LISTS:
            return self.page(operation, params)
        if operation == "GetCallerIdentity":
            return {"Account": ACCOUNT}
        if operation == "DescribeLoadBalancerAttributes":
            attributes = self.load_balancer_attributes[params["LoadBalancerArn"]]
            return {"Attributes": [{"Key": key, "Value": value} for key, value in attributes.items()]}
        if operation == "GetMetricData":
            return self.metric_data(params)
        if operation == "GetItem":
            return {"Item": self.state} if self.state else {}
        if operation == "PutItem":
            self.state = params["Item"]
            return {}
        if operation == "DeleteItem":
            return {}
        if operation == "Publish":
            self.published.append(params)
            return {"MessageId": "1"}
        if operation == "StartAutomationExecution":
            self.started.append(params)
            return {"AutomationExecutionId": "1" * 36}
        if operation == "CreateVpcEndpoint":
            service = params["ServiceName"].rsplit(".", 1)[-1]
            self.gateway_endpoint(f"vpce-new-{service}", service, params["RouteTableIds"], params["VpcId"])
            return {"VpcEndpoint": self.vpc_endpoints[-1]}
        if operation == "ModifyVpcEndpoint":
            (endpoint,) = [i for i in self.vpc_endpoints if i["VpcEndpointId"] == params["VpcEndpointId"]]
            endpoint["RouteTableIds"] += params["AddRouteTableIds"]
            for table in self.route_tables:
                if table["RouteTableId"] in params["AddRouteTableIds"]:
                    self.endpoint_route(table, endpoint["VpcEndpointId"])
            return {"Return": True}
        if operation == "PutMetricData":
            self.metrics.append(params)
            return {}
        raise AssertionError(f"the checker called {operation}, which the tests do not expect")

    def page(self, operation, params):
        attribute, key, request_token, response_token = LISTS[operation]
        items = getattr(self, attribute)
        if operation == "DescribeMountTargets":
            items = [item for item in items if item["FileSystemId"] == params["FileSystemId"]]
        start = int(params.get(request_token) or 0)
        end = start + self.page_size
        response = {key: items[start:end]}
        if end < len(items):
            response[response_token] = str(end)
        return response

    def metric_data(self, params):
        """One query per page when page_size is 1, as CloudWatch may do."""
        start = int(params.get("NextToken") or 0)
        queries = params["MetricDataQueries"]
        results = []
        for query in queries[start : start + self.page_size]:
            metric = query["MetricStat"]["Metric"]
            assert query["MetricStat"]["Stat"] == "Sum"
            dimensions = {item["Name"]: item["Value"] for item in metric["Dimensions"]}
            source = (dimensions["NatGatewayId"], dimensions.get("AvailabilityZone"))
            per_day = self.nat_bytes.get(source, {}).get(metric["MetricName"])
            days = (params["EndTime"] - params["StartTime"]).days
            values = [] if per_day is None else [float(per_day)] * days
            stamps = [params["StartTime"] + timedelta(days=day) for day in range(len(values))]
            results.append(
                {
                    "Id": query["Id"],
                    "StatusCode": self.metric_status,
                    "Values": values,
                    "Timestamps": stamps,
                }
            )
        response = {"MetricDataResults": results}
        if start + self.page_size < len(queries):
            response["NextToken"] = str(start + self.page_size)
        return response

    # ---- reading back ----------------------------------------------------

    def called(self, operation):
        return [params for name, params in self.calls if name == operation]

    @property
    def saved(self):
        return json.loads(self.state["Data"]["S"])


def check(value, shape, where):
    report = ParamValidator().validate(value, shape)
    assert not report.has_errors(), f"{where}: {report.generate_report()}"


@pytest.fixture
def aws(monkeypatch):
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    fake = FakeAws()
    monkeypatch.setattr(
        BaseClient,
        "_make_api_call",
        lambda client, operation, params: fake.call(client, operation, params),
    )
    return fake


@pytest.fixture(scope="session")
def session():
    """One session for the whole run, because loading the EC2 model takes most of a second."""
    return boto3.Session(region_name=REGION, aws_access_key_id="testing", aws_secret_access_key="testing")


@pytest.fixture
def run(aws, session):
    """Run every check against the fake account and return the report."""

    def runner(**settings):
        return nat_watch.run_checks(session, nat_watch.Config.from_dict(settings), now=NOW)

    return runner


@pytest.fixture
def private_vpc(aws):
    """Two private subnets in two AZ IDs behind one NAT gateway, with work running in both.

    The S3 and DynamoDB gateway endpoints cover the shared route table, so the
    only finding is the cross-AZ one, and it is informational.
    """
    aws.subnet("subnet-public", "use1-az4")
    aws.subnet("subnet-one", "use1-az4")
    aws.subnet("subnet-two", "use1-az6")
    aws.nat("nat-0aaa", "subnet-public", bytes_per_day=nat_day(1 * GIB, 2 * GIB))
    aws.route_table(
        "rtb-public", [{"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-0aaa"}], ["subnet-public"]
    )
    aws.route_table("rtb-private", [nat_route("nat-0aaa")], ["subnet-one", "subnet-two"])
    aws.gateway_endpoint("vpce-s3", "s3", ["rtb-private"])
    aws.gateway_endpoint("vpce-ddb", "dynamodb", ["rtb-private"])
    aws.interface("eni-one", "subnet-one")
    aws.interface("eni-two", "subnet-two")
    return aws


def nat_route(nat_id, destination="0.0.0.0/0", state="active"):
    return {"DestinationCidrBlock": destination, "NatGatewayId": nat_id, "State": state}


def nat_day(upload, download):
    return {"BytesInFromSource": upload, "BytesInFromDestination": download}
