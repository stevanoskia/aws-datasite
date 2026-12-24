variable "name_prefix" {
  description = "Prefix for resource names, e.g. aws-datasite"
  type        = string
}

variable "db_instance_id" {
  description = "Identifier of the RDS instance to watch"
  type        = string
}

variable "topic_arn" {
  description = "SNS topic that gets every alert and every recovery"
  type        = string
}

variable "runbooks_url" {
  description = "Web address of the folder with the runbooks (db-<alert>.md); each email links its own"
  type        = string
}

variable "postgres_log_group" {
  description = "CloudWatch log group with the PostgreSQL log, in which refused logins are counted"
  type        = string
}

variable "permissions_boundary_arn" {
  description = "Permissions boundary every project IAM role must carry"
  type        = string
}

variable "cpu_max_percent" {
  description = "Fires when the processors are busier than this on average, in percent"
  type        = number
  default     = 70

  validation {
    condition     = var.cpu_max_percent >= 1 && var.cpu_max_percent <= 99
    error_message = "A percentage between 1 and 99 (above 100 nothing ever fires)."
  }
}

variable "disk_burst_min_percent" {
  description = "Fires when the disk's burst credit falls below this"
  type        = number
  default     = 30

  validation {
    condition     = var.disk_burst_min_percent >= 1 && var.disk_burst_min_percent <= 99
    error_message = "A percentage between 1 and 99 (below 0 nothing ever fires)."
  }
}

variable "read_latency_max_ms" {
  description = "Fires when a read from disk takes longer than this on average, in milliseconds"
  type        = number
  default     = 10

  validation {
    condition     = var.read_latency_max_ms >= 1
    error_message = "In milliseconds, at least 1 (a healthy read takes about 1)."
  }
}

variable "free_storage_min_gb" {
  description = "Fires when less than this is free on the disk, in GB"
  type        = number
  default     = 4
}

variable "failed_logins_max" {
  description = "Fires when more logins than this are refused within 5 minutes"
  type        = number
  default     = 5

  validation {
    condition     = var.failed_logins_max >= 1 && floor(var.failed_logins_max) == var.failed_logins_max
    error_message = "A whole number of at least 1 (at 0 every typing mistake would be mailed)."
  }
}
