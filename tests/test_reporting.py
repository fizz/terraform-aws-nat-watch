"""The runbook handler, what it remembers, the ignore list, and the command line."""

import json
from datetime import timedelta

import boto3
import nat_watch
import pytest
from conftest import GIB, NOW, client_error, nat_day

TOPIC = "arn:aws:sns:us-east-1:123456789012:nat-watch"


@pytest.fixture
def invoke(aws, monkeypatch, session):
    """Run the handler as aws:executeScript would, with the settings in its input."""
    monkeypatch.setattr(boto3, "Session", lambda **options: session)
    monkeypatch.setattr(nat_watch, "utc_now", lambda: NOW)

    def invoker(**settings):
        event = {
            "Name": "nat-watch",
            "StateTable": "nat-watch",
            "TopicArn": TOPIC,
            "MetricNamespace": "NatWatch",
            "FixDocument": "",
            "FixVersion": "",
            "Introduction": "nat-watch wrote this. Its code is in github.com/example/infra.",
            "ConfigJson": json.dumps(settings),
            "PressJson": "{}",
        }
        return nat_watch.handler(event, None)

    return invoker


@pytest.fixture
def uncovered(private_vpc):
    """private_vpc without its gateway endpoints."""
    private_vpc.vpc_endpoints.clear()
    return private_vpc


# ---- messages -----------------------------------------------------------------


def test_the_first_run_reports_what_is_there(uncovered, invoke):
    invoke(services=["s3"])
    (message,) = uncovered.published
    assert message["TopicArn"] == TOPIC
    assert "3 new" in message["Subject"]
    assert len(message["Subject"]) <= 100
    assert "subnet-one sends its s3 traffic" in message["Message"]
    assert "Fix: " in message["Message"]


def test_the_report_ends_with_who_is_writing(uncovered, invoke):
    invoke(services=["s3"])
    assert uncovered.published[0]["Message"].endswith(
        "nat-watch wrote this. Its code is in github.com/example/infra."
    )


def test_the_same_findings_send_nothing_the_next_day(uncovered, invoke):
    invoke(services=["s3"])
    invoke(services=["s3"])
    assert len(uncovered.published) == 1


def test_a_changed_figure_is_not_a_changed_finding(uncovered, invoke):
    invoke(services=["s3"])
    uncovered.nat_bytes[("nat-0aaa", None)] = nat_day(2 * GIB, 2 * GIB)
    invoke(services=["s3"])
    assert len(uncovered.published) == 1


def test_a_resolved_finding_is_sent(uncovered, invoke):
    invoke(services=["s3"])
    uncovered.gateway_endpoint("vpce-s3", "s3", ["rtb-private"])
    invoke(services=["s3"])
    message = uncovered.published[-1]
    assert "2 resolved" in message["Subject"]
    assert "missing-gateway-endpoint subnet-one s3" in message["Message"]
    invoke(services=["s3"])
    assert len(uncovered.published) == 2


def test_a_clean_account_sends_nothing(private_vpc, invoke):
    private_vpc.interfaces = [item for item in private_vpc.interfaces if item["SubnetId"] != "subnet-two"]
    invoke()
    assert private_vpc.published == []


def test_a_finding_that_gets_worse_is_sent_again(private_vpc, invoke):
    invoke()
    private_vpc.nat_bytes[("nat-0aaa", None)] = nat_day(100 * GIB, 100 * GIB)
    invoke()
    assert len(private_vpc.published) == 2
    assert "1 new" in private_vpc.published[-1]["Subject"]


def test_a_finding_that_comes_and_goes_in_severity_is_sent_once(uncovered, invoke):
    """Workloads that scale to zero every night must not send a message every morning."""
    invoke(services=["s3"])
    interfaces = list(uncovered.interfaces)
    uncovered.interfaces = [item for item in interfaces if item["SubnetId"] != "subnet-one"]
    invoke(services=["s3"])
    uncovered.interfaces = interfaces
    invoke(services=["s3"])
    assert len(uncovered.published) == 1


def test_minimum_severity_for_messages(private_vpc, invoke):
    invoke(notify_min_severity="medium")
    assert private_vpc.published == []
    private_vpc.nat_bytes[("nat-0aaa", None)] = nat_day(100 * GIB, 100 * GIB)
    invoke(notify_min_severity="medium")
    assert len(private_vpc.published) == 1


