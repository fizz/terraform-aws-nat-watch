"""The runbook that finds out who is behind an alarm before it writes to anybody."""

import importlib.util
import json
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import GIB, NOW, REGION, VPC, client_error, nat_route

ALARM = "nat-watch-main-fire"
TOPIC = "arn:aws:sns:us-east-1:123456789012:loud"
WENT_OFF = NOW - timedelta(minutes=20)
RECORDING = NOW - timedelta(minutes=15)
NAT_IP = "10.0.0.220"
S3_HERE, S3_ELSEWHERE, OUTSIDE = "52.216.0.9", "3.5.140.2", "203.0.113.5"


def metric(query_id, name):
    dimensions = [{"Name": "NatGatewayId", "Value": "nat-0aaa"}]
    stat = {"Metric": {"Namespace": "AWS/NATGateway", "MetricName": name, "Dimensions": dimensions}}
    return {"Id": query_id, "MetricStat": {**stat, "Period": 3600, "Stat": "Sum"}, "ReturnData": False}


def alarm(name, state="ALARM", threshold=100.0):
    return {
        "AlarmName": name,
        "AlarmArn": f"arn:aws:cloudwatch:{REGION}:123456789012:alarm:{name}",
        "StateValue": state,
        "StateTransitionedTimestamp": WENT_OFF,
        "Threshold": threshold,
        "Metrics": [
            {"Id": "gb", "Expression": f"SUM(METRICS()) / {GIB}", "ReturnData": True},
            metric("m0", "BytesInFromSource"),
            metric("m1", "BytesInFromDestination"),
        ],
    }


