# ---------------------------------------------------------------------------
# Who is behind it
#
# An alarm knows how much, and nobody can act on that. So when one goes off:
#
#   EventBridge rule -> SSM Automation runbook
#     1. Wait       two minutes, so the fire alarm can go off too
#     2. Look       still on? Then turn on a flow log (runbooks/record.py)
#     3. Record     15 minutes
#     4. NameIt     read it, delete it, send the name, the cost and what to do,
#                   and start the next check (runbooks/investigate.py)
#
# It costs nothing while the alarms are quiet.
# ---------------------------------------------------------------------------

locals {
  investigates       = var.create_investigator && length(var.nat_gateways) > 0
  investigate_topics = { smoke = local.topic_arn, fire = local.fire_topic_arn }

  # Nobody waits a day to see if the second check works.
  again_seconds = {
    smoke = var.fire_drill ? 900 : var.check_again_hours.smoke * 3600
    fire  = var.fire_drill ? 900 : var.check_again_hours.fire * 3600
  }

  # Every step that can fail while the recording runs goes through StopRecording.
  stop_recording = { onFailure = "step:StopRecording", onCancel = "step:StopRecording" }
}

# Who talks to whom, so it is gone after a day.
resource "aws_cloudwatch_log_group" "recordings" {
  count = local.investigates ? 1 : 0

  name              = "/${var.name}/recordings"
  retention_in_days = 1
  tags              = local.tags
}

resource "aws_ssm_document" "investigate" {
  count = local.investigates ? 1 : 0

  name            = "${var.name}-investigate"
  document_type   = "Automation"
  document_format = "JSON"
  tags            = local.tags

  content = jsonencode({
    schemaVersion = "0.3"
    description   = "Finds out who is behind an alarm of ${var.name}: records the NAT gateway's traffic for 15 minutes, deletes the recording and sends the name. ${local.introduction}"
    assumeRole    = "{{ AutomationAssumeRole }}"
    parameters = {
      AutomationAssumeRole = { type = "String", default = aws_iam_role.investigate[0].arn }
      Alarm                = { type = "String", description = "The alarm that went off." }
      Since                = { type = "String", description = "When it went off." }
      Wait                 = { type = "String", description = "How long to sleep first, such as PT120S." }
      Again                = { type = "String", description = "How long until the next check, such as PT14400S." }
      Last                 = { type = "String", default = "nobody", description = "Who it was the last time." }
      TopicArn             = { type = "String", description = "Where to send the name." }
      DocumentVersion      = { type = "String", description = "The version to run next time." }
    }
    mainSteps = [
      {
        name   = "Wait"
        action = "aws:sleep"
        inputs = { Duration = "{{ Wait }}" }
      },
      {
        name           = "Look"
        action         = "aws:executeScript"
        timeoutSeconds = 120
        inputs = {
          Runtime = "python3.12"
          Handler = "handler"
          Script  = file("${path.module}/runbooks/record.py")
          InputPayload = {
            Alarm           = "{{ Alarm }}"
            Since           = "{{ Since }}"
            LogGroup        = aws_cloudwatch_log_group.recordings[0].name
            Name            = var.name
            RecorderRoleArn = aws_iam_role.recorder[0].arn
            TagsJson        = jsonencode(var.tags)
          }
        }
        outputs = [
          for name in ["State", "FlowLogId", "Problem", "Recorded", "Own", "RecordingSince"] :
          { Name = name, Selector = "$.Payload.${name}", Type = "String" }
        ]
      },
      {
        name   = "IsItOn"
        action = "aws:branch"
        inputs = {
          Choices = [{ NextStep = "Record", Variable = "{{ Look.State }}", StringEquals = "burning" }]
          Default = "NameIt"
        }
      },
      merge(local.stop_recording, {
        name   = "Record"
        action = "aws:sleep"
        inputs = { Duration = "PT15M" }
      }),
      merge(local.stop_recording, {
        name           = "NameIt"
        action         = "aws:executeScript"
        timeoutSeconds = 300
        isEnd          = true
        inputs = {
          Runtime = "python3.12"
          Handler = "handler"
          Script  = file("${path.module}/runbooks/investigate.py")
          InputPayload = {
            Alarm           = "{{ Alarm }}"
            Since           = "{{ Since }}"
            Again           = "{{ Again }}"
            Last            = "{{ Last }}"
            TopicArn        = "{{ TopicArn }}"
            DocumentName    = "${var.name}-investigate"
            DocumentVersion = "{{ DocumentVersion }}"
            State           = "{{ Look.State }}"
            FlowLogId       = "{{ Look.FlowLogId }}"
            Problem         = "{{ Look.Problem }}"
            Recorded        = "{{ Look.Recorded }}"
            Own             = "{{ Look.Own }}"
            RecordingSince  = "{{ Look.RecordingSince }}"
            LogGroup        = aws_cloudwatch_log_group.recordings[0].name
            FixDocument     = var.create_checker ? aws_ssm_document.add_endpoint[0].name : "none"
            Introduction    = local.introduction
            PricePerGb      = tostring(var.prices.nat_gateway_gb)
            NatHourPrice    = tostring(var.prices.nat_gateway_hour)
            CrossZonePrice  = tostring(var.prices.cross_az_gb)
            Drill           = tostring(var.fire_drill)
          }
        }
      }),
      {
        name   = "StopRecording"
        action = "aws:executeAwsApi"
        isEnd  = true
        inputs = {
          Service    = "ec2"
          Api        = "DeleteFlowLogs"
          FlowLogIds = ["{{ Look.FlowLogId }}"]
        }
      },
    ]
  })

  depends_on = [aws_iam_role_policy.investigate, aws_iam_role_policy.recorder]
}

