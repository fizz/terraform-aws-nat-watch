# The checker: lambda/nat_watch.py, run every day and after a change to the
# network. It can also be run by hand, with no Lambda at all.

locals {
  # Packaged next to the code instead of in environment variables, which stop at
  # 4 KB. An ignore list outgrows that.
  config_json = jsonencode({
    services              = var.services
    idle_days             = var.idle_days
    nat_hourly_price      = var.prices.nat_gateway_hour
    nat_gb_price          = var.prices.nat_gateway_gb
    cross_az_gb_price     = var.prices.cross_az_gb
    lambda_allowed_az_ids = var.lambda_allowed_az_ids
    ignore                = var.ignore
    notify_min_severity   = var.notify_min_severity
  })

  metric_namespace = "NatWatch"
  checks_functions = length(var.lambda_allowed_az_ids) > 0
  watches_changes  = var.create_checker && var.check_on_change

  # Calls that can create one of the findings, or remove one. RunInstances and
  # CreateNetworkInterface can too, by putting something in a subnet that was
  # empty, but they fire all day in an account that scales. The daily run covers them.
  watched_calls = concat(
    [
      # Subnets and routes
      "CreateSubnet",
      "CreateRouteTable",
      "AssociateRouteTable",
      "ReplaceRouteTableAssociation",
      "DisassociateRouteTable", # the subnet falls back to the main route table
      "CreateRoute",
      "ReplaceRoute",
      "DeleteRoute",
      # Endpoints
      "CreateVpcEndpoint", # a firewall endpoint makes appliance mode matter
      "ModifyVpcEndpoint",
      "DeleteVpcEndpoints",
      # NAT gateways
      "CreateNatGateway",
      "DeleteNatGateway",
      # Transit Gateway and Gateway Load Balancer
      "CreateTransitGatewayVpcAttachment",
      "AcceptTransitGatewayVpcAttachment",
      "ModifyTransitGatewayVpcAttachment",
      "ModifyLoadBalancerAttributes",
      # EFS
      "CreateMountTarget",
      "DeleteMountTarget",
    ],
    local.checks_functions ? ["CreateFunction20150331", "UpdateFunctionConfiguration20150331v2"] : [],
  )
}

data "archive_file" "checker" {
  count = var.create_checker ? 1 : 0

  type        = "zip"
  output_path = "${path.module}/.build/${var.name}-${substr(sha256(local.config_json), 0, 12)}.zip"

  source {
    filename = "nat_watch.py"
    content  = file("${path.module}/lambda/nat_watch.py")
  }

  source {
    filename = "config.json"
    content  = local.config_json
  }
}

resource "aws_lambda_function" "checker" {
  count = var.create_checker ? 1 : 0

  function_name    = var.name
  description      = "Reports VPC routes that cost money without breaking anything. Read-only."
  role             = aws_iam_role.checker[0].arn
  runtime          = var.lambda_runtime
  architectures    = ["arm64"]
  handler          = "nat_watch.lambda_handler"
  filename         = data.archive_file.checker[0].output_path
  source_code_hash = data.archive_file.checker[0].output_base64sha256
  memory_size      = 256
  timeout          = 300

  environment {
    variables = {
      NAME             = var.name
      STATE_TABLE      = aws_dynamodb_table.state[0].name
      TOPIC_ARN        = local.topic_arn
      METRIC_NAMESPACE = local.metric_namespace
    }
  }

  tags = var.tags

  depends_on = [aws_cloudwatch_log_group.checker, aws_iam_role_policy.checker]
}

resource "aws_cloudwatch_log_group" "checker" {
  count = var.create_checker ? 1 : 0

  name              = "/aws/lambda/${var.name}"
  retention_in_days = var.log_retention_days
  tags              = var.tags
}

# What the last run found, so that a message goes out only when that changes.
# One item, replaced on each run. A DynamoDB item holds 400 KB, about 5,000
# findings. An SSM parameter holds 4 KB, about 50, and a large account passes
# that on the first day. A bucket would hold more but needs four more resources
# to be safe. Losing the table costs one repeated message, so it has no backups.
resource "aws_dynamodb_table" "state" {
  count = var.create_checker ? 1 : 0

  name         = var.name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "Id"

  attribute {
    name = "Id"
    type = "S"
  }

  tags = var.tags
}

# ---------------------------------------------------------------------------
# Permissions
#
# Everything on "*" is a read; none of these calls supports a narrower resource.
# What the checker can write is its own log group, table, topic and namespace.
# ---------------------------------------------------------------------------

resource "aws_iam_role" "checker" {
  count = var.create_checker ? 1 : 0

  name_prefix = "${var.name}-"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = var.tags
}