@pytest.fixture
def account(aws, monkeypatch):
    """One worker behind one NAT gateway, and a route table with no S3 endpoint."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    aws.subnet("subnet-public", "use1-az4")
    aws.subnet("subnet-one", "use1-az4")
    address = {"NetworkInterfaceId": "eni-nat", "PrivateIp": NAT_IP, "PublicIp": "198.51.100.1"}
    aws.nat("nat-0aaa", "subnet-public", NatGatewayAddresses=[address])
    aws.route_table("rtb-private", [nat_route("nat-0aaa")], ["subnet-one"])
    aws.interfaces = []
    aws.alarms = [alarm(ALARM), alarm("nat-watch-main-smoke", threshold=10.0)]
    aws.gb = [400 / 12] * 12  # each five minutes, the newest first
    aws.flow_logs, aws.deleted, aws.rows, aws.queries = [], [], [], []
    aws.instances = []
    aws.prefix_lists = [
        {"PrefixListId": "pl-s3", "PrefixListName": f"com.amazonaws.{REGION}.s3", "Cidrs": ["52.216.0.0/15"]},
        {
            "PrefixListId": "pl-ddb",
            "PrefixListName": f"com.amazonaws.{REGION}.dynamodb",
            "Cidrs": ["52.94.0.0/22"],
        },
    ]
    usual = aws.answer

    def answer(operation, params):
        if operation == "DescribeAlarms":
            return {
                "MetricAlarms": [item for item in aws.alarms if item["AlarmName"] in params["AlarmNames"]]
            }
        if operation == "GetMetricData":
            return {"MetricDataResults": [{"Id": "gb", "Values": aws.gb, "StatusCode": "Complete"}]}
        if operation == "CreateFlowLogs":
            aws.flow_logs.append({"FlowLogId": "fl-0new", "DeliverLogsStatus": "SUCCESS"})
            return {"FlowLogIds": ["fl-0new"], "Unsuccessful": []}
        if operation == "DescribeFlowLogs":
            return {"FlowLogs": aws.flow_logs}
        if operation == "DeleteFlowLogs":
            aws.deleted += params["FlowLogIds"]
            return {"Unsuccessful": []}
        if operation == "StartQuery":
            aws.queries.append(params)
            return {"queryId": "1"}
        if operation == "GetQueryResults":
            rows = [[{"field": key, "value": str(value)} for key, value in row.items()] for row in aws.rows]
            return {"status": "Complete", "results": rows}
        if operation == "DescribePrefixLists":
            return {"PrefixLists": aws.prefix_lists}
        if operation == "DescribeInstances":
            return {"Reservations": [{"Instances": aws.instances}]}
        if operation == "DescribeNetworkInterfaces":
            (wanted,) = params["Filters"]
            assert wanted["Name"] == "addresses.private-ip-address"
            found = [item for item in aws.interfaces if item["PrivateIpAddress"] in wanted["Values"]]
            return {"NetworkInterfaces": found}
        return usual(operation, params)

    monkeypatch.setattr(aws, "answer", answer)
    return aws


@pytest.fixture
def load(account, monkeypatch):
    return lambda name: load_runbook(name, monkeypatch)


def load_runbook(name, monkeypatch):
    path = Path(__file__).parents[1] / "runbooks" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "utc_now", lambda: NOW)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    return module


@pytest.fixture
def investigate(load):
    return load("investigate")


EVENT = {
    "Alarm": ALARM,
    "Since": WENT_OFF.strftime("%Y-%m-%dT%H:%M:%SZ"),
    "Again": "PT4H",
    "Last": "nobody",
    "TopicArn": TOPIC,
    "DocumentName": "nat-watch-investigate",
    "DocumentVersion": "3",
    "FixDocument": "nat-watch-add-endpoint",
    "Introduction": "This comes from nat-watch.",
    "LogGroup": "/nat-watch/recordings",
    "Name": "nat-watch",
    "PricePerGb": "0.045",
    "NatHourPrice": "0.045",
    "CrossZonePrice": "0.01",
    "RecorderRoleArn": "arn:aws:iam::123456789012:role/recorder",
    "TagsJson": '{"Team": "infra"}',
    "Drill": "false",
}


@pytest.fixture
def look(load):
    return lambda **changes: load("record").handler({**EVENT, **changes}, None)


@pytest.fixture
def name_it(investigate, account):
    def run(**changes):
        found = {
            "State": "burning",
            "FlowLogId": "fl-0new",
            "Problem": "none",
            "Recorded": "eni-nat",
            "Own": f"{NAT_IP},198.51.100.1",
            "RecordingSince": str(int(RECORDING.timestamp())),
        }
        account.flow_logs = account.flow_logs or [{"FlowLogId": "fl-0new", "DeliverLogsStatus": "SUCCESS"}]
        return investigate.handler({**EVENT, **found, **changes}, None)

    return run


def worker(aws, ip="10.0.1.5", name="batch-worker-7", subnet="subnet-one", vpc=VPC, **extra):
    instance_id = f"i-{len(aws.instances)}"
    aws.interfaces.append(
        {
            "NetworkInterfaceId": f"eni-{ip}",
            "PrivateIpAddress": ip,
            "SubnetId": subnet,
            "VpcId": vpc,
            "InterfaceType": "interface",
            "Attachment": {"InstanceId": instance_id},
        }
    )
    tags = [{"Key": key, "Value": value} for key, value in {"Name": name, **extra}.items()]
    aws.instances.append({"InstanceId": instance_id, "Tags": tags})


def moved(client, remote, gb_per_hour, service="-"):
    """A quarter of an hour of downloads, in both records the NAT gateway's interface makes of it."""
    size = int(gb_per_hour / 4 * GIB)
    window = {"moved": size, "first": int(RECORDING.timestamp()), "last": int(NOW.timestamp())}
    return [
        {
            "src": remote,
            "dst": NAT_IP,
            "direction": "ingress",
            "src_service": service,
            "dst_service": "-",
            **window,
        },
        {
            "src": remote,
            "dst": client,
            "direction": "egress",
            "src_service": service,
            "dst_service": "-",
            **window,
        },
    ]


# ---- looking: is it still on, and start the recording ----------------------


