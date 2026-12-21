variable "name_prefix" {
  description = "Prefix for resource names, e.g. aws-datasite"
  type        = string
}

variable "name" {
  description = "Short name of what is scheduled, e.g. size-snapshot"
  type        = string
}

variable "document_name" {
  description = "SSM document to run. It takes no parameters"
  type        = string
}

variable "instance_id" {
  description = "Server that runs it"
  type        = string
}

variable "cron" {
  description = "When to run (EventBridge Scheduler cron), e.g. cron(30 18 ? * MON-FRI *)"
  type        = string
}

variable "timezone" {
  description = "Time zone of the schedule (follows summer time)"
  type        = string
  default     = "Europe/Berlin"
}

variable "permissions_boundary_arn" {
  description = "Permissions boundary every project IAM role must carry"
  type        = string
}
