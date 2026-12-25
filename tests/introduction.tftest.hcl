# Whoever gets the alert never installed this, and whoever did is gone. Mocked provider: no AWS calls.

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
  nat_gateways   = { main = { id = "nat-0123456789abcdef0" } }
}

run "every_alarm_says_what_it_is_and_where_its_code_is" {
  command = apply

  assert {
    condition = alltrue([
      for alarm in aws_cloudwatch_metric_alarm.nat :
      strcontains(alarm.alarm_description, "github.com/example/infra, folder network") &&
      strcontains(alarm.alarm_description, "123456789012") &&
      length(alarm.alarm_description) <= 1024
    ])
    error_message = "The alarm email is all a stranger has: what this is, which account, and where to change it. AWS allows 1,024 characters."
  }
}

run "every_runbook_says_it_too" {
  command = apply

  assert {
    condition = alltrue([
      for document in concat(aws_ssm_document.checker, aws_ssm_document.changes, aws_ssm_document.investigate, aws_ssm_document.add_endpoint) :
      strcontains(jsondecode(document.content).description, "github.com/example/infra, folder network")
    ])
    error_message = "Somebody finds these in the console with no idea where they came from."
  }

  assert {
    condition     = strcontains(aws_cloudwatch_event_target.runbook_failed[0].input_transformer[0].input_template, "github.com/example/infra, folder network")
    error_message = "The email about a broken runbook reaches the same stranger."
  }

  assert {
    condition     = strcontains(one([for step in jsondecode(aws_ssm_document.checker[0].content).mainSteps : step.inputs.InputPayload.Introduction if step.name == "Check"]), "github.com/example/infra, folder network")
    error_message = "The checker puts it at the end of its report."
  }
}

run "it_has_to_know_where_its_code_is" {
  command = plan

  variables {
    managed_in = ""
  }

  expect_failures = [var.managed_in]
}

run "text_that_would_break_a_runbook_is_refused" {
  command = plan

  variables {
    managed_in = "{{ somewhere }}"
  }

  expect_failures = [var.managed_in]
}

run "one_inbox_is_not_enough" {
  command = plan

  variables {
    emails = ["one-person@example.com"]
  }

  expect_failures = [check.somebody_is_listening]
}

run "a_fire_that_lands_with_the_smoke_is_warned_about" {
  command = plan

  variables {
    fire_topic_arn = null
  }

  expect_failures = [check.fire_interrupts_somebody]
}
