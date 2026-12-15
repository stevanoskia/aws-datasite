variable "name_prefix" {
  description = "Prefix for every IAM name, e.g. aws-datasite"
  type        = string
}

variable "state_bucket_arn" {
  description = "ARN of the Terraform state bucket (plan may write lock files; apply may not change the bucket itself)"
  type        = string
}

variable "deploy_document_name" {
  description = "The only SSM document the deploy user may run (made by the app-deploy module in 30-app)"
  type        = string

  validation {
    condition     = !can(regex("^(aws|amazon|amzn)", lower(var.deploy_document_name)))
    error_message = "SSM document names that start with aws, amazon or amzn are reserved by AWS (CreateDocument fails)."
  }
}

variable "banner_document_name" {
  description = "Name of the SSM document that switches the maintenance banner (made by the app stack), e.g. datasite-banner"
  type        = string

  validation {
    condition     = !can(regex("^(aws|amazon|amzn)", lower(var.banner_document_name)))
    error_message = "SSM document names that start with aws, amazon or amzn are reserved by AWS."
  }
}

variable "loadtest_document_name" {
  description = "The SSM document of load tests, which the deploy user may run too (made by the observability module in 40-observability)"
  type        = string

  validation {
    condition     = !can(regex("^(aws|amazon|amzn)", lower(var.loadtest_document_name)))
    error_message = "SSM document names that start with aws, amazon or amzn are reserved by AWS (CreateDocument fails)."
  }
}

variable "max_session_seconds" {
  description = "How long one assumed-role session from CI may last"
  type        = number
  default     = 3600
}

variable "protected_role_names" {
  description = "Roles that only a hand apply changes (the operator role): the apply role may not change, pass or delete them"
  type        = list(string)
}

variable "protected_document_names" {
  description = "SSM documents that only a hand apply changes (the Session Manager preferences): no CI role and no role under the boundary may change them"
  type        = list(string)
}

variable "bootstrap_state_prefix" {
  description = "Key prefix of the hand-applied stack's state in the state bucket, e.g. 00-bootstrap/: the apply role may not write or delete under it"
  type        = string

  validation {
    condition     = can(regex("^[0-9A-Za-z._-]+/$", var.bootstrap_state_prefix))
    error_message = "Give one folder name with a trailing slash, e.g. 00-bootstrap/."
  }
}
