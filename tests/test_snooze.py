"""The runbook step that rings again while an alarm stays on."""

import importlib.util
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import GIB, NOW, client_error

ALARM = "nat-watch-main-smoke"
TOPIC = "arn:aws:sns:us-east-1:123456789012:nat-watch"
WENT_OFF = NOW - timedelta(hours=24)


def metric(query_id, name):
    dimensions = [{"Name": "NatGatewayId", "Value": "nat-0aaa"}]
    stat = {"Metric": {"Namespace": "AWS/NATGateway", "MetricName": name, "Dimensions": dimensions}}
    return {"Id": query_id, "MetricStat": {**stat, "Period": 3600, "Stat": "Sum"}, "ReturnData": False}


@pytest.fixture
def snooze(aws, monkeypatch):
    for name, value in {
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
    }.items():
        monkeypatch.setenv(name, value)
    path = Path(__file__).parents[1] / "runbooks" / "snooze.py"
    spec = importlib.util.spec_from_file_location("snooze", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "utc_now", lambda: NOW)

    aws.gb = [15.0] * 24
    aws.started = []
    aws.alarms = [
        {
            "AlarmName": ALARM,
            "AlarmDescription": "nat-0aaa processed more than 10 GB in an hour.",
            "StateValue": "ALARM",
            "StateTransitionedTimestamp": WENT_OFF,
            "Metrics": [
                {"Id": "gb", "Expression": f"SUM(METRICS()) / {GIB}", "ReturnData": True},
                metric("m0", "BytesInFromSource"),
                metric("m1", "BytesInFromDestination"),
            ],
        }
    ]
    usual = aws.answer

    def answer(operation, params):
        if operation == "DescribeAlarms":
            found = [item for item in aws.alarms if item["AlarmName"] in params["AlarmNames"]]
            return {"MetricAlarms": found}
        if operation == "GetMetricData":
            return {"MetricDataResults": [{"Id": "gb", "Values": aws.gb, "StatusCode": "Complete"}]}
        if operation == "StartAutomationExecution":
            aws.started.append(params)
            return {"AutomationExecutionId": "1" * 36}
        return usual(operation, params)

    monkeypatch.setattr(aws, "answer", answer)

    def run(**changes):
        event = {
            "Alarm": ALARM,
            "Since": WENT_OFF.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "Wait": "PT86400S",
            "TopicArn": TOPIC,
            "PricePerGb": "0.045",
            "Drill": "false",
            "DocumentName": "nat-watch-snooze",
            "DocumentVersion": "3",
        }
        return module.handler({**event, **changes}, None)

    return run


def test_it_rings_with_what_it_cost_so_far(snooze, aws):
    assert snooze()["rang"] is True
    (message,) = aws.published
    assert message["TopicArn"] == TOPIC
    assert message["Subject"] == f"STILL BURNING, $16.20 so far: {ALARM}"
    assert "$16.20 for 360 GB in 24 hours" in message["Message"]
    assert "$486 a month" in message["Message"]
    assert "nat-0aaa processed more than 10 GB" in message["Message"]


def test_it_asks_for_the_alarms_own_metrics_from_the_hour_that_set_it_off(snooze, aws):
    snooze()
    (request,) = aws.called("GetMetricData")
    assert request["MetricDataQueries"] == aws.alarms[0]["Metrics"]
    assert request["StartTime"] == WENT_OFF - timedelta(hours=1)
    assert request["EndTime"] == NOW


def test_it_starts_the_next_snooze_on_the_same_version(snooze, aws):
    snooze()
    (started,) = aws.started
    assert started["DocumentName"] == "nat-watch-snooze"
    assert started["DocumentVersion"] == "3"
    assert started["Parameters"]["Alarm"] == [ALARM]
    assert started["Parameters"]["Wait"] == ["PT86400S"]
    assert started["Parameters"]["Since"] == ["2026-01-30T12:00:00Z"]


def test_it_stops_when_the_alarm_does(snooze, aws):
    aws.alarms[0]["StateValue"] = "OK"
    assert snooze()["rang"] is False
    assert aws.published == [] and aws.started == []


def test_it_stops_when_the_alarm_is_gone(snooze, aws):
    aws.alarms.clear()
    assert snooze()["rang"] is False
    assert aws.published == [] and aws.started == []


def test_an_alarm_that_went_off_again_rings_once_not_twice(snooze, aws):
    aws.alarms[0]["StateTransitionedTimestamp"] = NOW - timedelta(hours=2)
    assert snooze()["rang"] is False
    assert aws.published == [] and aws.started == []


def test_the_event_can_be_a_moment_older_than_the_alarm(snooze, aws):
    aws.alarms[0]["StateTransitionedTimestamp"] = WENT_OFF + timedelta(milliseconds=700)
    assert snooze()["rang"] is True


def test_one_hour_reads_as_one_hour(snooze, aws):
    aws.gb = [15.0]
    snooze()
    assert "in 1 hour\n" in aws.published[0]["Message"]


def test_a_drill_says_so_and_works_for_an_idle_gateway(snooze, aws):
    aws.gb = [0.0]
    snooze(Drill="true")
    assert aws.published[0]["Subject"].startswith("FIRE DRILL: STILL BURNING, $0.00 so far")


def test_a_long_alarm_name_still_fits_a_subject(snooze, aws):
    aws.alarms[0]["AlarmName"] = "nat-watch-" + "x" * 200
    snooze(Alarm=aws.alarms[0]["AlarmName"])
    assert len(aws.published[0]["Subject"]) == 100


def test_a_failed_message_fails_the_run(snooze, aws):
    aws.errors["Publish"] = client_error("Publish")
    with pytest.raises(Exception, match="Publish"):
        snooze()
    assert aws.started == []
