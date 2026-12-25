"""One check for a burst of changes."""

import importlib.util
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import NOW, client_error


@pytest.fixture
def turn(aws, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    spec = importlib.util.spec_from_file_location("turn", Path(__file__).parents[1] / "runbooks" / "turn.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    aws.clock, aws.until, aws.started = NOW, None, []
    monkeypatch.setattr(module, "utc_now", lambda: aws.clock)

    def answer(operation, params):
        """A conditional write, as DynamoDB does it."""
        if operation == "PutItem":
            assert params["ConditionExpression"] == "attribute_not_exists(Id) OR EndsAt < :now"
            if aws.until is not None and aws.until >= int(params["ExpressionAttributeValues"][":now"]["N"]):
                raise client_error("PutItem", "ConditionalCheckFailedException", "The turn is taken")
            aws.until = int(params["Item"]["EndsAt"]["N"])
            return {}
        if operation == "DeleteItem":
            aws.until = None
            return {}
        if operation == "StartAutomationExecution":
            aws.started.append(params)
            return {"AutomationExecutionId": "1" * 36}
        raise AssertionError(operation)

    monkeypatch.setattr(aws, "answer", answer)
    event = {"StateTable": "nat-watch", "DocumentName": "nat-watch", "DocumentVersion": "3", "Wait": "PT5M"}
    return lambda: module.handler(event, None)


def test_the_first_change_starts_a_check(turn, aws):
    assert turn() == {"started": True}
    (started,) = aws.started
    assert started["DocumentName"] == "nat-watch"
    assert started["DocumentVersion"] == "3"
    assert started["Parameters"] == {"Wait": ["PT5M"]}


def test_the_rest_of_the_burst_starts_nothing(turn, aws):
    assert [turn()["started"] for _ in range(50)] == [True] + [False] * 49
    assert len(aws.started) == 1


def test_a_check_that_never_ran_does_not_block_the_next_one(turn, aws):
    turn()
    aws.clock += timedelta(minutes=16)
    assert turn() == {"started": True}


def test_a_failed_start_gives_the_turn_back(turn, aws):
    aws.errors["StartAutomationExecution"] = client_error("StartAutomationExecution")
    with pytest.raises(Exception, match="StartAutomationExecution"):
        turn()
    aws.errors.clear()
    assert turn() == {"started": True}


def test_any_other_database_error_fails_the_run(turn, aws):
    aws.errors["PutItem"] = client_error("PutItem")
    with pytest.raises(Exception, match="PutItem"):
        turn()