def test_it_records_the_gateways_own_interface(look, account):
    found = look()
    assert found["State"] == "burning" and found["FlowLogId"] == "fl-0new" and found["Problem"] == "none"
    assert found["Recorded"] == "eni-nat" and NAT_IP in found["Own"].split(",")
    (request,) = account.called("CreateFlowLogs")
    assert request["ResourceType"] == "NetworkInterface" and request["ResourceIds"] == ["eni-nat"]
    assert request["MaxAggregationInterval"] == 60
    assert request["LogGroupName"] == "/nat-watch/recordings"
    assert "${pkt-srcaddr}" in request["LogFormat"] and "${pkt-dst-aws-service}" in request["LogFormat"]


def test_the_recording_is_tagged_so_only_ours_can_be_deleted(look, account):
    look()
    (request,) = account.called("CreateFlowLogs")
    tags = {item["Key"]: item["Value"] for item in request["TagSpecifications"][0]["Tags"]}
    assert tags == {"NatWatch": "nat-watch", "Team": "infra"}


def test_a_regional_gateway_is_recorded_as_itself(look, account):
    account.nat_gateways[0]["NatGatewayAddresses"] = [{"PublicIp": "198.51.100.1"}]
    look()
    (request,) = account.called("CreateFlowLogs")
    assert request["ResourceType"] == "RegionalNatGateway" and request["ResourceIds"] == ["nat-0aaa"]
    assert request["LogFormat"].startswith("${resource-id} ")


def test_both_scripts_agree_on_the_fields(load):
    assert len(load("investigate").FIELDS) == len(load("record").FIELDS) + 1


@pytest.mark.parametrize("state", ["OK", "INSUFFICIENT_DATA"])
def test_it_records_nothing_when_the_alarm_has_stopped(look, account, state):
    account.alarms[0]["StateValue"] = state
    assert look()["State"] == "over"
    assert account.called("CreateFlowLogs") == []


def test_an_alarm_that_is_gone_is_over(look, account):
    account.alarms.clear()
    assert look()["State"] == "over"


def test_an_alarm_that_went_off_again_has_a_run_of_its_own(look, account):
    account.alarms[0]["StateTransitionedTimestamp"] = WENT_OFF + timedelta(minutes=10)
    assert look()["State"] == "over"


def test_the_event_can_be_a_moment_older_than_the_alarm(look, account):
    account.alarms[0]["StateTransitionedTimestamp"] = WENT_OFF + timedelta(milliseconds=700)
    assert look()["State"] == "burning"


def test_smoke_steps_aside_while_the_same_gateway_is_on_fire(look, account):
    assert look(Alarm="nat-watch-main-smoke")["State"] == "fire has it"
    assert account.called("CreateFlowLogs") == []


def test_smoke_looks_for_itself_when_there_is_no_fire(look, account):
    account.alarms[0]["StateValue"] = "OK"
    assert look(Alarm="nat-watch-main-smoke")["State"] == "burning"


def test_a_recording_it_may_not_make_is_a_problem_and_not_the_end(look, account):
    account.errors["CreateFlowLogs"] = client_error("CreateFlowLogs", "UnauthorizedOperation")
    found = look()
    assert found["State"] == "burning" and found["FlowLogId"] == "none"
    assert "UnauthorizedOperation" in found["Problem"]


def test_a_recording_aws_turns_down_in_the_answer_is_a_problem_too(look, account, monkeypatch):
    usual = account.answer
    refused = {
        "Unsuccessful": [{"ResourceId": "eni-nat", "Error": {"Code": "LimitExceeded", "Message": "too many"}}]
    }
    monkeypatch.setattr(
        account, "answer", lambda op, params: refused if op == "CreateFlowLogs" else usual(op, params)
    )
    found = look()
    assert found["FlowLogId"] == "none" and "too many" in found["Problem"]


# ---- naming ------------------------------------------------------------------


def sent(account):
    (message,) = account.published
    return message["Subject"], message["Message"]


def test_the_subject_does_the_job_alone(name_it, account):
    worker(account)
    account.rows = moved("10.0.1.5", S3_HERE, 400, "S3")
    name_it()
    subject, message = sent(account)
    assert subject == "batch-worker-7 is burning $18.00 an hour: free S3 endpoint missing"
    assert "$12,960 a month" in message
    assert "i-0" in message and "10.0.1.5" in message and "subnet-one" in message


