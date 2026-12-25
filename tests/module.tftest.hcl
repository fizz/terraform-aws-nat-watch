# Mocked provider: no credentials, no AWS calls. "apply" here only fills in the
# computed values that the assertions on policies need.

mock_provider "aws" {
  mock_data "aws_partition" {
    defaults = {
      partition = "aws"
    }
  }

  mock_data "aws_region" {
    defaults = {
      region = "us-east-1"
    }
  }

  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
    }
  }

  mock_resource "aws_sns_topic" {
    defaults = {
      arn = "arn:aws:sns:us-east-1:123456789012:nat-watch"
    }
  }

  mock_resource "aws_sqs_queue" {
    defaults = {
      arn = "arn:aws:sqs:us-east-1:123456789012:nat-watch-changes.fifo"
      url = "https://sqs.us-east-1.amazonaws.com/123456789012/nat-watch-changes.fifo"
    }
  }

  mock_resource "aws_dynamodb_table" {
    defaults = {
      arn = "arn:aws:dynamodb:us-east-1:123456789012:table/nat-watch"
    }
  }

  mock_resource "aws_cloudwatch_log_group" {
    defaults = {
      arn = "arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/nat-watch"
    }
  }

  mock_resource "aws_lambda_function" {
    defaults = {
      arn = "arn:aws:lambda:us-east-1:123456789012:function:nat-watch"
    }
  }

  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::123456789012:role/nat-watch"
    }
  }

  mock_resource "aws_cloudwatch_event_rule" {
    defaults = {
      arn = "arn:aws:events:us-east-1:123456789012:rule/nat-watch"
    }
  }
}

# ---- defaults ---------------------------------------------------------------

run "defaults_deploy_the_checker_and_nothing_on_the_network" {
  command = apply

  assert {
    condition     = length(aws_vpc_endpoint.gateway) == 0
    error_message = "A gateway endpoint is created only when the caller asks for one."
  }

  assert {
    condition     = length(aws_budgets_budget.usage) == 0 && length(aws_cloudwatch_metric_alarm.nat) == 0
    error_message = "Budgets are off and there is no NAT gateway to alarm on until the caller names one."
  }

  assert {
    condition     = aws_lambda_function.checker[0].runtime == "python3.14" && one(aws_lambda_function.checker[0].architectures) == "arm64"
    error_message = "The checker runs on a current Python on arm64."
  }

  assert {
    condition     = aws_lambda_function.checker[0].handler == "nat_watch.lambda_handler"
    error_message = "The handler is in the one file."
  }

  assert {
    condition     = length(aws_sns_topic.this) == 1 && output.sns_topic_arn == "arn:aws:sns:us-east-1:123456789012:nat-watch"
    error_message = "With no topic given, the module creates one."
  }

  assert {
    condition     = jsondecode(output.config_json).services == ["s3", "dynamodb"]
    error_message = "S3 and DynamoDB are the default services."
  }
}

# ---- least privilege ----------------------------------------------------------

run "the_role_can_change_only_its_own_things" {
  command = apply

  variables {
    lambda_allowed_az_ids = { vpc-0aaa = ["use1-az1"] }
  }

  assert {
    condition = toset(flatten([
      for statement in jsondecode(aws_iam_role_policy.checker[0].policy).Statement : statement.Action
      if statement.Resource == "*" && !contains(keys(statement), "Condition")
      ])) == toset([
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
      "lambda:ListFunctions",
    ])
    error_message = "Everything granted on every resource is a read."
  }

  assert {
    condition = [
      for statement in jsondecode(aws_iam_role_policy.checker[0].policy).Statement :
      "${join(",", statement.Action)} ${statement.Condition.StringEquals["cloudwatch:namespace"]}"
      if contains(keys(statement), "Condition")
    ] == ["cloudwatch:PutMetricData NatWatch"]
    error_message = "The checker publishes metrics to its own namespace only."
  }

  assert {
    condition = toset([
      for statement in jsondecode(aws_iam_role_policy.checker[0].policy).Statement : statement.Resource
      if statement.Resource != "*"
      ]) == toset([
      "arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/nat-watch:*",
      "arn:aws:dynamodb:us-east-1:123456789012:table/nat-watch",
      "arn:aws:sns:us-east-1:123456789012:nat-watch",
      "arn:aws:sqs:us-east-1:123456789012:nat-watch-changes.fifo",
    ])
    error_message = "The rest is its own log group, table, topic and queue."
  }
}

run "functions_are_readable_only_when_their_zones_are_checked" {
  command = apply

  assert {
    condition     = !strcontains(aws_iam_role_policy.checker[0].policy, "lambda:ListFunctions")
    error_message = "Without lambda_allowed_az_ids the checker never lists functions."
  }
}

