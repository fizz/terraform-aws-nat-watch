# ---------------------------------------------------------------------------
# The snooze button
#
# A CloudWatch alarm sends one message when it goes off, and then none for as
# long as it stays on. Here it rings again, with what it has cost so far:
#
#   the alarm goes off -> EventBridge rule -> SSM Automation runbook
#     1. aws:sleep
#     2. aws:executeScript (runbooks/snooze.py): if this alarm is still on, ring
#        and start the runbook again. If not, stop.
#
# It costs nothing while the alarms are quiet.
# ---------------------------------------------------------------------------

locals {
  snoozes       = var.create_snooze && length(var.nat_gateways) > 0
  snooze_topics = { smoke = local.topic_arn, fire = local.fire_topic_arn }

  # Nobody waits a day to see if the snooze works.
  snooze_seconds = {
    smoke = var.fire_drill ? 300 : var.snooze_hours.smoke * 3600
    fire  = var.fire_drill ? 300 : var.snooze_hours.fire * 3600
  }
}

resource "aws_ssm_document" "snooze" {
  count = local.snoozes ? 1 : 0

  name            = "${var.name}-snooze"
  document_type   = "Automation"
  document_format = "JSON"
  tags            = var.tags

  content = jsonencode({
    schemaVersion = "0.3"
    description   = "Rings again while an alarm of ${var.name} stays on, with what it has cost so far. ${local.introduction}"
    assumeRole    = "{{ AutomationAssumeRole }}"
    parameters = {
      AutomationAssumeRole = { type = "String", default = aws_iam_role.snooze[0].arn }
      Alarm                = { type = "String", description = "The alarm that went off." }
      Since                = { type = "String", description = "When it went off." }
      Wait                 = { type = "String", description = "How long to sleep first, such as PT24H." }
      TopicArn             = { type = "String", description = "Where to ring." }
      DocumentVersion      = { type = "String", description = "The version to run next time." }
    }
    mainSteps = [
      {
        name   = "Snooze"
        action = "aws:sleep"
        inputs = { Duration = "{{ Wait }}" }
      },
      {
        name           = "RingAgain"
        action         = "aws:executeScript"
        maxAttempts    = 3
        timeoutSeconds = 120
        isEnd          = true
        inputs = {
          Runtime = "python3.12"
          Handler = "handler"
          Script  = file("${path.module}/runbooks/snooze.py")
          InputPayload = {
            Alarm           = "{{ Alarm }}"
            Since           = "{{ Since }}"
            Wait            = "{{ Wait }}"
            TopicArn        = "{{ TopicArn }}"
            DocumentName    = "${var.name}-snooze"
            DocumentVersion = "{{ DocumentVersion }}"
            PricePerGb      = tostring(var.prices.nat_gateway_gb)
            Drill           = tostring(var.fire_drill)
          }
        }
      },
    ]
  })
}

resource "aws_iam_role" "snooze" {
  count = local.snoozes ? 1 : 0

  name_prefix = "${var.name}-snooze-"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ssm.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = local.account_id } }
    }]
  })
  tags = var.tags
}

resource "aws_iam_role_policy" "snooze" {
  count = local.snoozes ? 1 : 0

  name = "snooze"
  role = aws_iam_role.snooze[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Sid      = "LookAtTheAlarm"
          Effect   = "Allow"
          Action   = ["cloudwatch:DescribeAlarms", "cloudwatch:GetMetricData"]
          Resource = "*"
        },
        {
          Sid      = "RingAgain"
          Effect   = "Allow"
          Action   = ["sns:Publish"]
          Resource = distinct(values(local.snooze_topics))
        },
        {
          # Scoped to the document this fails at runtime. PassRole is the real limit.
          Sid      = "SnoozeAgain"
          Effect   = "Allow"
          Action   = ["ssm:StartAutomationExecution"]
          Resource = "${local.automation_arn}:*"
        },
        {
          Sid      = "AsItself"
          Effect   = "Allow"
          Action   = ["iam:PassRole"]
          Resource = aws_iam_role.snooze[0].arn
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

# ---- one rule for each level ----------------------------------------------

resource "aws_cloudwatch_event_rule" "snooze" {
  for_each = local.snoozes ? local.snooze_seconds : {}

  name        = "${var.name}-snooze-${each.key}"
  description = "Starts the snooze when a ${each.key} alarm of ${var.name} goes off."
  event_pattern = jsonencode({
    source        = ["aws.cloudwatch"]
    "detail-type" = ["CloudWatch Alarm State Change"]
    detail = {
      alarmName = [for alarm in local.nat_alarms : alarm.alarm_name if alarm.level == each.key]
      state     = { value = ["ALARM"] }
    }
  })
  tags = var.tags
}

resource "aws_cloudwatch_event_target" "snooze" {
  for_each = aws_cloudwatch_event_rule.snooze

  rule     = each.value.name
  arn      = "${local.automation_arn}:automation-definition/${aws_ssm_document.snooze[0].name}:${aws_ssm_document.snooze[0].latest_version}"
  role_arn = aws_iam_role.start[0].arn

  input_transformer {
    input_paths = { alarm = "$.detail.alarmName", since = "$.time" }
    input_template = join("", [
      "{\"Alarm\": [<alarm>], \"Since\": [<since>], ",
      "\"Wait\": [\"PT${local.snooze_seconds[each.key]}S\"], ",
      "\"TopicArn\": [\"${local.snooze_topics[each.key]}\"], ",
      "\"DocumentVersion\": [\"${aws_ssm_document.snooze[0].latest_version}\"]}",
    ])
  }
}
