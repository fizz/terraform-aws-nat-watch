"""The fix for a missing gateway endpoint: who hands it over, and what it does."""

import importlib.util
import json
from pathlib import Path

import boto3
import nat_watch
import pytest
from conftest import NOW, VPC, client_error, nat_route

TOPIC = "arn:aws:sns:us-east-1:123456789012:nat-watch"
INTRODUCTION = "This comes from nat-watch. Its code is in github.com/example/infra."
ONE_BUCKET = {
    "Statement": [
        {"Effect": "Allow", "Principal": "*", "Action": "*", "Resource": "arn:aws:s3:::only-this/*"}
    ]
}


@pytest.fixture
def new_subnet(private_vpc):
    """A subnet somebody just made, with its own route table and nothing in it."""
    private_vpc.subnet("subnet-new", "use1-az4")
    private_vpc.route_table("rtb-new", [nat_route("nat-0aaa")], ["subnet-new"])
    return private_vpc


# ---- the checker hands it over -------------------------------------------------


@pytest.fixture
def check(aws, monkeypatch, session):
    monkeypatch.setattr(boto3, "Session", lambda **options: session)
    monkeypatch.setattr(nat_watch, "utc_now", lambda: NOW)

    def checker(fix="nat-watch-add-endpoint", **settings):
        return nat_watch.handler(
            {
                "Name": "nat-watch",
                "StateTable": "nat-watch",
                "TopicArn": TOPIC,
                "MetricNamespace": "NatWatch",
                "Introduction": INTRODUCTION,
                "FixDocument": fix,
                "FixVersion": "3" if fix else "",
                "PressJson": "{}",
                "ConfigJson": json.dumps(settings),
            },
            None,
        )

    return checker


def test_an_empty_new_subnet_is_handled_not_reported(new_subnet, check):
    check(notify_min_severity="info")
    (started,) = new_subnet.started
    assert started["DocumentName"] == "nat-watch-add-endpoint"
    assert started["DocumentVersion"] == "3"
    assert started["Parameters"] == {
        "VpcId": [VPC],
        "RouteTableIds": ["rtb-new"],
        "Services": ["dynamodb", "s3"],
        "OnlyIfEmpty": ["true"],
    }
    assert all("subnet-new" not in item["Message"] for item in new_subnet.published)
    assert not any("subnet-new" in key for key in new_subnet.saved["findings"])


def test_a_subnet_with_something_in_it_is_reported_not_handled(new_subnet, check):
    new_subnet.interface("eni-new", "subnet-new")
    check()
    assert new_subnet.started == []
    assert "subnet-new" in new_subnet.published[0]["Message"]


def test_anything_attached_counts_even_plumbing(new_subnet, check):
    new_subnet.interface("eni-new", "subnet-new", description="ELB app/web")
    check()
    assert new_subnet.started == []


def test_a_busy_neighbour_on_the_same_route_table_stops_it(new_subnet, check):
    new_subnet.subnet("subnet-busy", "use1-az6")
    new_subnet.route_tables[-1]["Associations"].append({"Main": False, "SubnetId": "subnet-busy"})
    new_subnet.interface("eni-busy", "subnet-busy")
    check()
    assert new_subnet.started == []


def test_an_endpoint_that_lets_in_only_some_buckets_is_left_alone(new_subnet, check):
    new_subnet.vpc_endpoints[0]["PolicyDocument"] = json.dumps(ONE_BUCKET)
    check()
    assert new_subnet.started[0]["Parameters"]["Services"] == ["dynamodb"]
    assert "subnet-new" in new_subnet.published[0]["Message"]


def test_an_ignored_subnet_is_nobodys_business(new_subnet, check):
    check(ignore=[{"rule": "missing-gateway-endpoint", "resource": "subnet-new"}])
    assert new_subnet.started == []


def test_without_the_fix_it_is_reported(new_subnet, check):
    check(fix="")
    assert new_subnet.started == []
    assert "subnet-new" in new_subnet.published[0]["Message"]


def test_a_fix_that_will_not_start_is_reported(new_subnet, check):
    new_subnet.errors["StartAutomationExecution"] = client_error("StartAutomationExecution")
    check()
    assert "subnet-new" in new_subnet.published[0]["Message"]


# ---- the fix -------------------------------------------------------------------


