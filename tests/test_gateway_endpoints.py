"""missing-gateway-endpoint, and the collection every other check relies on."""

from conftest import GIB, client_error, nat_day, nat_route

RULE = "missing-gateway-endpoint"


def found(report, rule=RULE):
    return {(item.resource, item.scope): item for item in report.findings if item.rule == rule}


def drop_endpoints(aws):
    aws.vpc_endpoints.clear()


def test_covered_route_table_has_no_finding(private_vpc, run):
    report = run()
    assert found(report) == {}
    assert report.not_checked == []


def test_used_subnet_without_endpoints_is_reported_once_per_service(private_vpc, run):
    drop_endpoints(private_vpc)
    items = found(run())
    assert set(items) == {
        ("subnet-one", "s3"),
        ("subnet-one", "dynamodb"),
        ("subnet-two", "s3"),
        ("subnet-two", "dynamodb"),
    }
    assert {item.severity for item in items.values()} == {"medium"}


def test_message_gives_the_nat_volume_as_a_ceiling_not_as_the_saving(private_vpc, run):
    """How much of the NAT traffic goes to S3 is unknown, so no cost is claimed."""
    drop_endpoints(private_vpc)
    item = found(run())[("subnet-one", "s3")]
    assert item.monthly_cost is None
    assert "90 GB" in item.message
    assert "$4.05" in item.message


def test_services_are_configurable(private_vpc, run):
    report = run(services=["s3express"])
    assert set(found(report)) == {("subnet-one", "s3express"), ("subnet-two", "s3express")}


def test_an_endpoint_on_another_route_table_does_not_count(private_vpc, run):
    drop_endpoints(private_vpc)
    private_vpc.gateway_endpoint("vpce-s3", "s3", ["rtb-other"])
    item = found(run(services=["s3"]))[("subnet-one", "s3")]
    assert "vpce-s3" in item.fix
    assert "rtb-private" in item.fix


def test_an_endpoint_being_deleted_does_not_count(private_vpc, run):
    drop_endpoints(private_vpc)
    private_vpc.gateway_endpoint("vpce-s3", "s3", ["rtb-private"], state="deleting")
    assert ("subnet-one", "s3") in found(run(services=["s3"]))


def test_subnet_with_no_interfaces_is_informational(private_vpc, run):
    drop_endpoints(private_vpc)
    private_vpc.interfaces = [item for item in private_vpc.interfaces if item["SubnetId"] != "subnet-two"]
    items = found(run(services=["s3"]))
    assert items[("subnet-one", "s3")].severity == "medium"
    assert items[("subnet-two", "s3")].severity == "info"


def test_nat_and_load_balancer_interfaces_are_not_use(private_vpc, run):
    drop_endpoints(private_vpc)
    private_vpc.interfaces.clear()
    private_vpc.interface("eni-nat", "subnet-one", kind="nat_gateway")
    private_vpc.interface("eni-nat-old-spelling", "subnet-one", kind="natGateway")
    private_vpc.interface("eni-alb", "subnet-two", description="ELB app/web/0123456789abcdef")
    private_vpc.interface("eni-efs", "subnet-two", description="EFS mount target for fs-0aaa (fsmt-0aaa)")
    private_vpc.interface("eni-detached", "subnet-two", status="available")
    assert {item.severity for item in found(run()).values()} == {"info"}


def test_transit_gateway_interfaces_do_not_need_a_gateway_endpoint(private_vpc, run):
    """A gateway endpoint only serves traffic that starts in its own VPC."""
    drop_endpoints(private_vpc)
    private_vpc.interfaces = [item for item in private_vpc.interfaces if item["SubnetId"] != "subnet-two"]
    private_vpc.interface("eni-tgw", "subnet-two", kind="transit_gateway")
    assert found(run(services=["s3"]))[("subnet-two", "s3")].severity == "info"


def test_subnet_without_its_own_association_uses_the_main_route_table(private_vpc, run):
    private_vpc.subnet("subnet-new", "use1-az1")
    private_vpc.interface("eni-new", "subnet-new")
    private_vpc.route_table("rtb-main", [nat_route("nat-0aaa")], main=True)
    items = found(run(services=["s3"]))
    assert set(items) == {("subnet-new", "s3")}
    assert "rtb-main" in items[("subnet-new", "s3")].fix


