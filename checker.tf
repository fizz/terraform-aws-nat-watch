# The checker: runbooks/nat_watch.py, run every day and after a change to the
# network. It can also be run by hand, with no AWS resources at all.

locals {
  # Output too, so that the same checks can be run by hand.
  config_json = jsonencode({
    services              = var.services
    idle_days             = var.idle_days
    nat_hourly_price      = var.prices.nat_gateway_hour
    nat_gb_price          = var.prices.nat_gateway_gb
    cross_az_gb_price     = var.prices.cross_az_gb
    lambda_allowed_az_ids = var.lambda_allowed_az_ids
    ignore                = var.ignore
    notify_min_severity   = var.notify_min_severity
    watched_nat_gateways  = sort(distinct([for nat in var.nat_gateways : nat.id]))
    managed_in            = var.managed_in
    makes_endpoints       = length(var.gateway_endpoints) > 0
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

resource "aws_ssm_document" "checker" {
  count = var.create_checker ? 1 : 0

  name            = var.name
  document_type   = "Automation"
  document_format = "JSON"
  tags            = local.tags

  content = jsonencode({
    schemaVersion = "0.3"
    description   = "Reports VPC routes that cost money without breaking anything. It only reads. ${local.introduction}"
    assumeRole    = "{{ AutomationAssumeRole }}"
    parameters = {
      AutomationAssumeRole = { type = "String", default = aws_iam_role.checker[0].arn }
      Wait                 = { type = "String", default = "PT1S", description = "How long to sleep first, so that a burst of changes is over." }
    }
    mainSteps = [
      {
        name   = "Settle"
        action = "aws:sleep"
        inputs = { Duration = "{{ Wait }}" }
      },
      {
        name           = "Check"
        action         = "aws:executeScript"
        timeoutSeconds = 600
        isEnd          = true
        inputs = {
          Runtime = "python3.12"
          Handler = "handler"
          Script  = file("${path.module}/runbooks/nat_watch.py")
          InputPayload = {
            Name            = var.name
            StateTable      = aws_dynamodb_table.state[0].name
            TopicArn        = local.topic_arn
            MetricNamespace = local.metric_namespace
            Introduction    = local.introduction
            FixDocument     = var.handle_new_subnets ? aws_ssm_document.add_endpoint[0].name : ""
            FixVersion      = var.handle_new_subnets ? aws_ssm_document.add_endpoint[0].latest_version : ""
            ConfigJson      = local.config_json
            PressJson       = jsonencode(local.press)
          }
        }
      },
    ]
  })

  lifecycle {
    # 64 KB for the whole runbook: the script, the settings, and under 3 KB around them.
    precondition {
      condition     = length(jsonencode(file("${path.module}/runbooks/nat_watch.py"))) + length(jsonencode(local.config_json)) + 3000 < 65536
      error_message = "The settings are too long: they share a 64 KB runbook with the script. Shorten ignore: resource \"*\" ignores a whole rule."
    }
  }

  depends_on = [aws_iam_role_policy.checker]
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

  tags = local.tags
}

# ---------------------------------------------------------------------------
# Permissions
#
# Everything on "*" is a read; none of these calls supports a narrower resource.
# What the checker can write is its own table, topic and namespace.
# ---------------------------------------------------------------------------

resource "aws_iam_role" "checker" {
  count = var.create_checker ? 1 : 0

  name_prefix = "${var.name}-"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ssm.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = local.account_id } }
    }]
  })
  tags = local.tags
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
              "tag:GetResources", # to list what to delete when it says goodbye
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
          Sid      = "RememberTheLastRun"
          Effect   = "Allow"
          Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"]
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
      [for statement in [
        {
          # Scoped to the document this fails at runtime. PassRole is the real limit.
          Sid      = "StartACheckOrAFix"
          Effect   = "Allow"
          Action   = ["ssm:StartAutomationExecution"]
          Resource = "${local.automation_arn}:*"
        },
        {
          Sid      = "AsItselfOrTheFix"
          Effect   = "Allow"
          Action   = ["iam:PassRole"]
          Resource = concat([aws_iam_role.checker[0].arn], var.handle_new_subnets ? [aws_iam_role.add_endpoint[0].arn] : [])
        },
      ] : statement if local.watches_changes || var.handle_new_subnets],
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
  tags                = local.tags
}

resource "aws_cloudwatch_event_target" "daily" {
  count = var.create_checker ? 1 : 0

  rule     = aws_cloudwatch_event_rule.daily[0].name
  arn      = "${local.automation_arn}:automation-definition/${aws_ssm_document.checker[0].name}:${aws_ssm_document.checker[0].latest_version}"
  role_arn = aws_iam_role.start[0].arn
  input    = jsonencode({ Wait = ["PT1S"] })
}

# ---------------------------------------------------------------------------
# After a change
#
# One terraform apply makes dozens of these calls in a minute, and one check
# after the last of them is enough. Each call runs runbooks/turn.py. The first
# takes the turn, with a conditional write to the table, and starts a check that
# sleeps for 5 minutes. The rest find the turn taken and stop. The check gives
# the turn back before it reads anything, so a later change starts another.
# ---------------------------------------------------------------------------

resource "aws_ssm_document" "changes" {
  count = local.watches_changes ? 1 : 0

  name            = "${var.name}-changes"
  document_type   = "Automation"
  document_format = "JSON"
  tags            = local.tags

  content = jsonencode({
    schemaVersion = "0.3"
    description   = "Starts one ${var.name} check for a burst of network changes. ${local.introduction}"
    assumeRole    = "{{ AutomationAssumeRole }}"
    parameters = {
      AutomationAssumeRole = { type = "String", default = aws_iam_role.checker[0].arn }
    }
    mainSteps = [{
      name           = "TakeATurn"
      action         = "aws:executeScript"
      timeoutSeconds = 60
      isEnd          = true
      inputs = {
        Runtime = "python3.12"
        Handler = "handler"
        Script  = file("${path.module}/runbooks/turn.py")
        InputPayload = {
          StateTable      = aws_dynamodb_table.state[0].name
          DocumentName    = aws_ssm_document.checker[0].name
          DocumentVersion = aws_ssm_document.checker[0].latest_version
          Wait            = "PT5M"
        }
      }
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
  tags = local.tags
}

resource "aws_cloudwatch_event_target" "changes" {
  count = local.watches_changes ? 1 : 0

  rule     = aws_cloudwatch_event_rule.changes[0].name
  arn      = "${local.automation_arn}:automation-definition/${aws_ssm_document.changes[0].name}:${aws_ssm_document.changes[0].latest_version}"
  role_arn = aws_iam_role.start[0].arn
  input    = jsonencode({ AutomationAssumeRole = [aws_iam_role.checker[0].arn] })
}
