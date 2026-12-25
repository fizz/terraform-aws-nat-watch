variable "name" {
  description = "Name for everything the module creates. Use a different one for each copy in an account and Region."
  type        = string
  default     = "nat-watch"

  validation {
    condition     = can(regex("^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$", var.name))
    error_message = "name must be 1 to 32 letters, digits, hyphens or underscores."
  }
}

variable "managed_in" {
  description = "Where the code that installs this module lives, best as a link to the folder, such as \"https://github.com/your-org/infra/tree/main/network\". It goes into every message, alarm and runbook, for whoever gets paged after you have left."
  type        = string

  # It ends up inside JSON, an SSM document and an alarm description.
  validation {
    condition     = can(regex("^[^\"\\\\{}<>[:cntrl:]]{5,200}$", var.managed_in))
    error_message = "managed_in must be 5 to 200 characters on one line, without quotes, backslashes, braces or angle brackets."
  }
}

variable "tags" {
  description = "Tags for every resource the module creates."
  type        = map(string)
  default     = {}

  # AWS publishes one character set for tags and then enforces it unevenly. EC2 and S3
  # take a comma; IAM and SSM reject it. A module that tags all four therefore fails
  # halfway through an apply, having already created the resources whose services are
  # lenient, and the error names a service rather than the character.
  #
  # Checking it here moves that discovery from the middle of an apply to `terraform
  # validate`, which costs nothing and runs before anything exists. No linter does this:
  # tflint's only tag rule checks that keys are present, not that values are legal.
  validation {
    condition = alltrue([
      for v in values(var.tags) : can(regex("^[\\p{L}\\p{Z}\\p{N}_.:/=+\\-@]*$", v))
    ])
    error_message = "A tag value may hold only letters, separators, digits and _ . : / = + - @ — a comma is the usual offender. Rejected: ${join(", ", [for k, v in var.tags : "${k}=${v}" if !can(regex("^[\\p{L}\\p{Z}\\p{N}_.:/=+\\-@]*$", v))])}"
  }

  validation {
    condition = alltrue([
      for k in keys(var.tags) : can(regex("^[\\p{L}\\p{Z}\\p{N}_.:/=+\\-@]*$", k)) && !startswith(lower(k), "aws:")
    ])
    error_message = "A tag key may hold only letters, separators, digits and _ . : / = + - @, and may not begin with the reserved aws: prefix."
  }
}

# ---------------------------------------------------------------------------
# Where reports go
# ---------------------------------------------------------------------------

variable "create_sns_topic" {
  description = "Create the SNS topic. Set false and give sns_topic_arn to use one you have."
  type        = bool
  default     = true
}

variable "sns_topic_arn" {
  description = "An existing topic. Its policy must let cloudwatch.amazonaws.com publish, and budgets.amazonaws.com if you use usage_budgets."
  type        = string
  default     = null

  validation {
    condition     = var.create_sns_topic ? var.sns_topic_arn == null : var.sns_topic_arn != null
    error_message = "Give sns_topic_arn when create_sns_topic is false, and only then."
  }
}

variable "topic_kms_key_arn" {
  description = "The KMS key of an encrypted topic you gave in sns_topic_arn. The checker gets permission to use it."
  type        = string
  default     = null
}

variable "emails" {
  description = "Addresses subscribed to the created topic. Give a team address or more than one person: an inbox stops being read when its owner leaves. Each gets a confirmation email from AWS and receives nothing until it is confirmed."
  type        = list(string)
  default     = []
}

# ---------------------------------------------------------------------------
# NAT gateway alarms
# ---------------------------------------------------------------------------

variable "nat_gateways" {
  description = <<-EOT
    NAT gateways to alarm on, by a name you choose. The name is a map key, so it
    must be known at plan time; the id does not have to be.

      id                  the NAT gateway
      gb_per_hour         its own smoke limit, instead of nat_gb_per_hour
      fire_gb_per_hour    its own fire limit, instead of ten times the smoke limit
      availability_zones  for a regional NAT gateway only: the names of the zones
                          it works in, at most 5. Without them its alarm has no data.
  EOT
  type = map(object({
    id                 = string
    gb_per_hour        = optional(number)
    fire_gb_per_hour   = optional(number)
    availability_zones = optional(list(string), [])
  }))
  default = {}

  validation {
    condition     = alltrue([for nat in var.nat_gateways : length(nat.availability_zones) <= 5])
    error_message = "An alarm takes 10 metrics and each zone needs 2, so list at most 5 zones."
  }

  validation {
    condition = alltrue([
      for nat in var.nat_gateways :
      nat.fire_gb_per_hour == null ? true : nat.fire_gb_per_hour > coalesce(nat.gb_per_hour, var.nat_gb_per_hour)
    ])
    error_message = "The fire limit has to be above the smoke limit."
  }
}