def test_main_route_table_of_another_vpc_is_not_borrowed(private_vpc, run):
    private_vpc.subnet("subnet-new", "use1-az1")
    private_vpc.interface("eni-new", "subnet-new")
    private_vpc.route_table("rtb-main", [nat_route("nat-0aaa")], main=True, vpc="vpc-0bbb")
    report = run(services=["s3"])
    assert found(report) == {}
    assert any("subnet-new" in entry.what for entry in report.not_checked)


def test_explicit_association_wins_over_the_main_table(private_vpc, run):
    private_vpc.route_table("rtb-main", [], main=True)
    drop_endpoints(private_vpc)
    assert ("subnet-one", "s3") in found(run(services=["s3"]))


def test_subnet_that_routes_to_an_internet_gateway_is_not_reported(private_vpc, run):
    drop_endpoints(private_vpc)
    private_vpc.interface("eni-public", "subnet-public")
    assert ("subnet-public", "s3") not in found(run())


def test_blackhole_and_narrow_nat_routes_are_not_a_default_route(private_vpc, run):
    drop_endpoints(private_vpc)
    private_vpc.route_tables[1]["Routes"] = [
        nat_route("nat-gone", state="blackhole"),
        nat_route("nat-0aaa", destination="198.51.100.0/24"),
    ]
    assert found(run()) == {}


def test_interface_endpoint_with_private_dns_already_keeps_traffic_off_the_nat(private_vpc, run):
    drop_endpoints(private_vpc)
    endpoint = {
        "VpcEndpointId": "vpce-s3-interface",
        "VpcEndpointType": "Interface",
        "VpcId": "vpc-0aaa",
        "ServiceName": "com.amazonaws.us-east-1.s3",
        "State": "available",
        "PrivateDnsEnabled": True,
        "DnsOptions": {"PrivateDnsOnlyForInboundResolverEndpoint": False},
    }
    private_vpc.vpc_endpoints.append(endpoint)
    item = found(run(services=["s3"]))[("subnet-one", "s3")]
    assert item.severity == "info"
    assert "vpce-s3-interface" in item.message

    endpoint["DnsOptions"]["PrivateDnsOnlyForInboundResolverEndpoint"] = True
    assert found(run(services=["s3"]))[("subnet-one", "s3")].severity == "medium"


def test_subnets_shared_from_another_account_are_left_to_their_owner(private_vpc, run):
    drop_endpoints(private_vpc)
    private_vpc.subnet("subnet-shared", "use1-az1", vpc="vpc-0ccc", owner="210987654321")
    private_vpc.interface("eni-shared", "subnet-shared", vpc="vpc-0ccc")
    report = run()
    assert not [key for key in found(report) if key[0] == "subnet-shared"]
    assert report.not_checked == []


def test_every_page_is_read(private_vpc, run):
    drop_endpoints(private_vpc)
    private_vpc.page_size = 1
    items = found(run(services=["s3"]))
    assert set(items) == {("subnet-one", "s3"), ("subnet-two", "s3")}
    assert "90 GB" in items[("subnet-one", "s3")].message
    assert len(private_vpc.called("DescribeSubnets")) == 3


def test_denied_call_is_not_checked_and_never_clean(private_vpc, run):
    private_vpc.errors["DescribeVpcEndpoints"] = client_error("DescribeVpcEndpoints")
    report = run()
    assert found(report) == {}
    entry = next(item for item in report.not_checked if "VPC endpoints" in item.what)
    assert "access denied" in entry.why
    assert "ec2:DescribeVpcEndpoints" in entry.why
    assert RULE in entry.rules


def test_failed_metrics_do_not_stop_the_endpoint_check(private_vpc, run):
    drop_endpoints(private_vpc)
    private_vpc.errors["GetMetricData"] = client_error("GetMetricData", "AccessDenied")
    report = run(services=["s3"])
    assert found(report)[("subnet-one", "s3")].severity == "medium"
    assert [entry.what for entry in report.not_checked] == ["NAT gateway traffic"]


def test_volume_is_upload_plus_download(private_vpc, run):
    drop_endpoints(private_vpc)
    private_vpc.nat_bytes[("nat-0aaa", None)] = nat_day(0, 10 * GIB)
    assert "300 GB" in found(run())[("subnet-one", "s3")].message
