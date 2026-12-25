# The two levels, the investigation and the fire drill. Mocked provider: no credentials, no AWS calls.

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
    condition     = strcontains(aws_iam_role_policy.investigate[0].policy, ":loud") && strcontains(aws_cloudwatch_event_target.investigate["fire"].input_transformer[0].input_template, ":loud")
    error_message = "The name of whoever burns it goes to the louder topic too."
  }
}

run "each_level_checks_again_in_its_own_time" {
  command = apply

  assert {
    condition = (
      strcontains(aws_cloudwatch_event_target.investigate["smoke"].input_transformer[0].input_template, "\"Again\": [\"PT86400S\"]") &&
      strcontains(aws_cloudwatch_event_target.investigate["fire"].input_transformer[0].input_template, "\"Again\": [\"PT14400S\"]")
    )
    error_message = "Smoke is checked again after a day, fire after 4 hours."
  }

  assert {
    condition     = strcontains(aws_cloudwatch_event_target.investigate["fire"].input_transformer[0].input_template, "\"Wait\": [\"PT120S\"]")
    error_message = "CloudWatch checks each alarm once a minute, so fire can go off a minute after smoke. In a live test it was 51 seconds."
  }

  assert {
    condition     = jsondecode(aws_cloudwatch_event_rule.investigate["smoke"].event_pattern).detail.state.value == ["ALARM"]
    error_message = "Only an alarm that goes off starts an investigation."
  }

  assert {
    condition     = jsondecode(aws_cloudwatch_event_rule.investigate["fire"].event_pattern).detail.alarmName == ["nat-watch-main-fire"]
    error_message = "A rule listens to this module's alarms and no others."
  }
}

run "the_runbook_is_pinned_to_its_version" {
  command = apply

  assert {
    condition     = endswith(aws_cloudwatch_event_target.investigate["smoke"].arn, ":automation-definition/nat-watch-investigate:7")
    error_message = "$DEFAULT floats, like a :latest tag."
  }

  assert {
    condition     = strcontains(aws_cloudwatch_event_target.investigate["smoke"].input_transformer[0].input_template, "\"DocumentVersion\": [\"7\"]")
    error_message = "The next check runs the version this one ran."
  }
}

run "it_records_only_while_something_burns" {
  command = apply

  assert {
    condition     = [for step in jsondecode(aws_ssm_document.investigate[0].content).mainSteps : step.name] == ["Wait", "Look", "IsItOn", "Record", "NameIt", "StopRecording"]
    error_message = "Look first, record, name, and a way to stop the recording."
  }

  assert {
    condition = one([
      for step in jsondecode(aws_ssm_document.investigate[0].content).mainSteps : step.inputs.Choices[0]
      if step.name == "IsItOn"
    ]) == { NextStep = "Record", Variable = "{{ Look.State }}", StringEquals = "burning" }
    error_message = "Nothing to record when the alarm stopped or another run has it."
  }

  assert {
    condition = alltrue([
      for step in jsondecode(aws_ssm_document.investigate[0].content).mainSteps :
      step.onFailure == "step:StopRecording" && step.onCancel == "step:StopRecording"
      if contains(["Record", "NameIt"], step.name)
    ])
    error_message = "A recording nobody stops keeps costing money, in a module about that."
  }

  assert {
    condition     = aws_cloudwatch_log_group.recordings[0].retention_in_days == 1
    error_message = "The recordings say who talks to whom. Nobody needs them tomorrow."
  }
}

run "it_can_delete_its_own_recordings_and_no_others" {
  command = apply

  assert {
    condition = one([
      for statement in jsondecode(aws_iam_role_policy.investigate[0].policy).Statement : statement.Condition
      if contains(flatten([statement.Action]), "ec2:DeleteFlowLogs")
    ]) == { StringEquals = { "aws:ResourceTag/NatWatch" = "nat-watch" } }
    error_message = "Somebody else's flow log is evidence."
  }

  assert {
    condition     = strcontains(aws_iam_role.recorder[0].assume_role_policy, "vpc-flow-logs.amazonaws.com")
    error_message = "AWS writes the recording with a role of its own."
  }
}

run "a_broken_investigation_says_so" {
  command = apply

  assert {
    condition     = jsondecode(aws_cloudwatch_event_rule.runbook_failed[0].event_pattern).detail.Definition == ["nat-watch-investigate"]
    error_message = "An investigation that breaks is silent, and silence reads as good news."
  }

  assert {
    condition     = strcontains(aws_sns_topic_policy.this[0].policy, "events.amazonaws.com")
    error_message = "The rule for a failed runbook has to be able to publish."
  }

  assert {
    condition     = strcontains(aws_cloudwatch_metric_alarm.nat["main-fire"].alarm_description, "Who is behind it follows")
    error_message = "The first message says that the name is coming."
  }
}

run "without_the_checker_there_is_no_fix_to_offer" {
  command = apply

  assert {
    condition = one([
      for step in jsondecode(aws_ssm_document.investigate[0].content).mainSteps : step.inputs.InputPayload.FixDocument
      if step.name == "NameIt"
    ]) == "none"
    error_message = "The message must not link to a runbook that does not exist."
  }
}

run "the_message_offers_the_fix" {
  command = apply

  variables {
    create_checker = true
  }

  assert {
    condition = one([
      for step in jsondecode(aws_ssm_document.investigate[0].content).mainSteps : step.inputs.InputPayload.FixDocument
      if step.name == "NameIt"
    ]) == "nat-watch-add-endpoint"
    error_message = "The runbook to press."
  }
}

run "a_pause_longer_than_a_runbook_can_sleep_is_refused" {
  command = plan

  variables {
    check_again_hours = { smoke = 168 }
  }

  expect_failures = [var.check_again_hours]
}

run "only_the_alarms" {
  command = plan

  variables {
    create_investigator = false
  }

  assert {
    condition     = length(aws_ssm_document.investigate) == 0 && length(aws_cloudwatch_event_rule.investigate) == 0 && length(aws_iam_role.investigate) == 0 && length(aws_cloudwatch_log_group.recordings) == 0
    error_message = "create_investigator = false leaves only the alarms."
  }

  assert {
    condition     = !strcontains(aws_cloudwatch_metric_alarm.nat["main-fire"].alarm_description, "follows")
    error_message = "No promise of a name that never comes."
  }
}

run "no_gateways_nobody_to_name" {
  command = plan

  variables {
    nat_gateways = {}
  }

  assert {
    condition     = length(aws_ssm_document.investigate) == 0
    error_message = "Nothing to investigate."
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
    condition     = strcontains(aws_cloudwatch_event_target.investigate["smoke"].input_transformer[0].input_template, "\"Again\": [\"PT900S\"]")
    error_message = "Nobody waits a day to see if the second check works."
  }
}

run "govcloud_gets_its_own_arns" {
  command = apply

  override_data {
    target = data.aws_partition.current
    values = { partition = "aws-us-gov" }
  }

  assert {
    condition     = startswith(aws_cloudwatch_event_target.investigate["smoke"].arn, "arn:aws-us-gov:ssm:")
    error_message = "GovCloud has its own partition in every ARN."
  }
}
