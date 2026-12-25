# ---------------------------------------------------------------------------
# The fix for a NAT gateway that nobody uses
#
# Only a person starts this one. runbooks/check_unused.py looks once more, up to
# now, and stops at the first byte. The rest is plain API calls, so whoever is
# about to press Execute can read every step in the console.
# ---------------------------------------------------------------------------

locals {
  removes = var.create_checker && var.offer_nat_removal

  # The runbooks a finding can offer. The report shows no button for one that is not here.
  press = merge(
    { for name in aws_ssm_document.add_endpoint[*].name : "add-endpoint" => name },
    { for name in aws_ssm_document.remove_nat[*].name : "remove-nat" => name },
  )
}

resource "aws_ssm_document" "remove_nat" {
  count = local.removes ? 1 : 0

  name            = "${var.name}-remove-nat"
  document_type   = "Automation"
  document_format = "JSON"
  tags            = local.tags

  content = jsonencode({
    schemaVersion = "0.3"
    description   = "Deletes a NAT gateway that had no traffic for ${var.idle_days} days, and releases its public address. It looks once more first, and stops if anything went through. A released address does not come back. ${local.introduction}"
    assumeRole    = "{{ AutomationAssumeRole }}"
    parameters = {
      AutomationAssumeRole = { type = "String", default = aws_iam_role.remove_nat[0].arn }
      NatGatewayId         = { type = "String", allowedPattern = "^nat-[0-9a-f]+$", description = "The NAT gateway to delete." }
      ReleaseAddresses = {
        type          = "String"
        default       = "true"
        allowedValues = ["true", "false"]
        description   = "true: give its public address back to AWS. false: keep it, and keep paying for it."
      }
    }
    mainSteps = [
      {
        name           = "LookFirst"
        action         = "aws:executeScript"
        timeoutSeconds = 120
        inputs = {
          Runtime = "python3.12"
          Handler = "handler"
          Script  = file("${path.module}/runbooks/check_unused.py")
          InputPayload = {
            NatGatewayId     = "{{ NatGatewayId }}"
            ReleaseAddresses = "{{ ReleaseAddresses }}"
            IdleDays         = tostring(var.idle_days)
            PricePerHour     = tostring(var.prices.nat_gateway_hour)
            Introduction     = local.introduction
          }
        }
        outputs = [
          { Name = "Addresses", Selector = "$.Payload.Addresses", Type = "StringList" },
          { Name = "HasAddresses", Selector = "$.Payload.HasAddresses", Type = "String" },
          { Name = "Subject", Selector = "$.Payload.Subject", Type = "String" },
          { Name = "Message", Selector = "$.Payload.Message", Type = "String" },
        ]
      },
      {
        name   = "Delete"
        action = "aws:executeAwsApi"
        inputs = { Service = "ec2", Api = "DeleteNatGateway", NatGatewayId = "{{ NatGatewayId }}" }
      },
      {
        # Its address is only free to release after this.
        name           = "WaitUntilGone"
        action         = "aws:waitForAwsResourceProperty"
        timeoutSeconds = 900
        inputs = {
          Service          = "ec2"
          Api              = "DescribeNatGateways"
          NatGatewayIds    = ["{{ NatGatewayId }}"]
          PropertySelector = "$.NatGateways[0].State"
          DesiredValues    = ["deleted"]
        }
      },
      {
        name   = "HasAddresses"
        action = "aws:branch"
        inputs = {
          Choices = [{ NextStep = "Release", Variable = "{{ LookFirst.HasAddresses }}", StringEquals = "true" }]
          Default = "SayIt"
        }
      },
      {
        name   = "Release"
        action = "aws:loop"
        inputs = {
          Iterators = "{{ LookFirst.Addresses }}"
          Steps = [{
            name   = "ReleaseOne"
            action = "aws:executeAwsApi"
            inputs = { Service = "ec2", Api = "ReleaseAddress", AllocationId = "{{ Release.CurrentIteratorValue }}" }
          }]
        }
      },
      {
        name   = "SayIt"
        action = "aws:executeAwsApi"
        isEnd  = true
        inputs = {
          Service  = "sns"
          Api      = "Publish"
          TopicArn = local.topic_arn
          Subject  = "{{ LookFirst.Subject }}"
          Message  = "{{ LookFirst.Message }}"
        }
      },
    ]
  })

  depends_on = [aws_iam_role_policy.remove_nat]
}

resource "aws_iam_role" "remove_nat" {
  count = local.removes ? 1 : 0

  name_prefix = "${var.name}-remove-"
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

resource "aws_iam_role_policy" "remove_nat" {
  count = local.removes ? 1 : 0

  name = "remove-nat"
  role = aws_iam_role.remove_nat[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Sid    = "LookFirst"
          Effect = "Allow"
          Action = [
            "cloudwatch:GetMetricData",
            "ec2:DescribeNatGateways",
            "ec2:DescribeRouteTables",
            "ec2:DescribeSubnets",
          ]
          Resource = "*"
        },
        {
          Sid      = "DeleteIt"
          Effect   = "Allow"
          Action   = ["ec2:DeleteNatGateway"]
          Resource = "arn:${local.partition}:ec2:${local.region}:${local.account_id}:natgateway/*"
        },
        {
          Sid      = "ReleaseItsAddress"
          Effect   = "Allow"
          Action   = ["ec2:ReleaseAddress"]
          Resource = "arn:${local.partition}:ec2:${local.region}:${local.account_id}:elastic-ip/*"
        },
        {
          Sid      = "SayIt"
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
    )
  })
}