resource "aws_iam_role" "investigate" {
  count = local.investigates ? 1 : 0

  name_prefix = "${var.name}-who-"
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

resource "aws_iam_role_policy" "investigate" {
  count = local.investigates ? 1 : 0

  name = "investigate"
  role = aws_iam_role.investigate[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Sid    = "LookAround"
          Effect = "Allow"
          Action = [
            "cloudwatch:DescribeAlarms",
            "cloudwatch:GetMetricData",
            "ec2:DescribeFlowLogs",
            "ec2:DescribeInstances",
            "ec2:DescribeNatGateways",
            "ec2:DescribeNetworkInterfaces",
            "ec2:DescribePrefixLists",
            "ec2:DescribeRouteTables",
            "ec2:DescribeSubnets",
            "ec2:DescribeVpcEndpoints",
          ]
          Resource = "*"
        },
        {
          Sid    = "Record"
          Effect = "Allow"
          Action = ["ec2:CreateFlowLogs"]
          Resource = [
            for kind in ["natgateway", "network-interface", "vpc-flow-log"] :
            "arn:${local.partition}:ec2:${local.region}:${local.account_id}:${kind}/*"
          ]
        },
        {
          Sid       = "TagTheRecording"
          Effect    = "Allow"
          Action    = ["ec2:CreateTags"]
          Resource  = "arn:${local.partition}:ec2:${local.region}:${local.account_id}:vpc-flow-log/*"
          Condition = { StringEquals = { "ec2:CreateAction" = "CreateFlowLogs" } }
        },
        {
          Sid       = "DeleteItsOwnRecordings"
          Effect    = "Allow"
          Action    = ["ec2:DeleteFlowLogs"]
          Resource  = "arn:${local.partition}:ec2:${local.region}:${local.account_id}:vpc-flow-log/*"
          Condition = { StringEquals = { "aws:ResourceTag/NatWatch" = var.name } }
        },
        {
          # Flow logs need these two on everything.
          Sid      = "DeliverTheRecording"
          Effect   = "Allow"
          Action   = ["logs:CreateLogDelivery", "logs:DeleteLogDelivery"]
          Resource = "*"
        },
        {
          Sid      = "ReadTheRecording"
          Effect   = "Allow"
          Action   = ["logs:StartQuery"]
          Resource = [aws_cloudwatch_log_group.recordings[0].arn, "${aws_cloudwatch_log_group.recordings[0].arn}:*"]
        },
        {
          Sid      = "ReadTheAnswer"
          Effect   = "Allow"
          Action   = ["logs:GetQueryResults"]
          Resource = "*"
        },
        {
          Sid      = "SayWhoItIs"
          Effect   = "Allow"
          Action   = ["sns:Publish"]
          Resource = distinct(values(local.investigate_topics))
        },
        {
          # Scoped to the document this fails at runtime. PassRole is the real limit.
          Sid      = "CheckAgain"
          Effect   = "Allow"
          Action   = ["ssm:StartAutomationExecution"]
          Resource = "${local.automation_arn}:*"
        },
        {
          Sid      = "AsItselfAndTheRecorder"
          Effect   = "Allow"
          Action   = ["iam:PassRole"]
          Resource = [aws_iam_role.investigate[0].arn, aws_iam_role.recorder[0].arn]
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
    )
  })
}

# ---- what AWS writes the recording with -------------------------------------

resource "aws_iam_role" "recorder" {
  count = local.investigates ? 1 : 0

  name_prefix = "${var.name}-recorder-"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "vpc-flow-logs.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = local.account_id } }
    }]
  })
  tags = local.tags
}

resource "aws_iam_role_policy" "recorder" {
  count = local.investigates ? 1 : 0

  name = "record"
  role = aws_iam_role.recorder[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:DescribeLogStreams", "logs:PutLogEvents"]
        Resource = [aws_cloudwatch_log_group.recordings[0].arn, "${aws_cloudwatch_log_group.recordings[0].arn}:*"]
      },
      {
        Effect   = "Allow"
        Action   = ["logs:DescribeLogGroups"]
        Resource = "*"
      },
    ]
  })
}

# ---- one rule for each level ----------------------------------------------

resource "aws_cloudwatch_event_rule" "investigate" {
  for_each = local.investigates ? local.again_seconds : {}

  name        = "${var.name}-investigate-${each.key}"
  description = "Finds out who is behind a ${each.key} alarm of ${var.name} when it goes off."
  event_pattern = jsonencode({
    source        = ["aws.cloudwatch"]
    "detail-type" = ["CloudWatch Alarm State Change"]
    detail = {
      alarmName = [for alarm in local.nat_alarms : alarm.alarm_name if alarm.level == each.key]
      state     = { value = ["ALARM"] }
    }
  })
  tags = local.tags
}

resource "aws_cloudwatch_event_target" "investigate" {
  for_each = aws_cloudwatch_event_rule.investigate

  rule     = each.value.name
  arn      = "${local.automation_arn}:automation-definition/${aws_ssm_document.investigate[0].name}:${aws_ssm_document.investigate[0].latest_version}"
  role_arn = aws_iam_role.start[0].arn

  input_transformer {
    input_paths = { alarm = "$.detail.alarmName", since = "$.time" }
    input_template = join("", [
      "{\"Alarm\": [<alarm>], \"Since\": [<since>], \"Wait\": [\"PT120S\"], ",
      "\"Again\": [\"PT${local.again_seconds[each.key]}S\"], ",
      "\"TopicArn\": [\"${local.investigate_topics[each.key]}\"], ",
      "\"DocumentVersion\": [\"${aws_ssm_document.investigate[0].latest_version}\"]}",
    ])
  }
}
