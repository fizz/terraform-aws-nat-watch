# NAT gateway and cross-AZ charges come from routes that work. Nothing fails, so
# nothing alerts. This module watches for them:
#
#   main.tf         the topic everything reports to, and the NAT gateway alarms
#   investigate.tf  finds out who is behind an alarm, and checks again while it is on
#   checker.tf      reads the network and reports what changed
#   fix.tf          adds a missing gateway endpoint, by itself where nothing can break
#   remove.tf       deletes a NAT gateway that nobody uses, when a person says so
#   runbooks.tf     what starts those, and what says so when one fails
#   endpoints.tf    gateway endpoints, only where the caller asks for them
#   budgets.tf      usage budgets, off by default; modules/usage-budgets for GovCloud
#
# The one thing it changes by itself is a route table with nothing behind it, which
# gets its free endpoint. handle_new_subnets = false turns that off. It never
# changes a NAT gateway, a load balancer or an attachment.

data "aws_partition" "current" {}

data "aws_region" "current" {}

data "aws_caller_identity" "current" {}

locals {
  partition      = data.aws_partition.current.partition
  region         = data.aws_region.current.region
  account_id     = data.aws_caller_identity.current.account_id
  fire_is_louder = var.fire_topic_arn != null && var.fire_topic_arn != var.sns_topic_arn

  topic_arn = var.create_sns_topic ? aws_sns_topic.this[0].arn : var.sns_topic_arn

  fire_topic_arn = coalesce(var.fire_topic_arn, local.topic_arn)

  # One tag finds everything this makes, for the day the code is gone.
  tags = merge(var.tags, { NatWatch = var.name })

  # Whoever reads an alert did not install this, and whoever did may be gone.
  introduction = "This comes from ${var.name}, a cost alarm in AWS account ${local.account_id}, ${local.region}. The code that installed it is in ${var.managed_in}. Change its limits or turn it off there."
}

check "somebody_is_listening" {
  assert {
    condition     = !(var.create_sns_topic && length(var.emails) == 1)
    error_message = "Only one address gets these alerts, and it stops being read when its owner leaves. Add a team address to emails."
  }
}

check "fire_interrupts_somebody" {
  assert {
    condition     = length(var.nat_gateways) == 0 || local.fire_is_louder
    error_message = "The fire alarms go to the same place as the smoke alarms, where they are one more email. Set fire_topic_arn to a topic that pages somebody."
  }
}

# ---------------------------------------------------------------------------
# Topic
#
# Not encrypted with a KMS key. CloudWatch alarms and AWS Budgets cannot publish
# through the AWS managed key, and a customer managed key belongs to the caller:
# pass a topic of your own to use one.
# ---------------------------------------------------------------------------

resource "aws_sns_topic" "this" {
  count = var.create_sns_topic ? 1 : 0

  name = var.name
  tags = local.tags
}

resource "aws_sns_topic_policy" "this" {
  count = var.create_sns_topic ? 1 : 0

  arn = aws_sns_topic.this[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid       = "AccountOwns"
        Effect    = "Allow"
        Principal = { AWS = "arn:${local.partition}:iam::${local.account_id}:root" }
        Action    = ["sns:Publish", "sns:Subscribe", "sns:GetTopicAttributes", "sns:SetTopicAttributes"]
        Resource  = aws_sns_topic.this[0].arn
      },
      {
        Sid    = "AlarmsAndBudgetsPublish"
        Effect = "Allow"
        # Budgets only when there is one. SNS refuses a policy that names a service
        # principal the partition does not have, and GovCloud has no AWS Budgets.
        Principal = {
          Service = concat(
            ["cloudwatch.amazonaws.com"],
            local.has_budgets ? ["budgets.amazonaws.com"] : [],
          )
        }
        Action    = ["sns:Publish"]
        Resource  = aws_sns_topic.this[0].arn
        Condition = { StringEquals = { "aws:SourceAccount" = local.account_id } }
      },
      ], local.has_runbooks ? [
      {
        Sid       = "AFailedRunbookSaysSo"
        Effect    = "Allow"
        Principal = { Service = "events.amazonaws.com" }
        Action    = ["sns:Publish"]
        Resource  = aws_sns_topic.this[0].arn
        Condition = { ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.runbook_failed[0].arn } }
      },
    ] : [])
  })
}

