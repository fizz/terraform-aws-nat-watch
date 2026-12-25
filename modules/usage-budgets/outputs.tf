output "usage_types" {
  description = "The usage types each budget counts. Compare them with Cost Explorer after the first apply."
  value       = { for name, item in local.budgets : name => tolist(item.usage_types) }
}

output "budget_names" {
  description = "The budgets, by what they count."
  value       = { for name, budget in aws_budgets_budget.usage : name => budget.name }
}
