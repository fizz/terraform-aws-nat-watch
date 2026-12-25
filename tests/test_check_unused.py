"""The look before an unused NAT gateway is deleted, and the button that starts it."""

import importlib.util
import json
from pathlib import Path

import boto3
import nat_watch
import pytest
from conftest import GIB, NOW, nat_day, nat_route

INTRODUCTION = "This comes from nat-watch. Its code is in github.com/example/infra."
PRESS = {"add-endpoint": "nat-watch-add-endpoint", "remove-nat": "nat-watch-remove-nat"}


@pytest.fixture
def idle(private_vpc):
    addresses = [{"AllocationId": "eipalloc-1", "PublicIp": "198.51.100.9", "NetworkInterfaceId": "eni-9"}]
    private_vpc.nat("nat-0bbb", "subnet-public", bytes_per_day=nat_day(0, 0), NatGatewayAddresses=addresses)
    return private_vpc


@pytest.fixture
def look(aws, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    path = Path(__file__).parents[1] / "runbooks" / "check_unused.py"
    spec = importlib.util.spec_from_file_location("check_unused", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "utc_now", lambda: NOW)

    def looker(nat_id="nat-0bbb", **changes):
        event = {
            "NatGatewayId": nat_id,
            "IdleDays": "14",
            "ReleaseAddresses": "true",
            "PricePerHour": "0.045",
            "Introduction": INTRODUCTION,
        }
        return module.handler({**event, **changes}, None)

    return looker


def test_an_unused_gateway_may_go_and_its_address_too(idle, look):
    found = look()
    assert found["HasAddresses"] == "true" and found["Addresses"] == ["eipalloc-1"]
    assert found["Subject"] == "Deleted nat-0bbb: $32.40 a month for nothing"
    assert "198.51.100.9" in found["Message"] and found["Message"].endswith(INTRODUCTION)


def test_the_address_can_stay(idle, look):
    found = look(ReleaseAddresses="false")
    assert found["HasAddresses"] == "false" and found["Addresses"] == ["none"]
    assert "still costs" in found["Message"]


def test_a_private_gateway_has_no_address_to_release(private_vpc, look):
    private_vpc.nat("nat-0bbb", "subnet-public", bytes_per_day=nat_day(0, 0))
    assert look()["HasAddresses"] == "false"


def test_a_gateway_in_use_is_never_deleted(private_vpc, look):
    with pytest.raises(RuntimeError, match="nat-0aaa is in use"):
        look("nat-0aaa")


def test_one_byte_is_use(idle, look):
    idle.nat_bytes[("nat-0bbb", None)] = nat_day(0, 1 / 14)
    with pytest.raises(RuntimeError, match="in use"):
        look()


def test_a_gateway_younger_than_the_window_stays(private_vpc, look):
    private_vpc.nat("nat-0bbb", "subnet-public", age_days=3, bytes_per_day=nat_day(0, 0))
    with pytest.raises(RuntimeError, match="too new"):
        look()


def test_a_regional_gateway_is_asked_for_each_zone(private_vpc, look):
    private_vpc.nat("nat-0bbb", AvailabilityMode="regional", VpcId="vpc-0aaa")
    private_vpc.nat_gateways[-1]["VpcId"] = private_vpc.subnets[0]["VpcId"]
    private_vpc.nat_bytes[("nat-0bbb", private_vpc.subnets[0]["AvailabilityZone"])] = nat_day(0, GIB)
    with pytest.raises(RuntimeError, match="in use"):
        look()


def test_missing_figures_are_not_zero(idle, look):
    idle.metric_status = "InternalError"
    with pytest.raises(RuntimeError, match="CloudWatch"):
        look()


def test_a_gateway_that_is_gone_or_on_its_way_out_is_left_alone(idle, look):
    idle.nat_gateways[-1]["State"] = "deleting"
    with pytest.raises(RuntimeError, match="deleting"):
        look()


def test_it_names_the_routes_that_lead_nowhere_now(idle, look):
    idle.route_table("rtb-old", [nat_route("nat-0bbb")])
    message = look()["Message"]
    assert "rtb-old" in message and "rtb-private" not in message
    assert "no way out" in message


# ---- the button in the report --------------------------------------------------


@pytest.fixture
def report(aws, monkeypatch, session):
    monkeypatch.setattr(boto3, "Session", lambda **options: session)
    monkeypatch.setattr(nat_watch, "utc_now", lambda: NOW)

    def reporter(press=PRESS, **settings):
        event = {
            "Name": "nat-watch",
            "StateTable": "nat-watch",
            "TopicArn": "arn:aws:sns:us-east-1:123456789012:nat-watch",
            "MetricNamespace": "NatWatch",
            "Introduction": INTRODUCTION,
            "FixDocument": "",
            "FixVersion": "",
            "PressJson": json.dumps(press),
            "ConfigJson": json.dumps(settings),
        }
        nat_watch.handler(event, None)
        return aws.published[-1]["Message"]

    return reporter


def test_the_report_offers_to_delete_the_gateway(idle, report):
    message = report()
    assert "automation/execute/nat-watch-remove-nat?region=us-east-1#NatGatewayId=nat-0bbb" in message
    assert (
        "aws ssm start-automation-execution --document-name nat-watch-remove-nat --region us-east-1 "
        "--parameters NatGatewayId=nat-0bbb" in message
    )
    assert "does not come back" in message


def test_the_report_offers_to_add_the_endpoint_once_for_each_table(private_vpc, report):
    private_vpc.vpc_endpoints.clear()
    message = report()
    button = "RouteTableIds=rtb-private,Services=s3,OnlyIfEmpty=false"  # the AWS CLI refuses spaces
    assert message.count(button) == 1


def test_no_button_for_a_runbook_that_does_not_exist(idle, report):
    message = report({"add-endpoint": "nat-watch-add-endpoint"})
    assert "nat-0bbb" in message and "remove-nat" not in message


def test_a_gateway_that_is_only_quiet_now_gets_no_button(private_vpc, report):
    private_vpc.nat("nat-0bbb", "subnet-public", bytes_per_day=nat_day(1, 1))
    assert "remove-nat" not in report(notify_min_severity="info")
