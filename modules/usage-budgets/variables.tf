variable "name" {
  description = "Start of each budget's name."
  type        = string
  default     = "nat-watch"
}

variable "usage_region" {
  description = "The Region whose traffic counts, for example us-gov-east-1. The default is the provider's own Region."
  type        = string
  default     = null
}

variable "account_ids" {
  description = "Count only these accounts, when the budget lives in an account that pays for several. For GovCloud, that is the commercial account paired with it, not the GovCloud account id."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for account in var.account_ids : can(regex("^[0-9]{12}$", account))])
    error_message = "An account id is 12 digits."
  }
}

variable "nat_gateway_gb" {
  description = "Monthly limit in GB processed by NAT gateways. Left out, there is no such budget."
  type        = number
  default     = null
}

variable "cross_az_gb" {
  description = "Monthly limit in GB transferred between zones. Left out, there is no such budget."
  type        = number
  default     = null
}

variable "nat_gateway_usage_types" {
  description = "Usage types to count, instead of the derived one."
  type        = list(string)
  default     = null
}

variable "cross_az_usage_types" {
  description = "Usage types to count, instead of the derived one."
  type        = list(string)
  default     = null
}

variable "alert_percents" {
  description = "Percentages of the limit that send a message."
  type        = list(number)
  default     = [80, 100]

  validation {
    condition     = length(var.alert_percents) >= 1 && length(var.alert_percents) <= 5
    error_message = "A budget takes 1 to 5 alert_percents."
  }
}

variable "emails" {
  description = "Addresses that AWS Budgets writes to directly."
  type        = list(string)
  default     = []

  validation {
    condition     = length(var.emails) <= 10
    error_message = "AWS Budgets writes to at most 10 addresses."
  }
}

variable "sns_topic_arn" {
  description = "A topic in the provider's own account that budgets.amazonaws.com may publish to."
  type        = string
  default     = null
}

variable "tags" {
  description = "Tags for the budgets."
  type        = map(string)
  default     = {}
}
