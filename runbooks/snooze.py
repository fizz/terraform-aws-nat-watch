"""Ring again while a CloudWatch alarm stays on, with what it has cost so far.

CloudWatch sends one message when an alarm goes off, and then none for as long
as it stays on. The runbook sleeps, runs this, and this starts the next run.
"""

from datetime import UTC, datetime, timedelta

import boto3

HOURS_PER_MONTH = 720  # 30 days, so a monthly figure here is a 30-day figure
PASSED_ON = ("Alarm", "Since", "Wait", "TopicArn", "DocumentVersion")


def utc_now():
    return datetime.now(UTC)


def handler(event, context):
    cloudwatch = boto3.client("cloudwatch")
    found = cloudwatch.describe_alarms(AlarmNames=[event["Alarm"]])["MetricAlarms"]
    if not found:
        return {"rang": False, "why": "the alarm is gone"}
    alarm = found[0]
    if alarm["StateValue"] != "ALARM":
        return {"rang": False, "why": f"the alarm is {alarm['StateValue']}"}
    # It stopped and went off again. That started a snooze of its own, so this one
    # ends. The event has whole seconds, so it can be a moment older than the alarm.
    went_off = alarm["StateTransitionedTimestamp"]
    if went_off > datetime.fromisoformat(event["Since"]) + timedelta(minutes=1):
        return {"rang": False, "why": "a later snooze has it"}

    # The alarm's own metrics, so the bytes are added up in one place: the alarm.
    pages = cloudwatch.get_paginator("get_metric_data").paginate(
        MetricDataQueries=alarm["Metrics"],
        StartTime=went_off - timedelta(hours=1),  # the hour that set it off
        EndTime=utc_now(),
    )
    values = [value for page in pages for result in page["MetricDataResults"] for value in result["Values"]]
    subject, message = write(alarm, values, float(event["PricePerGb"]), event["Drill"] == "true")
    boto3.client("sns").publish(TopicArn=event["TopicArn"], Subject=subject, Message=message)

    # aws:loop ends after 100 rounds. A fire can last longer than that.
    boto3.client("ssm").start_automation_execution(
        DocumentName=event["DocumentName"],
        DocumentVersion=event["DocumentVersion"],
        Parameters={name: [event[name]] for name in PASSED_ON},
    )
    return {"rang": True, "subject": subject}


def write(alarm, values, price, drill):
    gb, hours = sum(values), max(1, len(values))
    subject = f"STILL BURNING, ${gb * price:,.2f} so far: {alarm['AlarmName']}"
    message = "\n".join(
        [
            f"{alarm['AlarmName']} is still on.",
            "",
            f"So far: ${gb * price:,.2f} for {gb:,.0f} GB in {hours} hour{'' if hours == 1 else 's'}",
            f"At this rate: ${gb / hours * HOURS_PER_MONTH * price:,.0f} a month",
            "",
            alarm.get("AlarmDescription", ""),
            "",
            "This rings again until the alarm stops. "
            "If the traffic belongs there, raise the limit for this gateway.",
        ]
    )
    return f"{'FIRE DRILL: ' if drill else ''}{subject}"[:100], message
