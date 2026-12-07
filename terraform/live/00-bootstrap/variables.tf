variable "region" {
  description = "AWS region for all regional resources"
  type        = string
  default     = "eu-north-1"
}

variable "project" {
  description = "Project name, used in resource names and tags"
  type        = string
  default     = "aws-datasite"
}

variable "alert_email" {
  description = "Email that receives budget and alert notifications"
  type        = string
  sensitive   = true # hidden in plan/apply output, so it never reaches public CI logs
}

variable "monthly_budget_usd" {
  description = "Monthly budget limit in USD, credits excluded"
  type        = number
  default     = 45
}

variable "budget_thresholds_pct" {
  description = "Percent of the budget at which an email is sent (actual spend)"
  type        = list(number)
  default     = [50, 80, 100]
}

variable "operator_allowed_cidrs" {
  description = "Public IP ranges (company network / VPN) allowed to start and resume SSM sessions. Only in the local terraform.tfvars"
  type        = list(string)
  sensitive   = true
}

variable "operator_trusted_role_path_name" {
  description = "Path + name of the admin role allowed to switch into the operator role"
  type        = string
  default     = "managed/AccountFullAccessRole"
}