resource "aws_sns_topic_subscription" "email" {
  for_each = var.create_sns_topic ? toset(var.emails) : toset([])

  topic_arn = aws_sns_topic.this[0].arn
  protocol  = "email"
  endpoint  = each.value
}

# ---------------------------------------------------------------------------
# NAT gateway alarms
#
# AWS bills NatGateway-Bytes for every byte the gateway processes, in both
# directions. Two metrics add up to it: BytesInFromSource (what your
# subnets send) and BytesInFromDestination (what comes back). Compared with the
# bill in two accounts:
#
#   BytesInFromSource  BytesInFromDestination  sum       billed
#   7.7 GB             21.3 GB                 29.0 GB   29.0 GB
#   6.9 GB             10.4 GB                 17.3 GB   17.3 GB
#
# The usual advice is one alarm on BytesOutToDestination. That counts uploads
# only, so in those two accounts it saw 27% and 40% of the bill. Pulling images
# and reading from S3 are downloads, and it misses them.
# ---------------------------------------------------------------------------

locals {
  # One pair of metrics for each place the gateway reports from. A zonal gateway
  # reports under NatGatewayId alone. A regional gateway reports only under
  # NatGatewayId and AvailabilityZone together, so an alarm without the zone
  # would have no data and would never fire.
  nat_metrics = {
    for name, nat in var.nat_gateways : name => [
      for pair in setproduct(
        length(nat.availability_zones) > 0 ? nat.availability_zones : [null],
        ["BytesInFromSource", "BytesInFromDestination"],
        ) : {
        metric     = pair[1]
        dimensions = merge({ NatGatewayId = nat.id }, pair[0] == null ? {} : { AvailabilityZone = pair[0] })
      }
    ]
  }

  nat_limits = {
    for name, nat in var.nat_gateways : name => {
      smoke = coalesce(nat.gb_per_hour, var.nat_gb_per_hour)
      fire  = coalesce(nat.fire_gb_per_hour, 10 * coalesce(nat.gb_per_hour, var.nat_gb_per_hour))
    }
  }

  nat_alarms = merge([
    for name, nat in var.nat_gateways : {
      for level in ["smoke", "fire"] : "${name}-${level}" => {
        alarm_name = "${var.name}-${name}-${level}"
        gateway    = name
        level      = level
        limit      = local.nat_limits[name][level]
      }
    }
  ]...)
}

# A forgotten drill is worse than no alarm: everybody learns to ignore it.
check "fire_drill_is_over" {
  assert {
    condition     = !var.fire_drill
    error_message = "fire_drill is on, so every NAT gateway alarm goes off whatever the traffic. Set it to false and apply again to go back to the real limits."
  }
}

resource "aws_cloudwatch_metric_alarm" "nat" {
  for_each = local.nat_alarms

  alarm_name          = each.value.alarm_name
  alarm_description   = "${var.fire_drill ? "FIRE DRILL, nothing is wrong. " : ""}${var.nat_gateways[each.value.gateway].id} processed more than ${each.value.limit} GB in an hour, upload and download together. ${local.investigates ? "Who is behind it follows in about 20 minutes. " : "Look for S3 or DynamoDB traffic that has no gateway endpoint, and for image pulls. "}${local.introduction}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1

  # An idle gateway reports 0, so a drill needs a limit below 0. Everything else
  # is real: the gateway, the metrics, the topic and whoever reads it.
  threshold = var.fire_drill ? -1 : each.value.limit

  # A deleted or parked gateway reports nothing. That must not page anyone. In a
  # drill it means that a wrong gateway id stays silent, which is how you find it.
  treat_missing_data = "notBreaching"

  metric_query {
    id          = "gb"
    label       = "GB processed in an hour"
    expression  = "SUM(METRICS()) / 1073741824"
    return_data = true
  }

  dynamic "metric_query" {
    for_each = local.nat_metrics[each.value.gateway]
    content {
      id = "m${metric_query.key}"

      metric {
        namespace   = "AWS/NATGateway"
        metric_name = metric_query.value.metric
        dimensions  = metric_query.value.dimensions
        period      = 3600
        stat        = "Sum"
      }
    }
  }

  alarm_actions = [each.value.level == "fire" ? local.fire_topic_arn : local.topic_arn]
  ok_actions    = [each.value.level == "fire" ? local.fire_topic_arn : local.topic_arn]
  tags          = local.tags

  # An alarm sends its event once. Whoever finds out the name has to be there first.
  depends_on = [aws_cloudwatch_event_target.investigate]
}
