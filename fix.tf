# ---------------------------------------------------------------------------
# The fix for a missing gateway endpoint: runbooks/add_endpoint.py
#
# The checker starts it for route tables with nothing behind them, where no
# connection can break. For the rest, a person starts it with OnlyIfEmpty false.
# ---------------------------------------------------------------------------

resource "aws_ssm_document" "add_endpoint" {
  count = var.create_checker ? 1 : 0

  name            = "${var.name}-add-endpoint"
  document_type   = "Automation"
  document_format = "JSON"
  tags            = local.tags

  content = jsonencode({
    schemaVersion = "0.3"
    description   = "Adds the free gateway endpoint that a route table is missing, so its S3 or DynamoDB traffic stops paying a NAT gateway by the GB. Open connections to that service drop once and have to retry. ${local.introduction}"
    assumeRole    = "{{ AutomationAssumeRole }}"
    parameters = {
      AutomationAssumeRole = { type = "String", default = aws_iam_role.add_endpoint[0].arn }
      VpcId                = { type = "String", description = "The VPC." }
      RouteTableIds        = { type = "StringList", description = "The route tables that need the endpoint." }
      Services             = { type = "StringList", default = var.services, description = "s3, dynamodb or s3express." }
      OnlyIfEmpty = {
        type          = "String"
        default       = "true"
        allowedValues = ["true", "false"]
        description   = "true: stop if anything runs behind those route tables. false: go ahead, and open connections drop once."
      }
    }
    mainSteps = [{
      name           = "AddTheEndpoint"
      action         = "aws:executeScript"
      timeoutSeconds = 300
      isEnd          = true
      inputs = {
        Runtime = "python3.12"
        Handler = "handler"
        Script  = file("${path.module}/runbooks/add_endpoint.py")
        InputPayload = {
          Name          = var.name
          VpcId         = "{{ VpcId }}"
          RouteTableIds = "{{ RouteTableIds }}"
          Services      = "{{ Services }}"
          OnlyIfEmpty   = "{{ OnlyIfEmpty }}"
          TopicArn      = local.topic_arn
          Introduction  = local.introduction
          PricePerGb    = tostring(var.prices.nat_gateway_gb)
          TagsJson      = jsonencode(var.tags)
        }
      }
    }]
  })

  depends_on = [aws_iam_role_policy.add_endpoint]
}

resource "aws_iam_role" "add_endpoint" {
  count = var.create_checker ? 1 : 0

  name_prefix = "${var.name}-fix-"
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

resource "aws_iam_role_policy" "add_endpoint" {
  count = var.create_checker ? 1 : 0

  name = "add-endpoint"
  role = aws_iam_role.add_endpoint[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Sid    = "LookFirst"
          Effect = "Allow"
          Action = [
            "ec2:DescribeNetworkInterfaces",
            "ec2:DescribeRouteTables",
            "ec2:DescribeSubnets",
            "ec2:DescribeVpcEndpoints",
          ]
          Resource = "*"
        },
        {
          Sid    = "AddTheEndpoint"
          Effect = "Allow"
          Action = ["ec2:CreateVpcEndpoint", "ec2:ModifyVpcEndpoint"]
          Resource = [
            for kind in ["vpc", "vpc-endpoint", "route-table"] :
            "arn:${local.partition}:ec2:${local.region}:${local.account_id}:${kind}/*"
          ]
        },
        {
          Sid       = "TagWhatItMakes"
          Effect    = "Allow"
          Action    = ["ec2:CreateTags"]
          Resource  = "arn:${local.partition}:ec2:${local.region}:${local.account_id}:vpc-endpoint/*"
          Condition = { StringEquals = { "ec2:CreateAction" = "CreateVpcEndpoint" } }
        },
        {
          Sid      = "SayWhatItDid"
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