resource "aws_iam_role_policy" "checker" {
  count = var.create_checker ? 1 : 0

  name = "checker"
  role = aws_iam_role.checker[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Sid    = "ReadTheNetwork"
          Effect = "Allow"
          Action = concat(
            [
              "cloudwatch:GetMetricData",
              "ec2:DescribeNatGateways",
              "ec2:DescribeNetworkInterfaces",
              "ec2:DescribeRouteTables",
              "ec2:DescribeSubnets",
              "ec2:DescribeTransitGatewayVpcAttachments",
              "ec2:DescribeVpcEndpoints",
              "elasticfilesystem:DescribeFileSystems",
              "elasticfilesystem:DescribeMountTargets",
              "elasticloadbalancing:DescribeLoadBalancerAttributes",
              "elasticloadbalancing:DescribeLoadBalancers",
            ],
            local.checks_functions ? ["lambda:ListFunctions"] : [],
          )
          Resource = "*"
        },
        {
          Sid       = "PublishItsOwnMetric"
          Effect    = "Allow"
          Action    = ["cloudwatch:PutMetricData"]
          Resource  = "*"
          Condition = { StringEquals = { "cloudwatch:namespace" = local.metric_namespace } }
        },
        {
          Sid      = "WriteItsOwnLog"
          Effect   = "Allow"
          Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
          Resource = "${aws_cloudwatch_log_group.checker[0].arn}:*"
        },
        {
          Sid      = "RememberTheLastRun"
          Effect   = "Allow"
          Action   = ["dynamodb:GetItem", "dynamodb:PutItem"]
          Resource = aws_dynamodb_table.state[0].arn
        },
        {
          Sid      = "SendTheReport"
          Effect   = "Allow"
          Action   = ["sns:Publish"]
          Resource = local.topic_arn
        },
      ],
      var.topic_kms_key_arn == null ? [] : [
        {
          Sid      = "UseTheTopicsKey"
          Effect   = "Allow"
          Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
          Resource = var.topic_kms_key_arn
        },
      ],
      local.watches_changes ? [
        {
          Sid      = "ReadChanges"
          Effect   = "Allow"
          Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
          Resource = aws_sqs_queue.changes[0].arn
        },
      ] : [],
    )
  })
}

# ---------------------------------------------------------------------------
# Every day
# ---------------------------------------------------------------------------

resource "aws_cloudwatch_event_rule" "daily" {
  count = var.create_checker ? 1 : 0

  name                = "${var.name}-daily"
  description         = "Runs the ${var.name} check on a schedule."
  schedule_expression = var.schedule_expression
  tags                = var.tags
}

resource "aws_cloudwatch_event_target" "daily" {
  count = var.create_checker ? 1 : 0

  rule = aws_cloudwatch_event_rule.daily[0].name
  arn  = aws_lambda_function.checker[0].arn
}

resource "aws_lambda_permission" "daily" {
  count = var.create_checker ? 1 : 0

  statement_id  = "daily"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.checker[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.daily[0].arn
}

# ---------------------------------------------------------------------------
# After a change
#
# One terraform apply makes dozens of these calls in a minute, and one check
# after the last of them is enough. The queue does that with no code:
#
#   - every event becomes the same message, and a FIFO queue drops repeats of a
#     message for 5 minutes after the first
#   - the queue holds a message for 6 minutes, so the check starts after the
#     5 minutes are over and sees every change whose message was dropped
#   - one message group means one check at a time
#
# So there is at most one check every 5 minutes, and never one that is too early.
# There is no dead-letter queue because the message carries nothing. If a check
# fails it is tried again, and the next daily run does the same work anyway.
# ---------------------------------------------------------------------------

resource "aws_sqs_queue" "changes" {
  count = local.watches_changes ? 1 : 0

  name                        = "${var.name}-changes.fifo"
  fifo_queue                  = true
  content_based_deduplication = true
  delay_seconds               = 360
  visibility_timeout_seconds  = 1800 # AWS advises six times the function's timeout
  message_retention_seconds   = 7200
  sqs_managed_sse_enabled     = true
  tags                        = var.tags
}

resource "aws_sqs_queue_policy" "changes" {
  count = local.watches_changes ? 1 : 0

  queue_url = aws_sqs_queue.changes[0].url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyItsOwnRuleSends"
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.changes[0].arn
      Condition = { ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.changes[0].arn } }
    }]
  })
}

resource "aws_cloudwatch_event_rule" "changes" {
  count = local.watches_changes ? 1 : 0

  name        = "${var.name}-changes"
  description = "Runs the ${var.name} check after a change to subnets, routes, endpoints or NAT gateways."
  event_pattern = jsonencode({
    source        = ["aws.ec2", "aws.elasticloadbalancing", "aws.elasticfilesystem", "aws.lambda"]
    "detail-type" = ["AWS API Call via CloudTrail"]
    detail = {
      eventName = local.watched_calls
      errorCode = [{ exists = false }] # a refused call changed nothing
    }
  })
  tags = var.tags
}

resource "aws_cloudwatch_event_target" "changes" {
  count = local.watches_changes ? 1 : 0

  rule  = aws_cloudwatch_event_rule.changes[0].name
  arn   = aws_sqs_queue.changes[0].arn
  input = jsonencode({ check = "all" }) # the same every time, so repeats can be dropped

  sqs_target {
    message_group_id = "check"
  }

  depends_on = [aws_sqs_queue_policy.changes]
}

resource "aws_lambda_event_source_mapping" "changes" {
  count = local.watches_changes ? 1 : 0

  event_source_arn = aws_sqs_queue.changes[0].arn
  function_name    = aws_lambda_function.checker[0].arn
  batch_size       = 1

  depends_on = [aws_iam_role_policy.checker]
}

# ---------------------------------------------------------------------------
# The watcher needs watching. A run that fails sends no report, and no report
# also means nothing changed.
# ---------------------------------------------------------------------------

resource "aws_cloudwatch_metric_alarm" "checker_errors" {
  count = var.create_checker ? 1 : 0

  alarm_name          = "${var.name}-checker-errors"
  alarm_description   = "The ${var.name} checker failed, so its findings are out of date. Its log is in ${aws_cloudwatch_log_group.checker[0].name}."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.checker[0].function_name }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [local.topic_arn]
  tags                = var.tags
}
