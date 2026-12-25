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

  mock_resource "aws_dynamodb_table" {
    defaults = {
      arn = "arn:aws:dynamodb:us-east-1:123456789012:table/nat-watch"
    }
  }

  mock_resource "aws_ssm_document" {
    defaults = {
      latest_version = "7"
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

variables {
  managed_in     = "github.com/example/infra, folder network"
  fire_topic_arn = "arn:aws:sns:us-east-1:123456789012:loud"
}

# ---- defaults ---------------------------------------------------------------

run "defaults_deploy_the_checker_and_nothing_on_the_network" {
  command = apply

  assert {
    condition     = length(aws_vpc_endpoint.gateway) == 0
    error_message = "A gateway endpoint is created only when the caller asks for one."
  }

  assert {
    condition     = length(module.usage_budgets) == 0 && length(aws_cloudwatch_metric_alarm.nat) == 0
    error_message = "Budgets are off and there is no NAT gateway to alarm on until the caller names one."
  }

  assert {
    condition     = [for step in jsondecode(aws_ssm_document.checker[0].content).mainSteps : step.action] == ["aws:sleep", "aws:executeScript"]
    error_message = "The checker is a runbook: sleep, then the script."
  }

  assert {
    condition     = length(aws_ssm_document.checker[0].content) < 60000
    error_message = "A runbook holds 64 KB, and the settings need room in it."
  }

  assert {
    condition     = endswith(aws_cloudwatch_event_target.daily[0].arn, ":automation-definition/nat-watch:7")
    error_message = "The runbook is pinned to its version. $DEFAULT floats, like a :latest tag."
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
      "tag:GetResources",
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
      for resource in flatten([for statement in jsondecode(aws_iam_role_policy.checker[0].policy).Statement : statement.Resource]) : resource
      if resource != "*"
      ]) == toset([
      "arn:aws:dynamodb:us-east-1:123456789012:table/nat-watch",
      "arn:aws:sns:us-east-1:123456789012:nat-watch",
      "arn:aws:ssm:us-east-1:123456789012:*",
      "arn:aws:iam::123456789012:role/nat-watch",
    ])
    error_message = "The rest is its own table, topic and runbooks, and it can pass only its own role and the fix's."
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

run "a_burst_of_changes_becomes_one_check" {
  command = apply

  assert {
    condition     = strcontains(aws_ssm_document.changes[0].content, "ConditionExpression")
    error_message = "The first change takes the turn, and the rest find it taken."
  }

  assert {
    condition = (
      one(jsondecode(aws_ssm_document.changes[0].content).mainSteps).inputs.InputPayload.DocumentName == "nat-watch" &&
      one(jsondecode(aws_ssm_document.changes[0].content).mainSteps).inputs.InputPayload.DocumentVersion == "7"
    )
    error_message = "It starts the checker, pinned to its version."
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
    condition     = toset(jsondecode(aws_cloudwatch_event_rule.runbook_failed[0].event_pattern).detail.Definition) == toset(["nat-watch", "nat-watch-changes", "nat-watch-add-endpoint", "nat-watch-remove-nat"])
    error_message = "Every runbook that fails says so."
  }
}

run "events_can_be_turned_off" {
  command = apply

  variables {
    check_on_change = false
  }

  assert {
    condition     = length(aws_ssm_document.changes) == 0 && length(aws_cloudwatch_event_rule.changes) == 0
    error_message = "Without events there is nothing to take turns for."
  }

  assert {
    condition     = length(aws_cloudwatch_event_rule.daily) == 1
    error_message = "The daily check stays."
  }
}

run "a_checker_that_only_reports_cannot_start_a_runbook" {
  command = apply

  variables {
    check_on_change    = false
    handle_new_subnets = false
  }

  assert {
    condition     = !strcontains(aws_iam_role_policy.checker[0].policy, "ssm:") && !strcontains(aws_iam_role_policy.checker[0].policy, "iam:PassRole")
    error_message = "With nothing to start, the role can start nothing."
  }
}

run "checker_can_be_turned_off" {
  command = apply

  variables {
    create_checker = false
  }

  assert {
    condition     = length(aws_ssm_document.checker) == 0 && length(aws_iam_role.start) == 0 && length(aws_iam_role.checker) == 0 && length(aws_dynamodb_table.state) == 0
    error_message = "Alarms only: nothing of the checker is left."
  }

  assert {
    condition     = length(output.runbook_names) == 0
    error_message = "There is no runbook to name."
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
      for query in aws_cloudwatch_metric_alarm.nat["main-smoke"].metric_query : [for metric in query.metric : metric.metric_name]
    ])) == toset(["BytesInFromSource", "BytesInFromDestination"])
    error_message = "The two metrics that add up to the bill. BytesOutToDestination alone misses downloads."
  }

  assert {
    condition = [
      for query in aws_cloudwatch_metric_alarm.nat["main-smoke"].metric_query : query.expression if query.return_data == true
    ] == ["SUM(METRICS()) / 1073741824"]
    error_message = "The alarm watches the sum, in GB."
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.nat["main-smoke"].threshold == 10
    error_message = "10 GB an hour is the default."
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.nat["main-smoke"].treat_missing_data == "notBreaching"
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
    condition     = aws_cloudwatch_metric_alarm.nat["main-smoke"].threshold == 50 && aws_cloudwatch_metric_alarm.nat["small-smoke"].threshold == 2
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
      for query in aws_cloudwatch_metric_alarm.nat["regional-smoke"].metric_query : [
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
    condition     = jsondecode(aws_ssm_document.checker[0].content).mainSteps[1].inputs.InputPayload.TopicArn == "arn:aws:sns:us-east-1:123456789012:existing"
    error_message = "The checker publishes to the given topic."
  }

  assert {
    condition     = one(aws_cloudwatch_metric_alarm.nat["main-smoke"].alarm_actions) == "arn:aws:sns:us-east-1:123456789012:existing"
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
# The rest is in budgets.tftest.hcl.

run "usage_budgets_reach_the_topic" {
  command = apply

  variables {
    usage_budgets = { nat_gateway_gb = 500, cross_az_gb = 1000 }
  }

  assert {
    condition     = output.budget_usage_types == { nat-gateway = tolist(["NatGateway-Bytes"]), cross-az = tolist(["DataTransfer-Regional-Bytes"]) }
    error_message = "us-east-1 is the one Region without a prefix."
  }

  assert {
    condition     = strcontains(aws_sns_topic_policy.this[0].policy, "budgets.amazonaws.com")
    error_message = "AWS Budgets needs the topic's permission."
  }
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
    usage_budgets = { nat_gateway_gb = 500 }
  }

  expect_failures = [output.budget_usage_types]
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
    nat_gateways          = { one = { id = "nat-0aaa" }, two = { id = "nat-0bbb" }, again = { id = "nat-0aaa" } }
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
      watched_nat_gateways  = ["nat-0aaa", "nat-0bbb"]
      managed_in            = "github.com/example/infra, folder network"
      makes_endpoints       = false
    })
    error_message = "The settings in the runbook are the ones given."
  }
}

