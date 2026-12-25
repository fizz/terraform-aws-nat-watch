# The budgets, which run in the account that gets the bill. Mocked provider: no AWS calls.

mock_provider "aws" {
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }

  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }
}

variables {
  emails = ["finops@example.com"]
}

run "govcloud_is_counted_from_the_account_that_gets_its_bill" {
  command = plan

  module {
    source = "./modules/usage-budgets"
  }

  variables {
    usage_region   = "us-gov-east-1"
    account_ids    = ["123456789012"]
    nat_gateway_gb = 500
    cross_az_gb    = 1000
  }

  assert {
    condition     = output.usage_types == { nat-gateway = tolist(["UGE1-NatGateway-Bytes"]), cross-az = tolist(["UGE1-DataTransfer-Regional-Bytes"]) }
    error_message = "The commercial bill lists GovCloud usage under its own Region code."
  }

  assert {
    condition     = output.budget_names["nat-gateway"] == "nat-watch-us-gov-east-1-nat-gateway"
    error_message = "The name says which Region it counts, not where the budget lives."
  }

  assert {
    condition     = { for filter in aws_budgets_budget.usage["nat-gateway"].cost_filter : filter.name => filter.values } == { UsageType = tolist(["UGE1-NatGateway-Bytes"]), LinkedAccount = tolist(["123456789012"]) }
    error_message = "A payer account sees everybody, so it counts only the accounts it was given."
  }

  assert {
    condition     = alltrue([for item in aws_budgets_budget.usage : item.budget_type == "USAGE" && item.limit_unit == "GB"])
    error_message = "The budgets count GB, not dollars."
  }

  assert {
    condition     = alltrue([for item in aws_budgets_budget.usage["nat-gateway"].notification : item.subscriber_email_addresses == toset(["finops@example.com"])])
    error_message = "A topic in GovCloud is out of reach, so the budget writes to people."
  }
}

run "the_default_is_the_providers_own_region" {
  command = plan

  module {
    source = "./modules/usage-budgets"
  }

  override_data {
    target = data.aws_region.billing
    values = { region = "us-west-2" }
  }

  variables {
    nat_gateway_gb = 500
  }

  assert {
    condition     = output.usage_types == { nat-gateway = tolist(["USW2-NatGateway-Bytes"]) }
    error_message = "us-west-2 bills as USW2, and only the budget that was asked for exists."
  }

  assert {
    condition     = [for filter in aws_budgets_budget.usage["nat-gateway"].cost_filter : filter.name] == ["UsageType"]
    error_message = "No account filter unless one was asked for."
  }
}

run "usage_types_can_be_given" {
  command = plan

  module {
    source = "./modules/usage-budgets"
  }

  variables {
    nat_gateway_gb          = 500
    nat_gateway_usage_types = ["USE2-NatGateway-Bytes"]
  }

  assert {
    condition     = output.usage_types["nat-gateway"] == tolist(["USE2-NatGateway-Bytes"])
    error_message = "What the caller gives is used unchanged."
  }
}

run "a_region_with_no_known_prefix" {
  command = plan

  module {
    source = "./modules/usage-budgets"
  }

  variables {
    usage_region   = "xx-new-1"
    nat_gateway_gb = 500
  }

  expect_failures = [aws_budgets_budget.usage]
}

run "the_provider_has_to_be_the_commercial_account" {
  command = plan

  module {
    source = "./modules/usage-budgets"
  }

  override_data {
    target = data.aws_partition.billing
    values = { partition = "aws-us-gov" }
  }

  variables {
    usage_region   = "us-gov-west-1"
    nat_gateway_gb = 500
  }

  expect_failures = [aws_budgets_budget.usage]
}

run "somebody_has_to_hear_it" {
  command = plan

  module {
    source = "./modules/usage-budgets"
  }

  variables {
    emails         = []
    nat_gateway_gb = 500
  }

  expect_failures = [aws_budgets_budget.usage]
}