variable "nat_gb_per_hour" {
  description = "Smoke: alarm when a NAT gateway processes more than this many GB in an hour, upload and download together. 10 GB an hour all month is about $324 at $0.045/GB. Fire is a second alarm at ten times this."
  type        = number
  default     = 10
}

variable "fire_topic_arn" {
  description = "A louder topic for the fire alarms, such as one that pages. Without it they go where the smoke alarms go, and every plan warns you."
  type        = string
  default     = null
}

variable "create_investigator" {
  description = "When an alarm goes off, record the gateway's traffic for 15 minutes, delete the recording, and send the name of whoever is behind it, what it costs and what to do. While the alarm stays on it checks again."
  type        = bool
  default     = true
}

variable "check_again_hours" {
  description = "How long until an alarm that is still on is investigated again."
  type = object({
    smoke = optional(number, 24)
    fire  = optional(number, 4)
  })
  default  = {}
  nullable = false

  validation {
    condition     = alltrue([for hours in values(var.check_again_hours) : hours > 0 && hours < 168])
    error_message = "Above 0 and under 168: a runbook can sleep for 7 days at most."
  }
}

variable "fire_drill" {
  description = "Set off every NAT gateway alarm on purpose, to see that the message reaches somebody. The investigation runs too, every half an hour. Set it back to false and apply again for the real limits."
  type        = bool
  default     = false
}

# ---------------------------------------------------------------------------
# Checker
# ---------------------------------------------------------------------------

variable "create_checker" {
  description = "Deploy the runbook that reads the network and reports."
  type        = bool
  default     = true
}

variable "schedule_expression" {
  description = "When the checker runs, as an EventBridge schedule in UTC."
  type        = string
  default     = "cron(0 13 * * ? *)"
}

variable "check_on_change" {
  description = "Also run the checker about 5 minutes after a change to subnets, routes, endpoints or NAT gateways. Needs a CloudTrail trail that records management events in this Region."
  type        = bool
  default     = true
}

variable "handle_new_subnets" {
  description = "Add the free gateway endpoint without asking, when nothing at all runs behind the route table that misses it. Everything else is reported. Set false to have it all reported."
  type        = bool
  default     = true
}

variable "services" {
  description = "Services that must have a gateway endpoint wherever a subnet's default route is a NAT gateway: s3, dynamodb, s3express."
  type        = list(string)
  default     = ["s3", "dynamodb"]

  validation {
    condition     = alltrue([for service in var.services : contains(["s3", "dynamodb", "s3express"], service)])
    error_message = "Only s3, dynamodb and s3express have gateway endpoints."
  }
}

variable "offer_nat_removal" {
  description = "Create the runbook that deletes a NAT gateway nobody uses, and put the button for it in the report. Only a person can start it. Set false if no role may be able to delete a NAT gateway."
  type        = bool
  default     = true
}

variable "idle_days" {
  description = "Report a NAT gateway that processed no bytes for this many days. Monthly volumes are estimated from the same days."
  type        = number
  default     = 14

  validation {
    condition     = var.idle_days >= 1 && var.idle_days <= 455 && floor(var.idle_days) == var.idle_days
    error_message = "idle_days must be a whole number from 1 to 455, which is as long as CloudWatch keeps the metric."
  }
}

variable "prices" {
  description = <<-EOT
    Dollars, us-east-1 list prices by default. They set the estimates and the
    volume at which a second NAT gateway pays for itself:
    nat_gateway_hour x 720 / cross_az_gb.

    AWS prices a transfer between zones at $0.01/GB in each direction. The
    default counts the one direction billed to your side of a NAT gateway. Set
    0.02 if your bill shows both.
  EOT
  type = object({
    nat_gateway_hour = optional(number, 0.045)
    nat_gateway_gb   = optional(number, 0.045)
    cross_az_gb      = optional(number, 0.01)
  })
  default = {}

  validation {
    condition     = var.prices.nat_gateway_hour >= 0 && var.prices.nat_gateway_gb >= 0 && var.prices.cross_az_gb > 0
    error_message = "Prices cannot be negative, and cross_az_gb must be above 0."
  }
}