def test_the_message_says_what_why_and_what_to_press(name_it, account):
    worker(account)
    account.rows = moved("10.0.1.5", S3_HERE, 400, "S3")
    name_it()
    _, message = sent(account)
    assert (
        message.index("What it is:")
        < message.index("Why it matters:")
        < message.index("What to do about it:")
    )
    assert "aws ssm start-automation-execution --document-name nat-watch-add-endpoint" in message
    # The AWS CLI takes these with commas, and answers "Unknown options" to spaces.
    assert f"--parameters VpcId={VPC},RouteTableIds=rtb-private,Services=s3,OnlyIfEmpty=false\n" in message
    link = (
        f"https://{REGION}.console.aws.amazon.com/systems-manager/automation/execute/nat-watch-add-endpoint"
    )
    assert link in message
    assert "drop once" in message
    assert message.endswith("This comes from nat-watch.")


def test_each_byte_counts_once(name_it, account):
    worker(account)
    account.rows = moved("10.0.1.5", OUTSIDE, 100)
    name_it()
    assert "100 GB an hour" in sent(account)[1]


def test_uploads_count_too(name_it, account):
    worker(account)
    window = {"moved": 25 * GIB, "first": int(RECORDING.timestamp()), "last": int(NOW.timestamp())}
    services = {"src_service": "-", "dst_service": "S3"}
    account.rows = [
        {"src": "10.0.1.5", "dst": S3_HERE, "direction": "ingress", **services, **window},
        {"src": NAT_IP, "dst": S3_HERE, "direction": "egress", **services, **window},
    ]
    name_it()
    assert sent(account)[0] == "batch-worker-7 is burning $4.50 an hour: free S3 endpoint missing"


def test_s3_in_another_region_is_not_blamed_on_the_endpoint(name_it, account):
    worker(account)
    account.rows = moved("10.0.1.5", S3_ELSEWHERE, 400, "S3")
    name_it()
    subject, message = sent(account)
    assert subject == "batch-worker-7 is burning $18.00 an hour: S3 in another Region"
    assert "start-automation-execution" not in message


def test_an_endpoint_that_is_there_is_not_called_missing(name_it, account):
    account.gateway_endpoint("vpce-s3", "s3", ["rtb-private"])
    worker(account)
    account.rows = moved("10.0.1.5", S3_HERE, 400, "S3")
    name_it()
    subject, message = sent(account)
    assert "missing" not in subject and "start-automation-execution" not in message


def test_traffic_out_of_aws_names_the_address_and_who_to_ask(name_it, account):
    worker(account, Owner="data-team")
    account.rows = moved("10.0.1.5", OUTSIDE, 400)
    name_it()
    subject, message = sent(account)
    assert subject == f"batch-worker-7 is burning $18.00 an hour: {OUTSIDE}, outside AWS"
    assert "Owner=data-team" in message


def test_the_biggest_is_named_and_the_others_are_listed(name_it, account):
    worker(account, "10.0.1.6", "web-1")
    worker(account, "10.0.1.5", "batch-worker-7")
    account.rows = moved("10.0.1.6", OUTSIDE, 50) + moved("10.0.1.5", OUTSIDE, 150)
    name_it()
    subject, message = sent(account)
    assert subject.startswith("batch-worker-7 is burning $6.75 an hour")
    assert "75%" in message and "web-1" in message


def test_another_zone_says_when_a_second_gateway_pays_for_itself(name_it, account):
    account.subnet("subnet-far", "use1-az6")
    account.route_tables[0]["Associations"].append({"Main": False, "SubnetId": "subnet-far"})
    worker(account, subnet="subnet-far")
    account.rows = moved("10.0.1.5", OUTSIDE, 150)
    name_it()
    _, message = sent(account)
    assert "adds $0.01 for every GB, or $1.50 an hour" in message
    assert "costs $32.40 a month and pays for itself above 3,240 GB a month" in message
    assert "At this speed that takes 22 hours" in message
    assert "no button" in message


