# Budgets on usage, not on cost: GB through NAT gateways and GB between zones.
# An alarm sees a bad hour. A budget sees a slow month.
#
# It runs in the account that gets the bill, which can be a different account in a
# different partition from the one it counts. GovCloud has no AWS Budgets, and its
# usage is on the bill of a commercial account under its own Region code. So the
# provider here is the commercial account, and usage_region is the GovCloud Region.
# Nothing assumes a role from one partition into the other.
#
# Usage type names start with a Region code, except in us-east-1. The codes are
# from the AWS Regions guide, "AWS Region billing codes".

data "aws_partition" "billing" {}

data "aws_region" "billing" {}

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
    us-gov-east-1  = "UGE1-"
    us-gov-west-1  = "UGW1-"
    us-west-1      = "USW1-"
    us-west-2      = "USW2-"
  }

  usage_region      = coalesce(var.usage_region, data.aws_region.billing.region)
  usage_type_prefix = lookup(local.usage_type_prefixes, local.usage_region, null)

  # What the caller gave, else the derived name, else nothing, which the
  # precondition below refuses.
  budgets = {
    for name, item in {
      nat-gateway = {
        limit_gb = var.nat_gateway_gb
        given    = var.nat_gateway_usage_types
        suffix   = "NatGateway-Bytes"
      }
      cross-az = {
        limit_gb = var.cross_az_gb
        given    = var.cross_az_usage_types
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
  for_each = local.budgets

  name         = "${var.name}-${local.usage_region}-${each.key}"
  budget_type  = "USAGE"
  time_unit    = "MONTHLY"
  limit_amount = tostring(each.value.limit_gb)
  limit_unit   = "GB"

  cost_filter {
    name   = "UsageType"
    values = each.value.usage_types
  }

  dynamic "cost_filter" {
    for_each = length(var.account_ids) > 0 ? [var.account_ids] : []
    content {
      name   = "LinkedAccount"
      values = cost_filter.value
    }
  }

  dynamic "notification" {
    for_each = toset(var.alert_percents)
    content {
      notification_type          = "ACTUAL"
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value
      threshold_type             = "PERCENTAGE"
      subscriber_sns_topic_arns  = var.sns_topic_arn == null ? [] : [var.sns_topic_arn]
      subscriber_email_addresses = var.emails
    }
  }

  tags = var.tags

  lifecycle {
    precondition {
      condition     = data.aws_partition.billing.partition == "aws"
      error_message = "AWS Budgets does not exist in the ${data.aws_partition.billing.partition} partition. Give this module a provider for the commercial account that gets the bill, and set usage_region to the Region to count."
    }

    precondition {
      condition     = length(each.value.usage_types) > 0
      error_message = "This module does not know the billing prefix for ${local.usage_region}. Find the usage type in Cost Explorer and pass it in nat_gateway_usage_types or cross_az_usage_types."
    }

    precondition {
      condition     = var.sns_topic_arn != null || length(var.emails) > 0
      error_message = "Nobody would hear from this budget. Set emails or sns_topic_arn."
    }
  }
}