@pytest.fixture
def fix(aws, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    path = Path(__file__).parents[1] / "runbooks" / "add_endpoint.py"
    spec = importlib.util.spec_from_file_location("add_endpoint", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)

    def run(**changes):
        event = {
            "Name": "nat-watch",
            "VpcId": VPC,
            "RouteTableIds": ["rtb-new"],
            "Services": ["s3"],
            "OnlyIfEmpty": "true",
            "TopicArn": TOPIC,
            "Introduction": INTRODUCTION,
            "PricePerGb": "0.045",
            "TagsJson": json.dumps({"Team": "network"}),
        }
        return module.handler({**event, **changes}, None)

    return run


def writes(aws):
    return aws.called("CreateVpcEndpoint") + aws.called("ModifyVpcEndpoint")


def test_it_adds_the_route_table_to_the_endpoint_that_is_there(new_subnet, fix):
    assert fix()["added"] == ["s3 rtb-new"]
    (request,) = new_subnet.called("ModifyVpcEndpoint")
    assert request == {"VpcEndpointId": "vpce-s3", "AddRouteTableIds": ["rtb-new"]}
    (message,) = new_subnet.published
    assert message["Subject"] == "Handled: rtb-new had no free s3 endpoint"
    assert "subnet-new" in message["Message"]
    assert "vpce-s3" in message["Message"] and "Terraform" in message["Message"]
    assert message["Message"].endswith(INTRODUCTION)


def test_it_makes_an_endpoint_when_there_is_none(new_subnet, fix):
    new_subnet.vpc_endpoints.clear()
    assert fix(Services=["s3", "dynamodb"])["added"] == ["dynamodb rtb-new", "s3 rtb-new"]
    requests = new_subnet.called("CreateVpcEndpoint")
    assert [item["ServiceName"] for item in requests] == [
        "com.amazonaws.us-east-1.dynamodb",
        "com.amazonaws.us-east-1.s3",
    ]
    assert requests[0]["VpcEndpointType"] == "Gateway"
    tags = {tag["Key"]: tag["Value"] for tag in requests[0]["TagSpecifications"][0]["Tags"]}
    assert tags == {"Name": "nat-watch-dynamodb", "Team": "network"}
    assert len(new_subnet.published) == 1


def test_something_moved_in_since_so_it_backs_off_and_says_so(new_subnet, fix):
    new_subnet.interface("eni-new", "subnet-new")
    assert fix()["added"] == []
    assert writes(new_subnet) == []
    (message,) = new_subnet.published
    assert message["Subject"].startswith("Not handled")
    assert "eni-new" in message["Message"]


def test_a_person_can_add_it_with_things_running(new_subnet, fix):
    new_subnet.interface("eni-new", "subnet-new")
    assert fix(OnlyIfEmpty="false")["added"] == ["s3 rtb-new"]


def test_a_person_cannot_lock_themselves_out_by_accident(new_subnet, fix):
    new_subnet.vpc_endpoints[0]["PolicyDocument"] = json.dumps(ONE_BUCKET)
    assert fix(OnlyIfEmpty="false")["added"] == []
    assert writes(new_subnet) == []
    assert "policy" in new_subnet.published[0]["Message"]


def test_a_second_press_changes_nothing_and_says_nothing(new_subnet, fix):
    fix()
    assert fix()["added"] == []
    assert len(writes(new_subnet)) == 1 and len(new_subnet.published) == 1


def test_handled_means_the_route_is_there(new_subnet, fix, monkeypatch):
    monkeypatch.setattr(new_subnet, "endpoint_route", lambda table, endpoint_id: None)
    with pytest.raises(RuntimeError, match="rtb-new"):
        fix()
    assert new_subnet.published == []


def test_a_table_from_another_vpc_is_refused(new_subnet, fix):
    new_subnet.route_table("rtb-else", [nat_route("nat-0aaa")], [], vpc="vpc-else")
    with pytest.raises(ValueError, match="rtb-else"):
        fix(RouteTableIds=["rtb-else"])
    assert writes(new_subnet) == []


def test_the_main_route_table_answers_for_subnets_without_their_own(new_subnet, fix):
    new_subnet.route_table("rtb-main", [nat_route("nat-0aaa")], [], main=True)
    new_subnet.subnet("subnet-default", "use1-az4")
    new_subnet.interface("eni-default", "subnet-default")
    assert fix(RouteTableIds=["rtb-main"])["added"] == []
    assert "eni-default" in new_subnet.published[0]["Message"]
