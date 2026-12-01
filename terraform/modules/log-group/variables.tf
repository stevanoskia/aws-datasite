variable "name" {
  description = "Name of the log group, e.g. /datasite/app"
  type        = string
}

variable "retention_days" {
  description = "Days CloudWatch keeps the lines"
  type        = number

  validation {
    condition     = contains([1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653], var.retention_days)
    error_message = "CloudWatch keeps lines 1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180 or 365 days (or longer steps); 0 would keep them forever."
  }
}

variable "writer_role_name" {
  description = "IAM role that may write into the group; null when an AWS service writes (RDS)"
  type        = string
  default     = null
}