def test_too_slow_for_a_second_gateway_says_to_leave_it(name_it, account):
    account.alarms[0]["Threshold"] = 1.0
    account.subnet("subnet-far", "use1-az6")
    worker(account, subnet="subnet-far")
    account.rows = moved("10.0.1.5", OUTSIDE, 2)
    name_it()
    _, message = sent(account)
    assert "At this speed it never gets there, so one gateway is cheaper" in message


def test_the_same_zone_says_nothing_about_a_second_gateway(name_it, account):
    worker(account)
    account.rows = moved("10.0.1.5", OUTSIDE, 150)
    name_it()
    _, message = sent(account)
    assert "zone" not in message


def test_a_free_endpoint_comes_before_a_second_gateway(name_it, account):
    account.subnet("subnet-far", "use1-az6")
    account.route_table("rtb-far", [nat_route("nat-0aaa")], ["subnet-far"])
    worker(account, subnet="subnet-far")
    account.rows = moved("10.0.1.5", S3_HERE, 400, "S3")
    name_it()
    _, message = sent(account)
    assert "rtb-far" in message and "second NAT gateway" not in message


def test_a_regional_gateway_has_no_zone_to_be_away_from(name_it, account):
    del account.nat_gateways[0]["SubnetId"]
    worker(account)
    account.rows = moved("10.0.1.5", OUTSIDE, 150)
    name_it()
    _, message = sent(account)
    assert "second NAT gateway" not in message


def test_a_lambda_function_is_named_by_its_name(name_it, account):
    worker(account)
    account.interfaces[0].pop("Attachment")
    account.interfaces[0]["InterfaceType"] = "lambda"
    account.interfaces[0]["Description"] = (
        "AWS Lambda VPC ENI-nightly-export-0a1b2c3d-1111-2222-3333-444455556666"
    )
    account.rows = moved("10.0.1.5", OUTSIDE, 400)
    name_it()
    assert sent(account)[0].startswith("nightly-export is burning")


def test_an_ecs_task_is_named_by_its_service(name_it, account):
    worker(account)
    account.interfaces[0].pop("Attachment")
    account.interfaces[0]["TagSet"] = [{"Key": "aws:ecs:serviceName", "Value": "billing"}]
    account.rows = moved("10.0.1.5", OUTSIDE, 400)
    name_it()
    assert sent(account)[0].startswith("billing is burning")


def test_a_machine_that_is_gone_is_still_an_address(name_it, account):
    account.rows = moved("10.0.1.5", OUTSIDE, 400)
    name_it()
    assert sent(account)[0].startswith("10.0.1.5 is burning")


def test_an_address_two_other_vpcs_share_is_not_guessed(name_it, account):
    worker(account, name="wrong-one", vpc="vpc-0bbb")
    worker(account, name="wrong-two", vpc="vpc-0ccc")
    account.rows = moved("10.0.1.5", OUTSIDE, 400)
    name_it()
    assert sent(account)[0].startswith("10.0.1.5 is burning")


def test_a_burst_that_ended_says_there_is_nothing_to_do(name_it, account):
    worker(account)
    account.rows = moved("10.0.1.5", OUTSIDE, 1)
    name_it()
    subject, message = sent(account)
    assert subject == "Over by itself: nat-0aaa burned $18.00, nothing to do"
    assert "batch-worker-7" in message


def test_an_empty_recording_is_over_too(name_it, account):
    name_it()
    assert sent(account)[0].startswith("Over by itself")


def test_a_recording_that_failed_does_not_read_as_over(name_it, account):
    name_it(FlowLogId="none", Problem="UnauthorizedOperation: no")
    subject, message = sent(account)
    assert subject == "nat-0aaa is burning $18.00 an hour, and nobody could be named"
    assert "UnauthorizedOperation: no" in message