run "everything_it_makes_can_be_found_by_one_tag" {
  variables {
    tags         = { Team = "infra" }
    nat_gateways = { one = { id = "nat-0aaa" } }
  }

  assert {
    condition = alltrue([
      for tags in concat(
        aws_sns_topic.this[*].tags, aws_dynamodb_table.state[*].tags, aws_cloudwatch_log_group.recordings[*].tags,
        aws_ssm_document.checker[*].tags, aws_ssm_document.changes[*].tags, aws_ssm_document.investigate[*].tags,
        aws_ssm_document.add_endpoint[*].tags, aws_ssm_document.remove_nat[*].tags,
        aws_cloudwatch_event_rule.daily[*].tags, aws_cloudwatch_event_rule.changes[*].tags,
        [for alarm in aws_cloudwatch_metric_alarm.nat : alarm.tags],
      ) : tags["NatWatch"] == "nat-watch" && tags["Team"] == "infra"
    ])
    error_message = "The goodbye lists what to delete by the NatWatch tag, so everything needs it."
  }
}

run "the_runbook_fits_with_forty_ignored_findings" {
  variables {
    ignore = [for number in range(40) : { rule = "missing-gateway-endpoint", resource = format("subnet-%017d", number) }]
  }

  assert {
    condition     = length(aws_ssm_document.checker[0].content) < 65536
    error_message = "Systems Manager refuses a runbook above 64 KB. It is ${length(aws_ssm_document.checker[0].content)}."
  }

  assert {
    condition     = length(aws_ssm_document.checker[0].content) - length(jsonencode(file("runbooks/nat_watch.py"))) - length(jsonencode(output.config_json)) < 3000
    error_message = "The guard counts on less than 3,000 characters around the script and the settings."
  }
}

run "settings_that_do_not_fit_are_refused" {
  command = plan

  variables {
    ignore = [for number in range(200) : { rule = "missing-gateway-endpoint", resource = format("subnet-%017d", number) }]
  }

  expect_failures = [aws_ssm_document.checker]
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

run "settings_that_do_not_fit_the_runbook_are_refused" {
  command = plan

  variables {
    ignore = [for number in range(300) : { rule = "nat-cross-az", resource = "nat-${number}" }]
  }

  expect_failures = [aws_ssm_document.checker]
}
