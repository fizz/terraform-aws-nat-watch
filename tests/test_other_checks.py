"""Lambda placement, EFS mount targets, Transit Gateway and Gateway Load Balancer."""

from botocore.exceptions import EndpointConnectionError
from conftest import client_error
from test_gateway_endpoints import found

LAMBDA = "lambda-outside-allowed-az"
EFS = "efs-missing-mount-target"
TGW_AZ = "tgw-attachment-missing-az"
APPLIANCE = "tgw-appliance-mode"
GWLB_CROSS = "gwlb-cross-zone"
GWLB_ROUTE = "gwlb-endpoint-other-az"
GWLB_ARN = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/gwy/inspect/0123456789abcdef"
ALB_ARN = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/web/0123456789abcdef"


# ---- Lambda -------------------------------------------------------------------


def function(aws, name, subnets, vpc="vpc-0aaa"):
    aws.functions.append({"FunctionName": name, "VpcConfig": {"VpcId": vpc, "SubnetIds": subnets}})


def test_lambda_outside_the_allowed_zones(private_vpc, run):
    function(private_vpc, "report", ["subnet-one", "subnet-two"])
    function(private_vpc, "ingest", ["subnet-one"])
    private_vpc.functions.append({"FunctionName": "no-vpc"})
    items = found(run(lambda_allowed_az_ids={"vpc-0aaa": ["use1-az4"]}), LAMBDA)
    assert set(items) == {("report", "")}
    assert "use1-az6" in items[("report", "")].message


def test_lambda_in_a_vpc_without_a_list_gets_no_opinion(private_vpc, run):
    function(private_vpc, "report", ["subnet-two"])
    assert found(run(lambda_allowed_az_ids={"vpc-0bbb": ["use1-az4"]}), LAMBDA) == {}


def test_functions_are_not_listed_when_no_zones_are_configured(private_vpc, run):
    report = run()
    assert private_vpc.called("ListFunctions") == []
    assert report.not_checked == []


def test_every_page_of_functions_is_read(private_vpc, run):
    private_vpc.page_size = 1
    for name in ("one", "two", "three"):
        function(private_vpc, name, ["subnet-two"])
    assert len(found(run(lambda_allowed_az_ids={"vpc-0aaa": ["use1-az4"]}), LAMBDA)) == 3


def test_lambda_denied(private_vpc, run):
    private_vpc.errors["ListFunctions"] = client_error("ListFunctions", "AccessDeniedException")
    report = run(lambda_allowed_az_ids={"vpc-0aaa": ["use1-az4"]})
    entry = next(item for item in report.not_checked if LAMBDA in item.rules)
    assert "access denied to lambda:ListFunctions" in entry.why


def test_lambda_in_a_subnet_that_cannot_be_seen(private_vpc, run):
    function(private_vpc, "report", ["subnet-gone"])
    report = run(lambda_allowed_az_ids={"vpc-0aaa": ["use1-az4"]})
    assert found(report, LAMBDA) == {}
    entry = next(item for item in report.not_checked if item.resource == "report")
    assert "subnet-gone" in entry.why


# ---- EFS ----------------------------------------------------------------------


def file_system(aws, fs_id, zones, **extra):
    aws.file_systems.append(
        {
            "FileSystemId": fs_id,
            "OwnerId": "123456789012",
            "CreationToken": fs_id,
            "CreationTime": aws.nat_gateways[0]["CreateTime"],
            "LifeCycleState": "available",
            "NumberOfMountTargets": len(zones),
            "SizeInBytes": {"Value": 1},
            "PerformanceMode": "generalPurpose",
            "Tags": [],
            **extra,
        }
    )
    for zone in zones:
        aws.mount_targets.append(
            {
                "MountTargetId": f"fsmt-{fs_id}-{zone}",
                "FileSystemId": fs_id,
                "SubnetId": "subnet-0123456789abcdef0",
                "LifeCycleState": "available",
                "AvailabilityZoneId": zone,
                "VpcId": "vpc-0aaa",
            }
        )


def test_efs_without_a_mount_target_in_a_used_zone(private_vpc, run):
    file_system(private_vpc, "fs-0aaa", ["use1-az4"])
    items = found(run(), EFS)
    assert set(items) == {("fs-0aaa", "use1-az6")}
    assert items[("fs-0aaa", "use1-az6")].severity == "medium"


def test_efs_in_every_used_zone(private_vpc, run):
    private_vpc.subnet("subnet-empty", "use1-az1")
    private_vpc.route_table("rtb-empty", [], ["subnet-empty"])
    file_system(private_vpc, "fs-0aaa", ["use1-az4", "use1-az6"])
    private_vpc.page_size = 1
    report = run()
    assert found(report, EFS) == {}
    assert report.not_checked == []


def test_one_zone_file_system_cannot_have_a_second_mount_target(private_vpc, run):
    file_system(private_vpc, "fs-0aaa", ["use1-az4"], AvailabilityZoneId="use1-az4")
    assert found(run(), EFS) == {}


def test_file_system_with_no_mount_target_belongs_to_no_vpc(private_vpc, run):
    file_system(private_vpc, "fs-0aaa", [])
    assert found(run(), EFS) == {}


def test_efs_denied(private_vpc, run):
    file_system(private_vpc, "fs-0aaa", ["use1-az4"])
    private_vpc.errors["DescribeMountTargets"] = client_error("DescribeMountTargets", "AccessDeniedException")
    report = run()
    assert found(report, EFS) == {}
    assert any(EFS in entry.rules for entry in report.not_checked)