# ---- triggers ---------------------------------------------------------------

run "changes_go_through_a_queue_that_collapses_a_burst" {
  command = apply

  assert {
    condition     = aws_sqs_queue.changes[0].fifo_queue && aws_sqs_queue.changes[0].content_based_deduplication
    error_message = "Identical messages in five minutes must become one."
  }

  assert {
    condition     = aws_sqs_queue.changes[0].delay_seconds > 300
    error_message = "The check must run after the five-minute window, or it misses the changes the queue dropped."
  }

  assert {
    condition     = aws_sqs_queue.changes[0].visibility_timeout_seconds >= aws_lambda_function.checker[0].timeout
    error_message = "A message must stay hidden for as long as the function can run."
  }

  assert {
    condition = alltrue([
      for name in [
        "CreateSubnet", "CreateRouteTable", "AssociateRouteTable", "ReplaceRouteTableAssociation",
        "CreateRoute", "ReplaceRoute", "DeleteVpcEndpoints", "ModifyVpcEndpoint", "CreateNatGateway",
      ] : contains(jsondecode(aws_cloudwatch_event_rule.changes[0].event_pattern).detail.eventName, name)
    ])
    error_message = "Every call that can create the problem starts a check."
  }

  assert {
    condition     = aws_cloudwatch_event_target.changes[0].input == jsonencode({ check = "all" })
    error_message = "The message must be the same every time, or the queue cannot drop repeats."
  }
}

run "events_can_be_turned_off" {
  command = apply

  variables {
    check_on_change = false
  }

  assert {
    condition     = length(aws_sqs_queue.changes) == 0 && length(aws_cloudwatch_event_rule.changes) == 0
    error_message = "Without events there is no queue."
  }

  assert {
    condition     = length(aws_cloudwatch_event_rule.daily) == 1 && !strcontains(aws_iam_role_policy.checker[0].policy, "sqs:")
    error_message = "The daily check stays, and the role loses its queue access."
  }
}

run "checker_can_be_turned_off" {
  command = apply

  variables {
    create_checker = false
  }

  assert {
    condition     = length(aws_lambda_function.checker) == 0 && length(aws_iam_role.checker) == 0 && length(aws_dynamodb_table.state) == 0
    error_message = "Alarms only: nothing of the checker is left."
  }

  assert {
    condition     = output.function_name == null
    error_message = "There is no function to name."
  }
}

# ---- NAT alarms -------------------------------------------------------------

run "alarm_adds_both_directions" {
  command = apply

  variables {
    nat_gateways = {
      main = { id = "nat-0123456789abcdef0" }
    }
  }

  assert {
    condition = toset(flatten([
      for query in aws_cloudwatch_metric_alarm.nat["main"].metric_query : [for metric in query.metric : metric.metric_name]
    ])) == toset(["BytesInFromSource", "BytesInFromDestination"])
    error_message = "The two metrics that add up to the bill. BytesOutToDestination alone misses downloads."
  }

  assert {
    condition = [
      for query in aws_cloudwatch_metric_alarm.nat["main"].metric_query : query.expression if query.return_data == true
    ] == ["SUM(METRICS()) / 1073741824"]
    error_message = "The alarm watches the sum, in GB."
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.nat["main"].threshold == 10
    error_message = "10 GB an hour is the default."
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.nat["main"].treat_missing_data == "notBreaching"
    error_message = "A NAT gateway with no data must not alarm."
  }
}

run "one_gateway_can_have_its_own_threshold" {
  command = plan

  variables {
    nat_gb_per_hour = 50
    nat_gateways = {
      main  = { id = "nat-0123456789abcdef0" }
      small = { id = "nat-0123456789abcdef1", gb_per_hour = 2 }
    }
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.nat["main"].threshold == 50 && aws_cloudwatch_metric_alarm.nat["small"].threshold == 2
    error_message = "The gateway's own threshold wins over the common one."
  }
}

run "regional_gateway_needs_one_pair_of_metrics_per_zone" {
  command = plan

  variables {
    nat_gateways = {
      regional = {
        id                 = "nat-0123456789abcdef0"
        availability_zones = ["us-east-1a", "us-east-1b"]
      }
    }
  }

  assert {
    condition = toset(flatten([
      for query in aws_cloudwatch_metric_alarm.nat["regional"].metric_query : [
        for metric in query.metric : "${metric.dimensions.AvailabilityZone}/${metric.metric_name}"
      ]
      ])) == toset([
      "us-east-1a/BytesInFromSource", "us-east-1a/BytesInFromDestination",
      "us-east-1b/BytesInFromSource", "us-east-1b/BytesInFromDestination",
    ])
    error_message = "A regional NAT gateway reports under NatGatewayId and AvailabilityZone together."
  }
}