def test_a_check_that_stops_working_does_not_resolve_its_findings(uncovered, invoke):
    invoke(services=["s3"])
    uncovered.errors["DescribeVpcEndpoints"] = client_error("DescribeVpcEndpoints")
    invoke(services=["s3"])
    message = uncovered.published[-1]
    assert "resolved" not in message["Subject"]
    assert "1 not checked" in message["Subject"]
    assert "Not checked: VPC endpoints (access denied to ec2:DescribeVpcEndpoints)" in message["Message"]

    invoke(services=["s3"])
    assert len(uncovered.published) == 2

    uncovered.errors.clear()
    invoke(services=["s3"])
    assert len(uncovered.published) == 2


def test_one_resource_that_cannot_be_judged_keeps_only_its_own_finding(uncovered, invoke):
    invoke(services=["s3"])
    uncovered.route_tables[1]["Associations"] = [
        item for item in uncovered.route_tables[1]["Associations"] if item["SubnetId"] != "subnet-one"
    ]
    uncovered.gateway_endpoint("vpce-s3", "s3", ["rtb-private"])
    invoke(services=["s3"])
    message = uncovered.published[-1]["Message"]
    assert "missing-gateway-endpoint subnet-two s3" in message
    assert "missing-gateway-endpoint subnet-one s3" not in message


def test_a_failed_publish_is_tried_again_on_the_next_run(uncovered, invoke):
    uncovered.errors["Publish"] = client_error("Publish", "InternalError")
    with pytest.raises(nat_watch.ClientError):
        invoke(services=["s3"])
    assert uncovered.state == {}
    uncovered.errors.clear()
    invoke(services=["s3"])
    assert len(uncovered.published) == 1


def test_a_long_message_stays_under_the_sns_limit(private_vpc, invoke):
    private_vpc.vpc_endpoints.clear()
    associations = private_vpc.route_tables[1]["Associations"]
    for number in range(900):
        private_vpc.subnet(f"subnet-{number:04}", "use1-az4")
        private_vpc.interface(f"eni-{number:04}", f"subnet-{number:04}")
        associations.append({"Main": False, "SubnetId": f"subnet-{number:04}"})
    private_vpc.page_size = 100000
    invoke()
    (message,) = private_vpc.published
    assert len(message["Message"].encode()) < 256 * 1024
    assert "more in the output of this run" in message["Message"]


def test_the_output_stays_under_the_runbook_limit(private_vpc, invoke):
    """aws:executeScript refuses more than 100 KB."""
    private_vpc.vpc_endpoints.clear()
    associations = private_vpc.route_tables[1]["Associations"]
    for number in range(900):
        private_vpc.subnet(f"subnet-{number:04}", "use1-az4")
        private_vpc.interface(f"eni-{number:04}", f"subnet-{number:04}")
        associations.append({"Main": False, "SubnetId": f"subnet-{number:04}"})
    private_vpc.page_size = 100000
    output = invoke()
    assert len(json.dumps(output).encode()) < 100_000
    assert output["left_out"] > 0
    json.loads(output["findings_json"])


def test_a_check_gives_the_turn_back_before_it_reads(uncovered, invoke):
    """A change made during the check has to start another one."""
    invoke(services=["s3"])
    names = [name for name, _ in uncovered.calls]
    assert names.index("DeleteItem") < names.index("DescribeSubnets")
    assert uncovered.called("DeleteItem")[0]["Key"] == {"Id": {"S": "turn"}}


# ---- output and metric -----------------------------------------------------------


def test_the_output_has_every_finding_and_a_summary(uncovered, invoke):
    output = invoke(services=["s3"])
    findings = json.loads(output["findings_json"])
    assert {(line["rule"], line["resource"], line["scope"]) for line in findings} == {
        ("missing-gateway-endpoint", "subnet-one", "s3"),
        ("missing-gateway-endpoint", "subnet-two", "s3"),
        ("nat-cross-az", "nat-0aaa", "use1-az6"),
    }
    assert {"severity", "message", "fix", "monthly_cost"} <= set(findings[0])
    assert (output["high"], output["medium"], output["info"]) == (0, 2, 1)
    assert json.loads(output["not_checked_json"]) == []
    assert output["left_out"] == 0


def test_the_metric_counts_findings_by_severity(uncovered, invoke):
    uncovered.errors["DescribeFileSystems"] = client_error("DescribeFileSystems", "AccessDeniedException")
    invoke(services=["s3"])
    (call,) = uncovered.metrics
    assert call["Namespace"] == "NatWatch"
    values = {}
    for item in call["MetricData"]:
        dimensions = {pair["Name"]: pair["Value"] for pair in item["Dimensions"]}
        assert dimensions["Name"] == "nat-watch"
        values[item["MetricName"], dimensions.get("Severity")] = item["Value"]
    assert values == {
        ("Findings", "high"): 0,
        ("Findings", "medium"): 2,
        ("Findings", "info"): 1,
        ("NotChecked", None): 1,
    }


