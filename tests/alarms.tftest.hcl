# The two levels, the snooze and the fire drill. Mocked provider: no credentials, no AWS calls.

mock_provider "aws" {
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }

  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }

  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }

  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-1:123456789012:nat-watch" }
  }

  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/nat-watch" }
  }

  mock_resource "aws_ssm_document" {
    defaults = { latest_version = "7" }
  }

  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:us-east-1:123456789012:rule/nat-watch" }
  }
}

variables {
  managed_in     = "github.com/example/infra, folder network"
  fire_topic_arn = "arn:aws:sns:us-east-1:123456789012:loud"
  create_checker = false
  nat_gateways   = { main = { id = "nat-0123456789abcdef0" } }
}

run "fire_is_ten_times_smoke" {
  command = plan

  assert {
    condition     = aws_cloudwatch_metric_alarm.nat["main-smoke"].threshold == 10 && aws_cloudwatch_metric_alarm.nat["main-fire"].threshold == 100
    error_message = "Fire starts at ten times the smoke limit."
  }
}

run "a_gateway_can_have_its_own_fire_limit" {
  command = plan

  variables {
    nat_gateways = {
      main  = { id = "nat-0123456789abcdef0", gb_per_hour = 5 }
      small = { id = "nat-0123456789abcdef1", gb_per_hour = 5, fire_gb_per_hour = 20 }
    }
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.nat["main-fire"].threshold == 50 && aws_cloudwatch_metric_alarm.nat["small-fire"].threshold == 20
    error_message = "The gateway's own fire limit wins, and ten times its smoke limit is the default."
  }
}

run "fire_below_smoke_is_refused" {
  command = plan

  variables {
    nat_gateways = { main = { id = "nat-0123456789abcdef0", gb_per_hour = 5, fire_gb_per_hour = 4 } }
  }

  expect_failures = [var.nat_gateways]
}

run "fire_uses_the_smoke_topic_unless_told" {
  command = apply

  variables {
    fire_topic_arn = null
  }

  expect_failures = [check.fire_interrupts_somebody]

  assert {
    condition     = one(aws_cloudwatch_metric_alarm.nat["main-fire"].alarm_actions) == "arn:aws:sns:us-east-1:123456789012:nat-watch"
    error_message = "Without a louder topic, fire still has to reach somebody."
  }
}

run "fire_goes_to_the_louder_topic" {
  command = apply

  variables {
    fire_topic_arn = "arn:aws:sns:us-east-1:123456789012:loud"
  }

  assert {
    condition = (
      one(aws_cloudwatch_metric_alarm.nat["main-fire"].alarm_actions) == "arn:aws:sns:us-east-1:123456789012:loud" &&
      one(aws_cloudwatch_metric_alarm.nat["main-smoke"].alarm_actions) == "arn:aws:sns:us-east-1:123456789012:nat-watch"
    )
    error_message = "Only fire goes to the louder topic."
  }

  assert {
    condition     = strcontains(aws_iam_role_policy.snooze[0].policy, ":loud") && strcontains(aws_cloudwatch_event_target.snooze["fire"].input_transformer[0].input_template, ":loud")
    error_message = "The fire snooze rings on the louder topic too."
  }
}

run "each_level_has_its_own_snooze" {
  command = apply

  assert {
    condition = (
      strcontains(aws_cloudwatch_event_target.snooze["smoke"].input_transformer[0].input_template, "PT86400S") &&
      strcontains(aws_cloudwatch_event_target.snooze["fire"].input_transformer[0].input_template, "PT14400S")
    )
    error_message = "Smoke rings again after a day, fire after 4 hours."
  }

  assert {
    condition     = jsondecode(aws_cloudwatch_event_rule.snooze["smoke"].event_pattern).detail.state.value == ["ALARM"]
    error_message = "Only an alarm that goes off starts a snooze."
  }

  assert {
    condition     = jsondecode(aws_cloudwatch_event_rule.snooze["fire"].event_pattern).detail.alarmName == ["nat-watch-main-fire"]
    error_message = "A rule listens to this module's alarms and no others."
  }
}

run "the_runbook_is_pinned_to_its_version" {
  command = apply

  assert {
    condition     = endswith(aws_cloudwatch_event_target.snooze["smoke"].arn, ":automation-definition/nat-watch-snooze:7")
    error_message = "$DEFAULT floats, like a :latest tag."
  }

  assert {
    condition     = strcontains(aws_cloudwatch_event_target.snooze["smoke"].input_transformer[0].input_template, "\"DocumentVersion\": [\"7\"]")
    error_message = "The next snooze runs the version this one ran."
  }
}

run "the_runbook_sleeps_and_then_looks" {
  command = apply

  assert {
    condition     = [for step in jsondecode(aws_ssm_document.snooze[0].content).mainSteps : step.action] == ["aws:sleep", "aws:executeScript"]
    error_message = "Two steps, and no compute of ours."
  }

  assert {
    condition     = jsondecode(aws_cloudwatch_event_rule.runbook_failed[0].event_pattern).detail.Definition == ["nat-watch-snooze"]
    error_message = "A snooze that breaks is silent, and silence reads as good news."
  }

  assert {
    condition     = strcontains(aws_sns_topic_policy.this[0].policy, "events.amazonaws.com")
    error_message = "The rule for a failed runbook has to be able to publish."
  }
}

run "a_snooze_longer_than_a_runbook_can_sleep_is_refused" {
  command = plan

  variables {
    snooze_hours = { smoke = 168 }
  }

  expect_failures = [var.snooze_hours]
}

run "no_snooze" {
  command = plan

  variables {
    create_snooze = false
  }

  assert {
    condition     = length(aws_ssm_document.snooze) == 0 && length(aws_cloudwatch_event_rule.snooze) == 0 && length(aws_iam_role.snooze) == 0
    error_message = "create_snooze = false leaves only the alarms."
  }
}

run "no_gateways_no_snooze" {
  command = plan

  variables {
    nat_gateways = {}
  }

  assert {
    condition     = length(aws_ssm_document.snooze) == 0
    error_message = "Nothing to ring about."
  }
}

run "a_fire_drill_sets_off_everything" {
  command = apply

  variables {
    fire_drill = true
  }

  expect_failures = [check.fire_drill_is_over]

  assert {
    condition     = aws_cloudwatch_metric_alarm.nat["main-smoke"].threshold == -1 && aws_cloudwatch_metric_alarm.nat["main-fire"].threshold == -1
    error_message = "An idle gateway reports 0, so only a limit below 0 goes off for every gateway."
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.nat["main-smoke"].treat_missing_data == "notBreaching"
    error_message = "A wrong gateway id has no data. It has to stay silent in a drill, because that is what the drill is for."
  }

  assert {
    condition     = startswith(aws_cloudwatch_metric_alarm.nat["main-smoke"].alarm_description, "FIRE DRILL")
    error_message = "Whoever gets the email has to see that it is a test."
  }

  assert {
    condition     = strcontains(aws_cloudwatch_event_target.snooze["smoke"].input_transformer[0].input_template, "PT300S")
    error_message = "Nobody waits a day to see if the snooze works."
  }
}

run "govcloud_gets_its_own_arns" {
  command = apply

  override_data {
    target = data.aws_partition.current
    values = { partition = "aws-us-gov" }
  }

  assert {
    condition     = startswith(aws_cloudwatch_event_target.snooze["smoke"].arn, "arn:aws-us-gov:ssm:")
    error_message = "GovCloud has its own partition in every ARN."
  }
}