run "an_alarm_takes_ten_metrics_at_most" {
  command = plan

  variables {
    nat_gateways = {
      regional = {
        id                 = "nat-0123456789abcdef0"
        availability_zones = ["us-east-1a", "us-east-1b", "us-east-1c", "us-east-1d", "us-east-1e", "us-east-1f"]
      }
    }
  }

  expect_failures = [var.nat_gateways]
}

# ---- topic --------------------------------------------------------------------

run "a_given_topic_is_used_as_is" {
  command = apply

  variables {
    create_sns_topic = false
    sns_topic_arn    = "arn:aws:sns:us-east-1:123456789012:existing"
    nat_gateways     = { main = { id = "nat-0123456789abcdef0" } }
  }

  assert {
    condition     = length(aws_sns_topic.this) == 0 && length(aws_sns_topic_policy.this) == 0
    error_message = "The module does not touch the policy of a topic it did not create."
  }

  assert {
    condition     = aws_lambda_function.checker[0].environment[0].variables.TOPIC_ARN == "arn:aws:sns:us-east-1:123456789012:existing"
    error_message = "The checker publishes to the given topic."
  }

  assert {
    condition     = one(aws_cloudwatch_metric_alarm.nat["main"].alarm_actions) == "arn:aws:sns:us-east-1:123456789012:existing"
    error_message = "So do the alarms."
  }
}

run "an_encrypted_topic_needs_its_key" {
  command = apply

  variables {
    create_sns_topic  = false
    sns_topic_arn     = "arn:aws:sns:us-east-1:123456789012:existing"
    topic_kms_key_arn = "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"
  }

  assert {
    condition = anytrue([
      for statement in jsondecode(aws_iam_role_policy.checker[0].policy).Statement :
      statement.Resource == "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"
    ])
    error_message = "Publishing to an encrypted topic needs its key."
  }
}

run "no_topic_at_all_is_refused" {
  command = plan

  variables {
    create_sns_topic = false
  }

  expect_failures = [var.sns_topic_arn]
}

run "two_topics_are_refused" {
  command = plan

  variables {
    sns_topic_arn = "arn:aws:sns:us-east-1:123456789012:existing"
  }

  expect_failures = [var.sns_topic_arn]
}

# ---- gateway endpoints ------------------------------------------------------

run "endpoints_only_where_asked" {
  command = plan

  variables {
    gateway_endpoints = {
      main = {
        vpc_id          = "vpc-0123456789abcdef0"
        route_table_ids = ["rtb-0123456789abcdef0", "rtb-0123456789abcdef1"]
        services        = ["s3", "dynamodb", "s3express"]
      }
    }
  }

  assert {
    condition = { for key, endpoint in aws_vpc_endpoint.gateway : key => endpoint.service_name } == {
      "main-s3"        = "com.amazonaws.us-east-1.s3"
      "main-dynamodb"  = "com.amazonaws.us-east-1.dynamodb"
      "main-s3express" = "com.amazonaws.us-east-1.s3express"
    }
    error_message = "One endpoint per service."
  }

  assert {
    condition     = alltrue([for endpoint in aws_vpc_endpoint.gateway : endpoint.vpc_endpoint_type == "Gateway" && length(endpoint.route_table_ids) == 2])
    error_message = "Each is a gateway endpoint on every route table given."
  }
}

run "only_services_with_a_gateway_endpoint" {
  command = plan

  variables {
    gateway_endpoints = {
      main = {
        vpc_id          = "vpc-0123456789abcdef0"
        route_table_ids = ["rtb-0123456789abcdef0"]
        services        = ["ecr.api"]
      }
    }
  }

  expect_failures = [var.gateway_endpoints]
}

# ---- budgets ------------------------------------------------------------------

run "budget_usage_types_have_no_prefix_in_us_east_1" {
  command = apply

  variables {
    usage_budgets = { nat_gateway_gb = 500, cross_az_gb = 1000 }
  }

  assert {
    condition     = output.budget_usage_types == { nat-gateway = tolist(["NatGateway-Bytes"]), cross-az = tolist(["DataTransfer-Regional-Bytes"]) }
    error_message = "us-east-1 is the one Region without a prefix."
  }

  assert {
    condition     = one([for filter in aws_budgets_budget.usage["cross-az"].cost_filter : one(filter.values) if filter.name == "UsageType"]) == "DataTransfer-Regional-Bytes"
    error_message = "The budget counts that usage type."
  }

  assert {
    condition     = alltrue([for item in aws_budgets_budget.usage : item.budget_type == "USAGE" && item.limit_unit == "GB"])
    error_message = "The budgets count GB, not dollars."
  }

  assert {
    condition     = strcontains(aws_sns_topic_policy.this[0].policy, "budgets.amazonaws.com")
    error_message = "AWS Budgets needs the topic's permission."
  }
}