# ---- ignore list --------------------------------------------------------------


def test_an_ignored_finding_is_left_out(uncovered, invoke):
    invoke(services=["s3"], ignore=[{"rule": "missing-gateway-endpoint", "resource": "subnet-one"}])
    message = uncovered.published[0]["Message"]
    assert "subnet-one sends" not in message
    assert "subnet-two sends" in message


def test_ignoring_an_open_finding_does_not_announce_it_as_resolved(uncovered, invoke):
    invoke(services=["s3"])
    invoke(services=["s3"], ignore=[{"rule": "missing-gateway-endpoint", "resource": "subnet-one"}])
    assert len(uncovered.published) == 1


def test_a_whole_rule_can_be_ignored(private_vpc, run):
    report = run(ignore=[{"rule": "nat-cross-az", "resource": "*"}])
    assert report.findings == []
    assert report.ignored == 1


def test_a_resource_that_cannot_be_judged_can_be_ignored(private_vpc, run):
    private_vpc.subnet("subnet-odd", "use1-az1")
    assert len(run().not_checked) == 1
    report = run(ignore=[{"rule": "missing-gateway-endpoint", "resource": "subnet-odd"}])
    assert report.not_checked == []


@pytest.mark.parametrize(
    "settings",
    [
        {"ignore": [{"rule": "nat-cros-az", "resource": "nat-0aaa"}]},
        {"ignore": [{"rule": "nat-cross-az"}]},
        {"notify_min_severity": "urgent"},
        {"servces": ["s3"]},
        {"idle_days": 0},
        {"cross_az_gb_price": 0},
    ],
)
def test_a_wrong_setting_is_refused(settings):
    with pytest.raises(ValueError):
        nat_watch.Config.from_dict(settings)


# ---- command line -------------------------------------------------------------


@pytest.fixture
def cli(aws, monkeypatch, session):
    monkeypatch.setattr(boto3, "Session", lambda **options: session)
    monkeypatch.setattr(nat_watch, "utc_now", lambda: NOW)
    return lambda *options: nat_watch.main(["--region", "us-east-1", *options])


def test_exit_0_when_clean(private_vpc, cli, capsys):
    private_vpc.interfaces = [item for item in private_vpc.interfaces if item["SubnetId"] != "subnet-two"]
    assert cli() == 0
    assert "No findings" in capsys.readouterr().out


def test_exit_1_and_a_table_with_findings(uncovered, cli, capsys):
    assert cli() == 1
    out = capsys.readouterr().out
    assert "SEVERITY" in out
    assert "missing-gateway-endpoint" in out
    assert "Fix: " in out


def test_exit_2_when_something_was_not_checked(uncovered, cli, capsys):
    uncovered.errors["DescribeFileSystems"] = client_error("DescribeFileSystems", "AccessDeniedException")
    assert cli() == 2
    out = capsys.readouterr().out
    assert "Not checked: EFS file systems (access denied to elasticfilesystem:" in out


def test_exit_2_when_the_credentials_do_not_work(aws, cli, capsys):
    aws.errors["GetCallerIdentity"] = client_error("GetCallerIdentity", "ExpiredToken", "It has expired.")
    assert cli() == 2
    assert "ExpiredToken" in capsys.readouterr().err


def test_json_output(uncovered, cli, capsys):
    assert cli("--json") == 1
    data = json.loads(capsys.readouterr().out)
    assert data["region"] == "us-east-1"
    assert len(data["findings"]) == 5
    assert data["not_checked"] == []


def test_config_file(uncovered, cli, capsys, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"services": ["s3"], "ignore": [{"rule": "nat-cross-az", "resource": "*"}]}))
    assert cli("--json", "--config", str(path)) == 1
    assert len(json.loads(capsys.readouterr().out)["findings"]) == 2


def test_a_bad_config_file_exits_2(aws, cli, capsys, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"servces": []}')
    assert cli("--config", str(path)) == 2
    assert "servces" in capsys.readouterr().err


def test_by_hand_writes_nothing_to_aws(uncovered, cli):
    cli()
    writes = [name for name, _ in uncovered.calls if not name.startswith(("Describe", "Get", "List"))]
    assert writes == []
    assert uncovered.called("GetItem") == []


# ---- the end ------------------------------------------------------------------


