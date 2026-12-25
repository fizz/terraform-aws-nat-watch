output "sns_topic_arn" {
  description = "The topic the alarms, the budgets and the checker publish to."
  value       = local.topic_arn
}

output "nat_alarm_names" {
  description = "The NAT gateway alarms, by <name>-smoke and <name>-fire."
  value       = { for name, alarm in aws_cloudwatch_metric_alarm.nat : name => alarm.alarm_name }
}

output "gateway_endpoint_ids" {
  description = "The gateway endpoints created, by <name>-<service>."
  value       = { for name, endpoint in aws_vpc_endpoint.gateway : name => endpoint.id }
}

output "budget_usage_types" {
  description = "The usage types each budget counts. Compare them with Cost Explorer after the first apply."
  value       = { for name, item in local.usage_budgets : name => tolist(item.usage_types) }
}

output "runbook_names" {
  description = "The SSM Automation runbooks. Each run keeps its output for 30 days, every finding included."
  value       = local.runbook_names
}

output "config_json" {
  description = "The checker's settings. Save it to a file and pass it to nat_watch.py --config to run the same checks by hand."
  value       = local.config_json
}