def test_a_service_that_does_not_exist_in_the_partition(private_vpc, run):
    private_vpc.errors["DescribeFileSystems"] = EndpointConnectionError(endpoint_url="https://efs.example")
    report = run()
    entry = next(item for item in report.not_checked if EFS in item.rules)
    assert "partition" in entry.why


# ---- Transit Gateway ----------------------------------------------------------


def test_attachment_misses_a_used_zone(private_vpc, run):
    private_vpc.attachment("tgw-attach-0aaa", ["subnet-one"])
    items = found(run(), TGW_AZ)
    assert set(items) == {("tgw-attach-0aaa", "use1-az6")}
    assert items[("tgw-attach-0aaa", "use1-az6")].severity == "high"


def test_attachment_in_every_used_zone(private_vpc, run):
    private_vpc.attachment("tgw-attach-0aaa", ["subnet-one", "subnet-two"])
    assert found(run(), TGW_AZ) == {}


def test_the_attachments_own_interfaces_do_not_make_a_zone_used(private_vpc, run):
    private_vpc.subnet("subnet-tgw", "use1-az1")
    private_vpc.route_table("rtb-tgw", [], ["subnet-tgw"])
    private_vpc.interface("eni-tgw", "subnet-tgw", kind="transit_gateway")
    private_vpc.attachment("tgw-attach-0aaa", ["subnet-one", "subnet-two"])
    assert found(run(), TGW_AZ) == {}


def test_another_accounts_attachment_is_left_to_that_account(private_vpc, run):
    private_vpc.attachment("tgw-attach-0bbb", ["subnet-far"], vpc="vpc-0ccc", owner="210987654321")
    report = run()
    assert found(report, TGW_AZ) == {}
    assert report.not_checked == []


def test_appliance_mode_off_with_a_firewall_on_the_path(private_vpc, run):
    private_vpc.firewall_endpoint("vpce-fw", "subnet-one")
    private_vpc.route_tables[1]["Routes"] = [{"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "vpce-fw"}]
    private_vpc.attachment("tgw-attach-0aaa", ["subnet-one", "subnet-two"])
    item = found(run(), APPLIANCE)[("tgw-attach-0aaa", "")]
    assert item.severity == "high"
    assert "ApplianceModeSupport" in item.fix


def test_appliance_mode_off_when_the_attachment_does_not_route_to_the_firewall(private_vpc, run):
    private_vpc.firewall_endpoint("vpce-fw", "subnet-one")
    private_vpc.attachment("tgw-attach-0aaa", ["subnet-one", "subnet-two"])
    assert found(run(), APPLIANCE)[("tgw-attach-0aaa", "")].severity == "medium"


def test_appliance_mode_on(private_vpc, run):
    private_vpc.firewall_endpoint("vpce-fw", "subnet-one")
    private_vpc.attachment("tgw-attach-0aaa", ["subnet-one", "subnet-two"], appliance="enable")
    assert found(run(), APPLIANCE) == {}


def test_appliance_mode_is_not_needed_without_a_firewall(private_vpc, run):
    private_vpc.attachment("tgw-attach-0aaa", ["subnet-one", "subnet-two"])
    assert found(run(), APPLIANCE) == {}


def test_transit_gateway_denied(private_vpc, run):
    private_vpc.errors["DescribeTransitGatewayVpcAttachments"] = client_error(
        "DescribeTransitGatewayVpcAttachments"
    )
    report = run()
    entry = next(item for item in report.not_checked if APPLIANCE in item.rules)
    assert {TGW_AZ, APPLIANCE, GWLB_ROUTE} <= set(entry.rules)


# ---- Gateway Load Balancer ----------------------------------------------------


def balancer(aws, arn, kind, cross_zone):
    aws.load_balancers.append({"LoadBalancerArn": arn, "LoadBalancerName": "inspect", "Type": kind})
    aws.load_balancer_attributes[arn] = {"load_balancing.cross_zone.enabled": cross_zone}


def test_gateway_load_balancer_with_cross_zone_on(private_vpc, run):
    balancer(private_vpc, GWLB_ARN, "gateway", "true")
    items = found(run(), GWLB_CROSS)
    assert set(items) == {(GWLB_ARN, "")}


def test_gateway_load_balancer_with_cross_zone_off(private_vpc, run):
    balancer(private_vpc, GWLB_ARN, "gateway", "false")
    assert found(run(), GWLB_CROSS) == {}


def test_other_load_balancers_are_not_read(private_vpc, run):
    balancer(private_vpc, ALB_ARN, "application", "true")
    assert found(run(), GWLB_CROSS) == {}
    assert private_vpc.called("DescribeLoadBalancerAttributes") == []


def test_load_balancer_attributes_denied(private_vpc, run):
    balancer(private_vpc, GWLB_ARN, "gateway", "true")
    private_vpc.errors["DescribeLoadBalancerAttributes"] = client_error(
        "DescribeLoadBalancerAttributes", "AccessDenied"
    )
    report = run()
    assert found(report, GWLB_CROSS) == {}
    assert any(GWLB_CROSS in entry.rules for entry in report.not_checked)


def test_attachment_subnet_routes_to_an_endpoint_in_another_zone(private_vpc, run):
    private_vpc.firewall_endpoint("vpce-fw", "subnet-one")
    private_vpc.route_tables[1]["Routes"] = [{"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "vpce-fw"}]
    private_vpc.attachment("tgw-attach-0aaa", ["subnet-one", "subnet-two"], appliance="enable")
    items = found(run(), GWLB_ROUTE)
    assert set(items) == {("subnet-two", "vpce-fw")}
    assert "use1-az4" in items[("subnet-two", "vpce-fw")].message
