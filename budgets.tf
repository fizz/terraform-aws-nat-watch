# Usage budgets, off by default. The work is in modules/usage-budgets, because a
# GovCloud account needs it with another provider: the account that gets its bill.

locals {
  has_budgets = var.usage_budgets.nat_gateway_gb != null || var.usage_budgets.cross_az_gb != null
}

module "usage_budgets" {
  source = "./modules/usage-budgets"
  count  = local.has_budgets && local.partition == "aws" ? 1 : 0

  name                    = var.name
  nat_gateway_gb          = var.usage_budgets.nat_gateway_gb
  cross_az_gb             = var.usage_budgets.cross_az_gb
  nat_gateway_usage_types = var.usage_budgets.nat_gateway_usage_types
  cross_az_usage_types    = var.usage_budgets.cross_az_usage_types
  alert_percents          = var.usage_budgets.alert_percents
  sns_topic_arn           = local.topic_arn
  tags                    = local.tags

  depends_on = [aws_sns_topic_policy.this]
}