variable "lambda_allowed_az_ids" {
  description = "VPC id to the AZ IDs (use1-az4, not us-east-1a) where its Lambda functions belong, usually where the database is. A VPC that is not listed gets no opinion."
  type        = map(list(string))
  default     = {}

  validation {
    condition = alltrue(flatten([
      for zones in var.lambda_allowed_az_ids : [for zone in zones : can(regex("^[a-z0-9]+-[a-z0-9-]*az[0-9]+$", zone))]
    ]))
    error_message = "Give AZ IDs such as use1-az4, not AZ names such as us-east-1a. Names mean different places in different accounts."
  }
}

variable "ignore" {
  description = "Findings to leave out, by rule and resource id. The resource \"*\" ignores the rule everywhere."
  type        = list(object({ rule = string, resource = string }))
  default     = []

  validation {
    condition = alltrue([
      for item in var.ignore : contains([
        "efs-missing-mount-target",
        "gwlb-cross-zone",
        "gwlb-endpoint-other-az",
        "lambda-outside-allowed-az",
        "missing-gateway-endpoint",
        "nat-cross-az",
        "nat-no-traffic",
        "nat-no-used-subnet",
        "tgw-appliance-mode",
        "tgw-attachment-missing-az",
        "watched-nat-gone",
      ], item.rule)
    ])
    error_message = "ignore names a rule that does not exist. The rules are listed in the README."
  }
}

variable "notify_min_severity" {
  description = "Send a message only for findings at or above this: info, medium or high. The log and the metric have all of them."
  type        = string
  default     = "info"

  validation {
    condition     = contains(["info", "medium", "high"], var.notify_min_severity)
    error_message = "notify_min_severity must be info, medium or high."
  }
}

# ---------------------------------------------------------------------------
# Gateway endpoints
# ---------------------------------------------------------------------------

variable "gateway_endpoints" {
  description = <<-EOT
    Gateway endpoints to create, by a name you choose. Off by default: AWS refuses
    a second gateway endpoint for a service on a route table that has one. The
    README says how to extend an endpoint you already have.

      vpc_id           the VPC
      route_table_ids  every route table whose subnets use a NAT gateway
      services         s3, dynamodb, s3express
  EOT
  type = map(object({
    vpc_id          = string
    route_table_ids = list(string)
    services        = optional(list(string), ["s3", "dynamodb"])
  }))
  default = {}

  validation {
    condition = alltrue(flatten([
      for endpoint in var.gateway_endpoints : [
        for service in endpoint.services : contains(["s3", "dynamodb", "s3express"], service)
      ]
    ]))
    error_message = "Only s3, dynamodb and s3express have gateway endpoints."
  }
}

# ---------------------------------------------------------------------------
# Budgets
# ---------------------------------------------------------------------------

variable "usage_budgets" {
  description = <<-EOT
    Monthly limits in GB. A limit left out makes no budget. For GovCloud, use
    modules/usage-budgets in the commercial account that gets the bill.

      nat_gateway_gb           GB processed by NAT gateways
      cross_az_gb              GB transferred between zones
      nat_gateway_usage_types  usage types to count, instead of the derived one
      cross_az_usage_types     the same, for cross_az_gb
      alert_percents           percentages of the limit that send a message

    The derived names are <prefix>NatGateway-Bytes and
    <prefix>DataTransfer-Regional-Bytes for the provider's Region, for example
    USW2-NatGateway-Bytes. us-east-1 has no prefix.
  EOT
  type = object({
    nat_gateway_gb          = optional(number)
    cross_az_gb             = optional(number)
    nat_gateway_usage_types = optional(list(string))
    cross_az_usage_types    = optional(list(string))
    alert_percents          = optional(list(number), [80, 100])
  })
  default = {}

  validation {
    condition     = length(var.usage_budgets.alert_percents) >= 1 && length(var.usage_budgets.alert_percents) <= 5
    error_message = "A budget takes 1 to 5 alert_percents."
  }
}