@pytest.fixture
def day(monkeypatch):
    """Move the clock to this many days from now."""
    return lambda days: monkeypatch.setattr(nat_watch, "utc_now", lambda: NOW + timedelta(days=days))


def test_a_watched_gateway_that_is_gone_is_reported(private_vpc, run):
    report = run(watched_nat_gateways=["nat-0aaa", "nat-0gone"])
    (found,) = [item for item in report.findings if item.rule == "watched-nat-gone"]
    assert found.resource == "nat-0gone" and found.severity == "medium"
    assert "can never go off" in found.message
    assert "nat_gateways" in found.fix


@pytest.mark.parametrize("state, gone", [("pending", 0), ("deleting", 1), ("deleted", 1), ("failed", 1)])
def test_a_gateway_on_its_way_in_is_not_gone(private_vpc, run, state, gone):
    private_vpc.nat_gateways[0]["State"] = state
    report = run(watched_nat_gateways=["nat-0aaa"])
    assert sum(item.rule == "watched-nat-gone" for item in report.findings) == gone


def test_a_gateway_that_cannot_be_read_is_not_gone(private_vpc, run):
    private_vpc.errors["DescribeNatGateways"] = client_error("DescribeNatGateways")
    report = run(watched_nat_gateways=["nat-0aaa"])
    assert not [item for item in report.findings if item.rule == "watched-nat-gone"]
    assert any("watched-nat-gone" in entry.rules for entry in report.not_checked)


def test_it_says_goodbye_once_after_two_weeks_of_nothing(aws, invoke, day):
    code = "https://github.com/example/infra/tree/main/network"
    aws.tagged = [{"ResourceARN": "arn:aws:ssm:us-east-1:123456789012:document/nat-watch"}]
    invoke()
    day(13)
    invoke()
    assert aws.published == []
    day(14)
    invoke(managed_in=code)
    (message,) = aws.published
    assert message["Subject"] == "nat-watch us-east-1: nothing left to watch, you can remove it"
    assert "for 14 days" in message["Message"]
    assert f"delete it here, and apply: {code}\n" in message["Message"]
    assert "\n  arn:aws:ssm:us-east-1:123456789012:document/nat-watch\n" in message["Message"]
    assert "start with nat-watch-" in message["Message"]
    (search,) = [params for operation, params in aws.calls if operation == "GetResources"]
    assert search["TagFilters"] == [{"Key": "NatWatch", "Values": ["nat-watch"]}]
    assert message["Message"].endswith("Its code is in github.com/example/infra.")
    day(15)
    invoke()
    assert len(aws.published) == 1


def test_a_weekend_without_a_gateway_is_not_the_end(aws, invoke, day):
    """A parked environment has no NAT gateway until Monday."""
    invoke()
    day(3)
    aws.subnet("subnet-public", "use1-az4")
    aws.nat("nat-0new", "subnet-public", bytes_per_day=nat_day(GIB, GIB))
    invoke(ignore=[{"rule": "nat-no-used-subnet", "resource": "*"}])
    aws.nat_gateways.clear()
    day(14)
    invoke(ignore=[{"rule": "nat-no-used-subnet", "resource": "*"}])
    assert not [message for message in aws.published if "nothing left" in message["Subject"]]


def test_no_goodbye_when_something_could_not_be_read(aws, invoke, day):
    invoke()
    aws.errors["DescribeFileSystems"] = client_error("DescribeFileSystems")
    day(14)
    invoke()
    assert not [message for message in aws.published if "nothing left" in message["Subject"]]
    del aws.errors["DescribeFileSystems"]
    day(15)
    invoke()
    assert "nothing left" in aws.published[-1]["Subject"]


def test_it_says_goodbye_even_when_it_cannot_list_what_it_made(aws, invoke, day):
    aws.errors["GetResources"] = client_error("GetResources", "AccessDeniedException")
    invoke()
    day(14)
    invoke()
    (message,) = aws.published
    assert "has nat-watch in its name" in message["Message"]


def test_no_goodbye_while_it_provides_an_endpoint(aws, invoke, day):
    """Deleting the module would delete the endpoint, and a subnet with no NAT gateway may need it."""
    invoke(makes_endpoints=True)
    day(14)
    invoke(makes_endpoints=True)
    assert aws.published == []


def test_a_gone_gateway_says_where_to_take_it_out(private_vpc, run):
    report = run(watched_nat_gateways=["nat-0gone"], managed_in="https://github.com/example/infra")
    (found,) = [item for item in report.findings if item.rule == "watched-nat-gone"]
    assert "https://github.com/example/infra" in found.fix
