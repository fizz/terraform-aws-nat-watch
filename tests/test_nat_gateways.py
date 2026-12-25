"""nat-cross-az, nat-no-traffic and nat-no-used-subnet."""

import pytest
from conftest import GIB, client_error, nat_day, nat_route
from test_gateway_endpoints import found

CROSS, IDLE, UNUSED = "nat-cross-az", "nat-no-traffic", "nat-no-used-subnet"


def monthly(gib):
    """Per-day upload and download that add up to this many GB in 30 days."""
    return nat_day(gib * GIB / 60, gib * GIB / 60)


# ---- another AZ ID ------------------------------------------------------------


def test_below_break_even_one_nat_is_the_cheaper_choice(private_vpc, run):
    item = found(run(), CROSS)[("nat-0aaa", "use1-az6")]
    assert item.severity == "info"
    assert "subnet-two" in item.message
    assert "3,240 GB" in item.message
    assert "cheaper" in item.message
    assert item.monthly_cost == pytest.approx(0.90)


def test_above_break_even_a_second_nat_is_worth_it(private_vpc, run):
    private_vpc.nat_bytes[("nat-0aaa", None)] = monthly(5000)
    item = found(run(), CROSS)[("nat-0aaa", "use1-az6")]
    assert item.severity == "medium"
    assert item.monthly_cost == pytest.approx(50.0)
    assert "up to" in item.message


def test_break_even_follows_the_prices(private_vpc, run):
    private_vpc.nat_bytes[("nat-0aaa", None)] = monthly(1700)
    assert found(run(), CROSS)[("nat-0aaa", "use1-az6")].severity == "info"
    assert found(run(cross_az_gb_price=0.02), CROSS)[("nat-0aaa", "use1-az6")].severity == "medium"
    assert found(run(nat_hourly_price=0.02), CROSS)[("nat-0aaa", "use1-az6")].severity == "medium"


def test_same_az_id_with_a_different_az_name_is_not_cross_az(private_vpc, run):
    """AZ names can differ for one place, for example across a shared VPC."""
    subnet = next(item for item in private_vpc.subnets if item["SubnetId"] == "subnet-two")
    subnet["AvailabilityZoneId"] = "use1-az4"
    assert found(run(), CROSS) == {}


def test_same_az_name_with_a_different_az_id_is_cross_az(private_vpc, run):
    subnet = next(item for item in private_vpc.subnets if item["SubnetId"] == "subnet-two")
    subnet["AvailabilityZone"] = "us-east-1a"
    assert set(found(run(), CROSS)) == {("nat-0aaa", "use1-az6")}


def test_an_unused_subnet_sends_nothing_across_zones(private_vpc, run):
    private_vpc.interfaces = [item for item in private_vpc.interfaces if item["SubnetId"] != "subnet-two"]
    assert found(run(), CROSS) == {}


def test_a_transit_gateway_subnet_uses_the_nat(private_vpc, run):
    private_vpc.interfaces = [item for item in private_vpc.interfaces if item["SubnetId"] != "subnet-two"]
    private_vpc.interface("eni-tgw", "subnet-two", kind="transit_gateway")
    assert set(found(run(), CROSS)) == {("nat-0aaa", "use1-az6")}


def test_without_metrics_the_cross_az_check_is_not_checked(private_vpc, run):
    private_vpc.errors["GetMetricData"] = client_error("GetMetricData", "AccessDenied")
    report = run()
    assert found(report, CROSS) == {}
    entry = report.not_checked[0]
    assert entry.what == "NAT gateway traffic"
    assert "access denied to cloudwatch:GetMetricData" in entry.why
    assert {CROSS, IDLE} <= set(entry.rules)


def test_incomplete_metric_data_is_not_checked(private_vpc, run):
    private_vpc.metric_status = "InternalError"
    report = run()
    assert found(report, CROSS) == {}
    assert [entry.what for entry in report.not_checked] == ["NAT gateway traffic"]
    assert "InternalError" in report.not_checked[0].why


