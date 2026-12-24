variable "name_prefix" {
  description = "Prefix for resource names, e.g. aws-datasite"
  type        = string
}

variable "vpc_id" {
  description = "VPC the NAT instance serves"
  type        = string
}

variable "subnet_id" {
  description = "Public subnet the NAT instance runs in"
  type        = string
}

variable "client_cidrs" {
  description = "Private subnet ranges allowed to send traffic through the NAT instance"
  type        = list(string)
}

variable "instance_type" {
  description = "Instance type (free-tier-eligible ARM: t4g.micro)"
  type        = string
  default     = "t4g.micro"
}

variable "metrics_namespace" {
  description = "CloudWatch namespace the server may write its own figures to (the agent is installed by module observability)"
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9_-]+/[A-Za-z0-9_-]+$", var.metrics_namespace)) && !startswith(var.metrics_namespace, "AWS/")
    error_message = "Name one namespace in full, as project/name: the right is limited to it, and AWS/ is reserved."
  }
}

variable "permissions_boundary_arn" {
  description = "Permissions boundary every project IAM role must carry"
  type        = string
}
