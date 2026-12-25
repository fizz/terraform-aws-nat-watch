# The runbook that deletes an unused NAT gateway. Mocked provider: no AWS calls.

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
  managed_in = "github.com/example/infra, folder network"
}

run "it_looks_before_it_deletes" {
  command = apply

  assert {
    condition     = [for step in jsondecode(aws_ssm_document.remove_nat[0].content).mainSteps : step.name] == ["LookFirst", "Delete", "WaitUntilGone", "HasAddresses", "Release", "SayIt"]
    error_message = "Look first. The address can only go after the gateway has."
  }

  assert {
    condition = one([
      for step in jsondecode(aws_ssm_document.remove_nat[0].content).mainSteps : step.inputs.InputPayload.IdleDays
      if step.name == "LookFirst"
    ]) == "14"
    error_message = "Unused means what the report calls unused."
  }

  assert {
    condition     = contains(jsondecode(aws_cloudwatch_event_rule.runbook_failed[0].event_pattern).detail.Definition, "nat-watch-remove-nat")
    error_message = "A removal that stops halfway has to say so."
  }

  assert {
    condition     = strcontains(jsondecode(aws_ssm_document.remove_nat[0].content).description, "github.com/example/infra, folder network")
    error_message = "A stranger finds this one in the console too."
  }
}

run "nothing_starts_it_but_a_person" {
  command = apply

  assert {
    condition     = !strcontains(aws_iam_role_policy.checker[0].policy, "remove-nat") && !strcontains(aws_iam_role_policy.start[0].policy, "remove-nat")
    error_message = "Deleting is for a person to start."
  }

  assert {
    condition = toset([
      for action in flatten([for statement in jsondecode(aws_iam_role_policy.remove_nat[0].policy).Statement : statement.Action]) :
      action if !strcontains(action, ":Describe") && !strcontains(action, ":Get")
    ]) == toset(["ec2:DeleteNatGateway", "ec2:ReleaseAddress", "sns:Publish"])
    error_message = "It deletes a NAT gateway and releases its address, and nothing else."
  }
}

run "the_report_knows_both_buttons" {
  command = apply

  assert {
    condition = jsondecode(one([
      for step in jsondecode(aws_ssm_document.checker[0].content).mainSteps : step.inputs.InputPayload.PressJson if step.name == "Check"
    ])) == { "add-endpoint" = "nat-watch-add-endpoint", "remove-nat" = "nat-watch-remove-nat" }
    error_message = "A finding with a runbook comes with the button."
  }
}

run "it_can_be_left_out" {
  command = apply

  variables {
    offer_nat_removal = false
  }

  assert {
    condition     = length(aws_ssm_document.remove_nat) == 0 && length(aws_iam_role.remove_nat) == 0
    error_message = "Some teams want no role that can delete a NAT gateway."
  }

  assert {
    condition = jsondecode(one([
      for step in jsondecode(aws_ssm_document.checker[0].content).mainSteps : step.inputs.InputPayload.PressJson if step.name == "Check"
    ])) == { "add-endpoint" = "nat-watch-add-endpoint" }
    error_message = "No button for a runbook that does not exist."
  }
}