run "budget_usage_types_get_the_region_prefix" {
  command = plan

  override_data {
    target = data.aws_region.current
    values = { region = "us-west-2" }
  }

  variables {
    usage_budgets = { nat_gateway_gb = 500 }
  }

  assert {
    condition     = output.budget_usage_types == { nat-gateway = tolist(["USW2-NatGateway-Bytes"]) }
    error_message = "us-west-2 bills as USW2, and only the budget that was asked for exists."
  }
}

run "budget_usage_types_can_be_given" {
  command = plan

  variables {
    usage_budgets = { nat_gateway_gb = 500, nat_gateway_usage_types = ["USE2-NatGateway-Bytes"] }
  }

  assert {
    condition     = output.budget_usage_types["nat-gateway"] == tolist(["USE2-NatGateway-Bytes"])
    error_message = "What the caller gives is used unchanged."
  }
}

run "budget_in_a_region_with_no_known_prefix" {
  command = plan

  override_data {
    target = data.aws_region.current
    values = { region = "xx-new-1" }
  }

  variables {
    usage_budgets = { nat_gateway_gb = 500 }
  }

  expect_failures = [aws_budgets_budget.usage]
}

run "budgets_are_refused_in_govcloud" {
  command = plan

  override_data {
    target = data.aws_partition.current
    values = { partition = "aws-us-gov" }
  }

  override_data {
    target = data.aws_region.current
    values = { region = "us-gov-west-1" }
  }

  variables {
    usage_budgets = { nat_gateway_gb = 500, nat_gateway_usage_types = ["UGW1-NatGateway-Bytes"] }
  }

  expect_failures = [aws_budgets_budget.usage]
}

# ---- partitions ---------------------------------------------------------------

run "govcloud_arns" {
  command = apply

  override_data {
    target = data.aws_partition.current
    values = { partition = "aws-us-gov" }
  }

  override_data {
    target = data.aws_region.current
    values = { region = "us-gov-west-1" }
  }

  assert {
    condition     = strcontains(aws_sns_topic_policy.this[0].policy, "arn:aws-us-gov:iam::123456789012:root") && !strcontains(aws_sns_topic_policy.this[0].policy, "arn:aws:iam")
    error_message = "ARNs written by the module follow the partition."
  }

  assert {
    condition     = !strcontains(aws_sns_topic_policy.this[0].policy, "budgets.amazonaws.com")
    error_message = "SNS refuses a policy that names a service principal the partition does not have."
  }
}

# ---- settings -----------------------------------------------------------------

run "settings_reach_the_checker" {
  command = plan

  variables {
    services              = ["s3"]
    idle_days             = 30
    prices                = { nat_gateway_hour = 0.05 }
    lambda_allowed_az_ids = { vpc-0aaa = ["use1-az1"] }
    ignore                = [{ rule = "nat-cross-az", resource = "nat-0aaa" }]
    notify_min_severity   = "medium"
  }

  assert {
    condition = output.config_json == jsonencode({
      services              = ["s3"]
      idle_days             = 30
      nat_hourly_price      = 0.05
      nat_gb_price          = 0.045
      cross_az_gb_price     = 0.01
      lambda_allowed_az_ids = { vpc-0aaa = ["use1-az1"] }
      ignore                = [{ rule = "nat-cross-az", resource = "nat-0aaa" }]
      notify_min_severity   = "medium"
    })
    error_message = "The packaged settings are the ones given."
  }
}

run "a_misspelled_rule_is_refused" {
  command = plan

  variables {
    ignore = [{ rule = "nat-cros-az", resource = "nat-0aaa" }]
  }

  expect_failures = [var.ignore]
}

run "an_az_name_is_refused_where_an_az_id_is_needed" {
  command = plan

  variables {
    lambda_allowed_az_ids = { vpc-0aaa = ["us-east-1a"] }
  }

  expect_failures = [var.lambda_allowed_az_ids]
}

run "an_unknown_severity_is_refused" {
  command = plan

  variables {
    notify_min_severity = "urgent"
  }

  expect_failures = [var.notify_min_severity]
}

# AWS refuses these characters only at apply, with one error for each resource.
run "a_tag_aws_would_refuse_fails_at_plan" {
  command = plan

  variables {
    tags = { Purpose = "live test, delete later" }
  }

  expect_failures = [var.tags]
}

run "the_reserved_tag_prefix_is_refused" {
  command = plan

  variables {
    tags = { "aws:owner" = "me" }
  }

  expect_failures = [var.tags]
}

run "ordinary_tags_pass" {
  command = plan

  variables {
    tags = { Owner = "ops@example.com", "team:cost" = "a/b_c = 1 + 2 - 3. ünï", Empty = "" }
  }
}
