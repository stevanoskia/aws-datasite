variable "name_prefix" {
  description = "Prefix for resource names, e.g. aws-datasite"
  type        = string
}

variable "document_prefix" {
  description = "Prefix of the SSM document names, e.g. datasite (gives datasite-deploy, datasite-migrate)"
  type        = string

  validation {
    condition     = !can(regex("^(aws|amazon|amzn)", lower(var.document_prefix)))
    error_message = "SSM document names that start with aws, amazon or amzn are reserved by AWS (CreateDocument fails)."
  }
}

variable "host_role_name" {
  description = "IAM role of the app server, which pulls the images and runs the scripts"
  type        = string
}

variable "db_address_parameter" {
  description = "Name of the SSM parameter with the database address, e.g. /datasite/db/address"
  type        = string

  validation {
    condition     = startswith(var.db_address_parameter, "/")
    error_message = "Must be a parameter path starting with /."
  }

  validation {
    condition     = !can(regex("^/?(aws|ssm)", lower(var.db_address_parameter)))
    error_message = "Names that start with aws or ssm are reserved by AWS (an apply fails with AccessDenied)."
  }
}

variable "prometheus_address_parameter" {
  description = "Name of the SSM parameter with the address of Prometheus (host:port), which the app asks for the level of its banner. While it doesn't exist, the app runs without a banner"
  type        = string

  validation {
    condition     = startswith(var.prometheus_address_parameter, "/") && !can(regex("^/(aws|ssm)", lower(var.prometheus_address_parameter)))
    error_message = "Must be a parameter path starting with /, and not with /aws or /ssm, which are reserved by AWS."
  }
}

variable "traces_address_parameter" {
  description = "Name of the SSM parameter with the address (host:port) to which the app sends the steps of its requests. While it doesn't exist, the app sends none"
  type        = string

  validation {
    condition     = startswith(var.traces_address_parameter, "/") && !can(regex("^/(aws|ssm)", lower(var.traces_address_parameter)))
    error_message = "Must be a parameter path starting with /, and not with /aws or /ssm, which are reserved by AWS."
  }
}

variable "app_secret_name" {
  description = "Secret with the app's database login"
  type        = string
}

variable "migrate_secret_name" {
  description = "Secret with the migration login, which owns the tables"
  type        = string
}

variable "agents_project" {
  description = "Docker Compose project with the background traffic (service traffic) on the same server. Where there is none, a migration just runs"
  type        = string
}

variable "generated_data_end" {
  description = "The day on which the generated data ends (not included). The load tests ask for periods until then, so their lists of top products are made too"
  type        = string

  validation {
    condition     = can(regex("^[0-9]{4}-[0-9]{2}-[0-9]{2}$", var.generated_data_end))
    error_message = "Must be a day such as 2026-11-01."
  }
}

variable "log_group_name" {
  description = "CloudWatch log group the app's container writes to (the server's role may write into it)"
  type        = string
}

variable "app_port" {
  description = "Port of the app on the server (localhost only)"
  type        = number
  default     = 8000
}

variable "images_to_keep" {
  description = "Newest images kept in the registry: versions to roll back to"
  type        = number
  default     = 20
}