def test_a_burst_that_just_began_has_its_real_price(name_it, account):
    """CloudWatch counts by the clock. 25 minutes that cross an hour are not two hours."""
    account.gb = [5.0, *[400 / 12] * 4, 0.0, 0.0, 0.0]
    name_it(FlowLogId="none", Problem="UnauthorizedOperation: no")
    subject, _ = sent(account)
    assert subject == "nat-0aaa is burning $18.00 an hour, and nobody could be named"
    ((_, params),) = [call for call in account.calls if call[0] == "GetMetricData"]
    periods = {item["MetricStat"]["Period"] for item in params["MetricDataQueries"] if "MetricStat" in item}
    assert periods == {300}
    assert account.alarms[0]["Metrics"][1]["MetricStat"]["Period"] == 3600


def test_so_far_counts_the_hours_that_passed(name_it, account):
    account.alarms[0]["StateTransitionedTimestamp"] = NOW - timedelta(hours=4)
    worker(account)
    account.rows = moved("10.0.1.5", OUTSIDE, 400)
    name_it()
    assert "So far: $18.00 in 5 hours." in sent(account)[1]


def test_a_recording_that_never_arrived_does_not_read_as_over(name_it, account):
    account.flow_logs = [
        {"FlowLogId": "fl-0new", "DeliverLogsStatus": "FAILED", "DeliverLogsErrorMessage": "Access error"}
    ]
    name_it()
    subject, message = sent(account)
    assert "nobody could be named" in subject and "Access error" in message


def test_the_recording_stops_before_anybody_is_told(name_it, account):
    worker(account)
    account.rows = moved("10.0.1.5", OUTSIDE, 400)
    name_it()
    order = [name for name, _ in account.calls]
    assert account.deleted == ["fl-0new"]
    assert order.index("DescribeFlowLogs") < order.index("DeleteFlowLogs") < order.index("Publish")


def test_a_query_that_breaks_still_stops_the_recording(name_it, account):
    account.errors["StartQuery"] = client_error("StartQuery")
    with pytest.raises(Exception, match="StartQuery"):
        name_it()
    assert account.deleted == ["fl-0new"]


def test_a_query_that_fails_is_not_an_empty_one(name_it, account, monkeypatch):
    usual = account.answer
    failed = {"status": "Failed", "results": []}
    monkeypatch.setattr(
        account, "answer", lambda op, params: failed if op == "GetQueryResults" else usual(op, params)
    )
    with pytest.raises(RuntimeError, match="Failed"):
        name_it()


# ---- checking again ----------------------------------------------------------


def test_it_looks_again_later_and_remembers_who_it_was(name_it, account):
    worker(account)
    account.rows = moved("10.0.1.5", OUTSIDE, 400)
    name_it()
    (started,) = account.started
    assert started["DocumentName"] == "nat-watch-investigate" and started["DocumentVersion"] == "3"
    assert started["Parameters"]["Wait"] == ["PT4H"] and started["Parameters"]["Last"] == ["batch-worker-7"]
    assert started["Parameters"]["Alarm"] == [ALARM] and started["Parameters"]["Since"] == [EVENT["Since"]]


def test_the_second_time_it_says_it_is_the_same_one(name_it, account):
    account.gb = [400 / 12] * 60
    worker(account)
    account.rows = moved("10.0.1.5", OUTSIDE, 400)
    name_it(Last="batch-worker-7")
    subject, message = sent(account)
    assert subject.startswith("Still batch-worker-7, $90.00 so far")
    assert "Nothing changed since the last message" in message


def test_the_second_time_it_says_who_took_over(name_it, account):
    worker(account)
    account.rows = moved("10.0.1.5", OUTSIDE, 400)
    name_it(Last="web-1")
    assert "Last time it was web-1" in sent(account)[1]


def test_smoke_waits_without_a_word_while_fire_has_it(name_it, account):
    name_it(State="fire has it", FlowLogId="none")
    assert account.published == [] and len(account.started) == 1


def test_over_ends_it(name_it, account):
    name_it(State="over", FlowLogId="none")
    assert account.published == [] and account.started == []


def test_a_message_that_failed_fails_the_run(name_it, account):
    account.errors["Publish"] = client_error("Publish")
    with pytest.raises(Exception, match="Publish"):
        name_it()
    assert account.started == []


# ---- the rest ------------------------------------------------------------------


