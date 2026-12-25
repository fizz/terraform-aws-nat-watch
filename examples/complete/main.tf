# Everything the module can do, in one VPC with one NAT gateway for each of two zones.
#
# terraform validate works as it is. Replace the ids before a plan.

terraform {
  required_version = ">= 1.9"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.21"
    }
  }
}

provider "aws" {
  region = "us-west-2"
}

module "nat_watch" {
  source = "../.."

  # Whoever gets paged may never have heard of this. Every message tells them.
  managed_in = "github.com/example/infra, folder network"

  emails         = ["network@example.com", "finops@example.com"]
  fire_topic_arn = "arn:aws:sns:us-west-2:123456789012:pager"

  # Alarms. The keys are yours; they name the alarms. Smoke at 10 GB an hour,
  # fire at 100, and each rings again while it stays on.
  nat_gb_per_hour   = 10
  check_again_hours = { smoke = 24, fire = 2 }
  fire_drill        = false # true sets them all off, to see that the message arrives
  nat_gateways = {
    zone-a = { id = "nat-0123456789abcdef0" }
    zone-b = { id = "nat-0123456789abcdef1", gb_per_hour = 40 } # nightly batch jobs
  }

  # Checker
  services            = ["s3", "dynamodb"]
  idle_days           = 14
  notify_min_severity = "medium"
  lambda_allowed_az_ids = {
    vpc-0123456789abcdef0 = ["usw2-az1", "usw2-az2"]
  }
  ignore = [
    { rule = "missing-gateway-endpoint", resource = "subnet-0123456789abcdef0" },
  ]

  # Gateway endpoints. Leave this out where the route tables already have one.
  gateway_endpoints = {
    main = {
      vpc_id          = "vpc-0123456789abcdef0"
      route_table_ids = ["rtb-0123456789abcdef0", "rtb-0123456789abcdef1"]
      services        = ["s3", "dynamodb"]
    }
  }

  # Usage limits, in GB a month.
  usage_budgets = {
    nat_gateway_gb = 2000
    cross_az_gb    = 5000
  }

  tags = {
    Environment = "production"
  }
}

output "settings" {
  description = "Save to a file and run: python runbooks/nat_watch.py --region us-west-2 --config <file>"
  value       = module.nat_watch.config_json
}

output "budget_usage_types" {
  description = "Check these against Cost Explorer."
  value       = module.nat_watch.budget_usage_types
}
