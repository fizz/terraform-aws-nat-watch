# ---------------------------------------------------------------------------
# What the runbooks share
#
# Nothing here runs on compute you have to look after. EventBridge starts an SSM
# Automation runbook, aws:executeScript runs the Python in runbooks/, and every
# run keeps its output for 30 days.
# ---------------------------------------------------------------------------

locals {
  automation_arn = "arn:${local.partition}:ssm:${local.region}:${local.account_id}"
  has_runbooks   = var.create_checker || local.investigates
  runbook_roles  = concat(aws_iam_role.checker[*].arn, aws_iam_role.investigate[*].arn)
  runbook_names  = concat(aws_ssm_document.checker[*].name, aws_ssm_document.changes[*].name, aws_ssm_document.investigate[*].name, aws_ssm_document.add_endpoint[*].name, aws_ssm_document.remove_nat[*].name)
}

resource "aws_iam_role" "start" {
  count = local.has_runbooks ? 1 : 0

  name_prefix = "${var.name}-start-"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = local.account_id } }
    }]
  })
  tags = local.tags
}

resource "aws_iam_role_policy" "start" {
  count = local.has_runbooks ? 1 : 0

  name = "start"
  role = aws_iam_role.start[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Scoped to the document this fails at runtime. PassRole is the real limit.
        Effect   = "Allow"
        Action   = "ssm:StartAutomationExecution"
        Resource = "${local.automation_arn}:*"
      },
      {
        Effect   = "Allow"
        Action   = "iam:PassRole"
        Resource = local.runbook_roles
      },
    ]
  })
}

# A runbook that breaks sends no report, and no report reads as good news.
resource "aws_cloudwatch_event_rule" "runbook_failed" {
  count = local.has_runbooks ? 1 : 0

  name        = "${var.name}-runbook-failed"
  description = "A runbook of ${var.name} failed."
  event_pattern = jsonencode({
    source        = ["aws.ssm"]
    "detail-type" = ["EC2 Automation Execution Status-change Notification"]
    detail = {
      Definition = local.runbook_names
      Status     = ["Failed", "TimedOut"]
    }
  })
  tags = local.tags
}

resource "aws_cloudwatch_event_target" "runbook_failed" {
  count = local.has_runbooks ? 1 : 0

  rule = aws_cloudwatch_event_rule.runbook_failed[0].name
  arn  = local.topic_arn

  input_transformer {
    input_paths    = { runbook = "$.detail.Definition", run = "$.detail.ExecutionId", status = "$.detail.Status" }
    input_template = "\"The runbook <runbook> ended as <status>, run <run>. Until it works again, no news from ${var.name} is not good news. ${local.introduction}\""
  }
}
