"""Start one check for a burst of changes.

One terraform apply makes dozens of network calls in a minute, and each runs
this. The first takes the turn and starts a check that sleeps first. The rest
see that the turn is taken, and stop.
"""

from datetime import UTC, datetime, timedelta

import boto3
from botocore.exceptions import ClientError

# Only matters when a check never ran. A check gives the turn back when it starts.
LONGEST_TURN = timedelta(minutes=15)


def utc_now():
    return datetime.now(UTC)


def handler(event, context):
    dynamodb = boto3.client("dynamodb")
    now = utc_now()
    try:
        dynamodb.put_item(
            TableName=event["StateTable"],
            Item={"Id": {"S": "turn"}, "EndsAt": {"N": str(int((now + LONGEST_TURN).timestamp()))}},
            ConditionExpression="attribute_not_exists(Id) OR EndsAt < :now",
            ExpressionAttributeValues={":now": {"N": str(int(now.timestamp()))}},
        )
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return {"started": False}
        raise
    try:
        boto3.client("ssm").start_automation_execution(
            DocumentName=event["DocumentName"],
            DocumentVersion=event["DocumentVersion"],
            Parameters={"Wait": [event["Wait"]]},
        )
    except ClientError:
        dynamodb.delete_item(TableName=event["StateTable"], Key={"Id": {"S": "turn"}})
        raise
    return {"started": True}