# ---- regional NAT gateways ----------------------------------------------------


def regional(aws, provision, zones, per_day):
    """Replace the zonal gateway with a regional one of the same id."""
    aws.nat_gateways.clear()
    aws.nat_bytes.clear()
    aws.nat(
        "nat-0aaa",
        AvailabilityMode="regional",
        AutoProvisionZones=provision,
        NatGatewayAddresses=[
            {"AvailabilityZone": name, "AvailabilityZoneId": az_id, "Status": "succeeded"}
            for name, az_id in zones.items()
        ],
    )
    for name in zones:
        aws.nat_bytes[("nat-0aaa", name)] = per_day


def test_automatic_regional_nat_covers_every_az(private_vpc, run):
    regional(private_vpc, "enabled", {"us-east-1a": "use1-az4"}, monthly(5000))
    report = run()
    assert found(report, CROSS) == {}
    assert report.not_checked == []


def test_manual_regional_nat_is_judged_by_the_zones_it_has(private_vpc, run):
    regional(private_vpc, "disabled", {"us-east-1a": "use1-az4"}, monthly(5000))
    item = found(run(), CROSS)[("nat-0aaa", "use1-az6")]
    assert item.severity == "medium"
    assert "address" in item.fix


def test_regional_nat_traffic_is_the_sum_over_its_zones(private_vpc, run):
    """Regional NAT metrics carry an AvailabilityZone dimension. Asking without it returns nothing."""
    zones = {"us-east-1a": "use1-az4", "us-east-1b": "use1-az6"}
    regional(private_vpc, "enabled", zones, monthly(100))
    private_vpc.vpc_endpoints.clear()
    report = run(services=["s3"])
    assert found(report, IDLE) == {}
    assert "200 GB" in found(report)[("subnet-one", "s3")].message


def test_idle_regional_nat_costs_an_hourly_charge_per_zone(private_vpc, run):
    zones = {"us-east-1a": "use1-az4", "us-east-1b": "use1-az6"}
    regional(private_vpc, "enabled", zones, nat_day(0, 0))
    assert found(run(), IDLE)[("nat-0aaa", "")].monthly_cost == pytest.approx(64.80)


def test_an_old_boto3_that_drops_the_regional_fields(private_vpc, run):
    """boto3 discards fields it does not know. A gateway with no subnet is regional all the same."""
    regional(private_vpc, "enabled", {"us-east-1a": "use1-az4"}, monthly(100))
    gateway = private_vpc.nat_gateways[0]
    del gateway["AvailabilityMode"], gateway["AutoProvisionZones"]
    gateway["NatGatewayAddresses"] = [{"Status": "succeeded"}]
    report = run()
    assert found(report, IDLE) == {}
    assert found(report, CROSS) == {}
    assert report.not_checked == []


# ---- no traffic ---------------------------------------------------------------


def test_busy_nat_is_not_idle(private_vpc, run):
    assert found(run(), IDLE) == {}


def test_nat_with_zero_bytes_is_reported_with_its_hourly_cost(private_vpc, run):
    private_vpc.nat_bytes[("nat-0aaa", None)] = nat_day(0, 0)
    item = found(run(), IDLE)[("nat-0aaa", "")]
    assert item.severity == "medium"
    assert item.monthly_cost == pytest.approx(32.40)
    assert "14 days" in item.message


def test_a_nat_with_no_data_points_at_all_is_idle(private_vpc, run):
    private_vpc.nat_bytes.clear()
    assert "CloudWatch shows no bytes" in found(run(), IDLE)[("nat-0aaa", "")].message


def test_downloads_alone_keep_a_nat_busy(private_vpc, run):
    private_vpc.nat_bytes[("nat-0aaa", None)] = nat_day(0, 1)
    assert found(run(), IDLE) == {}


