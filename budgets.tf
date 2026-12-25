# Budgets on usage, not on cost: GB through NAT gateways and GB between zones.
# An alarm sees a bad hour. A budget sees a slow month. Off by default.
#
# Usage type names start with a Region code, except in us-east-1. The codes are
# from the AWS Regions guide, "AWS Region billing codes". The two GovCloud Regions
# are left out because AWS Budgets does not exist in that partition.

locals {
  usage_type_prefixes = {
    af-south-1     = "AFS1-"
    ap-east-1      = "APE1-"
    ap-east-2      = "APE2-"
    ap-northeast-1 = "APN1-"
    ap-northeast-2 = "APN2-"
    ap-northeast-3 = "APN3-"
    ap-south-1     = "APS3-"
    ap-south-2     = "APS5-"
    ap-southeast-1 = "APS1-"
    ap-southeast-2 = "APS2-"
    ap-southeast-3 = "APS4-"
    ap-southeast-4 = "APS6-"
    ap-southeast-5 = "APS7-"
    ap-southeast-6 = "APS8-"
    ap-southeast-7 = "APS9-"
    ca-central-1   = "CAN1-"
    ca-west-1      = "CAN2-"
    eu-central-1   = "EUC1-"
    eu-central-2   = "EUC2-"
    eu-north-1     = "EUN1-"
    eu-south-1     = "EUS1-"
    eu-south-2     = "EUS2-"
    eu-west-1      = "EU-"
    eu-west-2      = "EUW2-"
    eu-west-3      = "EUW3-"
    il-central-1   = "ILC1-"
    me-central-1   = "MEC1-"
    me-south-1     = "MES1-"
    mx-central-1   = "MXC1-"
    sa-east-1      = "SAE1-"
    us-east-1      = ""
    us-east-2      = "USE2-"
    us-west-1      = "USW1-"
    us-west-2      = "USW2-"
  }

  usage_type_prefix = lookup(local.usage_type_prefixes, local.region, null)

  # What the caller gave, else the derived name, else nothing, which the
  # precondition below refuses.
  usage_budgets = {
    for name, item in {
      nat-gateway = {
        limit_gb = var.usage_budgets.nat_gateway_gb
        given    = var.usage_budgets.nat_gateway_usage_types
        suffix   = "NatGateway-Bytes"
      }
      cross-az = {
        limit_gb = var.usage_budgets.cross_az_gb
        given    = var.usage_budgets.cross_az_usage_types
        suffix   = "DataTransfer-Regional-Bytes"
      }
      } : name => {
      limit_gb = item.limit_gb
      usage_types = (
        item.given != null ? item.given :
        local.usage_type_prefix != null ? ["${local.usage_type_prefix}${item.suffix}"] : []
      )
    } if item.limit_gb != null
  }
}

resource "aws_budgets_budget" "usage" {
  for_each = local.usage_budgets

  name         = "${var.name}-${local.region}-${each.key}"
  budget_type  = "USAGE"
  time_unit    = "MONTHLY"
  limit_amount = tostring(each.value.limit_gb)
  limit_unit   = "GB"

  cost_filter {
    name   = "UsageType"
    values = each.value.usage_types
  }

  dynamic "notification" {
    for_each = toset(var.usage_budgets.alert_percents)
    content {
      notification_type         = "ACTUAL"
      comparison_operator       = "GREATER_THAN"
      threshold                 = notification.value
      threshold_type            = "PERCENTAGE"
      subscriber_sns_topic_arns = [local.topic_arn]
    }
  }

  tags = var.tags

  lifecycle {
    precondition {
      condition     = local.partition == "aws"
      error_message = "AWS Budgets does not exist in the ${local.partition} partition. Leave usage_budgets unset here and create the budget in the commercial account that pays for this one."
    }

    precondition {
      condition     = length(each.value.usage_types) > 0
      error_message = "This module does not know the billing prefix for ${local.region}. Find the usage type in Cost Explorer and pass it in nat_gateway_usage_types or cross_az_usage_types."
    }
  }

  depends_on = [aws_sns_topic_policy.this]
}