def test_a_drill_says_it_is_one_and_what_it_proved(name_it, account):
    account.alarms[0]["Threshold"] = -1.0
    worker(account)
    account.rows = moved("10.0.1.5", OUTSIDE, 0.01)
    name_it(Drill="true")
    subject, message = sent(account)
    assert subject == "FIRE DRILL: it works. The busiest one right now is batch-worker-7"
    assert "Nothing is burning" in message
    assert "batch-worker-7 (i-0, 10.0.1.5, subnet-one)" in message
    assert "fire_drill" in message and "a real one" in message
    assert "burning $" not in message and "if nobody stops it" not in message


def test_a_drill_on_an_empty_gateway_still_says_it_works(name_it, account):
    account.alarms[0]["Threshold"] = -1.0
    name_it(Drill="true")
    subject, message = sent(account)
    assert subject == "FIRE DRILL: it works. Nobody is using nat-0aaa right now"
    assert "Nothing is burning" in message


def test_a_drill_whose_recording_failed_does_not_say_it_works(name_it, account):
    account.alarms[0]["Threshold"] = -1.0
    name_it(Drill="true", FlowLogId="none", Problem="UnauthorizedOperation: no")
    subject, message = sent(account)
    assert subject == "FIRE DRILL: the alarm works, but nobody could be named"
    assert "UnauthorizedOperation" in message


def test_small_amounts_never_read_as_nothing(investigate):
    assert investigate.size_text(400) == "400 GB"
    assert investigate.size_text(1.5) == "1.50 GB"
    assert investigate.size_text(0.004) == "4.1 MB"
    assert investigate.size_text(0.000002) == "2.1 KB"
    assert investigate.money(18) == "$18.00"
    assert investigate.money(0.0004) == "less than a cent"


def test_what_aws_made_says_what_it_is(name_it, account):
    worker(account)
    account.interfaces[0].pop("Attachment")
    account.interfaces[0]["Description"] = "AWS created network interface for directory d-0aa"
    account.interfaces[0]["TagSet"] = [{"Key": "Name", "Value": "office"}]
    account.rows = moved("10.0.1.5", OUTSIDE, 100)
    name_it()
    assert "office (AWS created network interface for directory d-0aa," in sent(account)[1]


def test_a_long_name_still_fits_a_subject(name_it, account):
    worker(account, name="x" * 200)
    account.rows = moved("10.0.1.5", S3_HERE, 400, "S3")
    name_it()
    assert len(sent(account)[0]) <= 100


def test_govcloud_gets_the_command_and_no_link(name_it, account):
    account.alarms[0]["AlarmArn"] = account.alarms[0]["AlarmArn"].replace("arn:aws:", "arn:aws-us-gov:")
    worker(account)
    account.rows = moved("10.0.1.5", S3_HERE, 400, "S3")
    name_it()
    _, message = sent(account)
    assert "console.aws.amazon.com" not in message and "start-automation-execution" in message


def test_the_query_reads_only_this_recording(name_it, account):
    name_it()
    (query,) = account.queries
    assert query["startTime"] == int(RECORDING.timestamp()) and query["endTime"] == int(NOW.timestamp())
    assert query["logGroupName"] == "/nat-watch/recordings" and "eni-nat" in query["queryString"]


def test_stopping_a_recording_that_is_gone_is_fine(investigate, account):
    account.errors["DeleteFlowLogs"] = client_error("DeleteFlowLogs", "InvalidFlowLogId.NotFound")
    investigate.stop({"FlowLogId": "fl-0new"})
    investigate.stop({"FlowLogId": "none"})


def test_a_recording_that_will_not_stop_is_an_error(investigate, account, monkeypatch):
    refused = {"Unsuccessful": [{"ResourceId": "fl-0new", "Error": {"Code": "Nope", "Message": "no"}}]}
    monkeypatch.setattr(account, "answer", lambda op, params: refused)
    with pytest.raises(RuntimeError, match="fl-0new"):
        investigate.stop({"FlowLogId": "fl-0new"})


def test_the_fixture_tags_are_json():
    assert json.loads(EVENT["TagsJson"])