def test_a_nat_younger_than_the_window_is_not_called_idle(private_vpc, run):
    private_vpc.nat_bytes[("nat-0aaa", None)] = nat_day(0, 0)
    private_vpc.nat_gateways[0]["CreateTime"] = private_vpc.nat_gateways[0]["CreateTime"].replace(
        year=2026, month=1, day=25
    )
    assert found(run(), IDLE) == {}
    assert ("nat-0aaa", "") in found(run(idle_days=3), IDLE)


def test_a_young_nat_is_scaled_by_its_age(private_vpc, run):
    """300 GB in the three days it has existed is 3,000 GB a month, not 643."""
    private_vpc.vpc_endpoints.clear()
    private_vpc.nat_gateways[0]["CreateTime"] = private_vpc.nat_gateways[0]["CreateTime"].replace(
        year=2026, month=1, day=28
    )
    private_vpc.nat_bytes[("nat-0aaa", None)] = nat_day(0, 100 * GIB * 3 / 14)
    assert "3,000 GB" in found(run())[("subnet-one", "s3")].message


# ---- no used subnet -----------------------------------------------------------


def test_nat_that_serves_only_empty_subnets(private_vpc, run):
    private_vpc.interfaces = [item for item in private_vpc.interfaces if item["SubnetId"] == "subnet-public"]
    item = found(run(), UNUSED)[("nat-0aaa", "")]
    assert item.severity == "info"
    assert item.monthly_cost == pytest.approx(32.40)


def test_nat_in_no_route_table(private_vpc, run):
    private_vpc.nat("nat-0bbb", "subnet-public", bytes_per_day=nat_day(1, 1))
    assert set(found(run(), UNUSED)) == {("nat-0bbb", "")}


def test_a_narrow_route_counts_as_serving(private_vpc, run):
    private_vpc.nat("nat-0bbb", "subnet-public", bytes_per_day=nat_day(1, 1))
    private_vpc.route_tables[1]["Routes"].append(nat_route("nat-0bbb", destination="198.51.100.0/24"))
    assert found(run(), UNUSED) == {}


def test_an_idle_nat_is_reported_once_not_twice(private_vpc, run):
    private_vpc.nat("nat-0bbb", "subnet-public", bytes_per_day=nat_day(0, 0))
    report = run()
    assert set(found(report, IDLE)) == {("nat-0bbb", "")}
    assert found(report, UNUSED) == {}


def test_a_nat_made_today_gets_time_for_its_routes(private_vpc, run):
    private_vpc.nat("nat-0bbb", "subnet-public", age_days=0, bytes_per_day=nat_day(1, 1))
    assert found(run(), UNUSED) == {}


def test_a_deleted_nat_is_ignored(private_vpc, run):
    private_vpc.nat("nat-0bbb", "subnet-public", bytes_per_day=nat_day(0, 0), State="deleted")
    report = run()
    assert found(report, IDLE) == {}
    assert found(report, UNUSED) == {}


# ---- failures -----------------------------------------------------------------


def test_the_root_failure_names_every_rule_it_stopped(private_vpc, run):
    private_vpc.errors["DescribeRouteTables"] = client_error("DescribeRouteTables")
    report = run()
    entry = next(item for item in report.not_checked if item.what == "route tables")
    assert {"missing-gateway-endpoint", CROSS, UNUSED} <= set(entry.rules)
    assert not [item for item in report.not_checked if item.what == "subnet routing"]


def test_a_bug_in_one_check_does_not_hide_the_others(private_vpc, run, monkeypatch):
    import nat_watch

    def broken(account):
        raise KeyError("Surprise")
        yield

    monkeypatch.setitem(nat_watch.CHECKS, IDLE, (broken, ()))
    report = run()
    assert ("nat-0aaa", "use1-az6") in found(report, CROSS)
    entry = next(item for item in report.not_checked if IDLE in item.rules)
    assert "KeyError" in entry.why
