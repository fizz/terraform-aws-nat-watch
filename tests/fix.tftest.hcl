# The runbook that adds a missing gateway endpoint. Mocked provider: no AWS calls.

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

run "it_handles_new_subnets_unless_told_not_to" {
  command = apply

  assert {
    condition     = one([for step in jsondecode(aws_ssm_document.checker[0].content).mainSteps : step.inputs.InputPayload.FixDocument if step.name == "Check"]) == "nat-watch-add-endpoint"
    error_message = "The checker hands over what is safe to fix."
  }

  assert {
    condition     = one([for step in jsondecode(aws_ssm_document.checker[0].content).mainSteps : step.inputs.InputPayload.FixVersion if step.name == "Check"]) == "7"
    error_message = "Pinned to a version, never $DEFAULT."
  }

  assert {
    condition     = contains(jsondecode(aws_cloudwatch_event_rule.runbook_failed[0].event_pattern).detail.Definition, "nat-watch-add-endpoint")
    error_message = "A fix that fails has to say so."
  }

  assert {
    condition     = strcontains(jsondecode(aws_ssm_document.add_endpoint[0].content).description, "github.com/example/infra, folder network")
    error_message = "A stranger finds this one in the console too."
  }
}

run "the_fix_touches_gateway_endpoints_and_nothing_else" {
  command = apply

  assert {
    condition = toset([
      for action in flatten([for statement in jsondecode(aws_iam_role_policy.add_endpoint[0].policy).Statement : statement.Action]) :
      action if !strcontains(action, ":Describe")
    ]) == toset(["ec2:CreateVpcEndpoint", "ec2:ModifyVpcEndpoint", "ec2:CreateTags", "sns:Publish"])
    error_message = "It adds a route by way of an endpoint. It cannot delete one, or touch a NAT gateway."
  }
}

run "report_only" {
  command = apply

  variables {
    handle_new_subnets = false
  }

  assert {
    condition     = one([for step in jsondecode(aws_ssm_document.checker[0].content).mainSteps : step.inputs.InputPayload.FixDocument if step.name == "Check"]) == ""
    error_message = "With handle_new_subnets = false the checker only reports."
  }

  assert {
    condition     = length(aws_ssm_document.add_endpoint) == 1
    error_message = "The runbook stays, for a person to press."
  }
}

run "no_checker_no_fix" {
  command = plan

  variables {
    create_checker = false
  }

  assert {
    condition     = length(aws_ssm_document.add_endpoint) == 0 && length(aws_iam_role.add_endpoint) == 0
    error_message = "Nothing would start it."
  }
}
