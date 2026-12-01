output "name" {
  description = "Name of the log group"
  value       = aws_cloudwatch_log_group.this.name
}

output "arn" {
  description = "ARN of the log group"
  value       = aws_cloudwatch_log_group.this.arn
}

output "retention_days" {
  description = "Days CloudWatch keeps the lines"
  value       = aws_cloudwatch_log_group.this.retention_in_days
}

output "writer_role_name" {
  description = "Role that may write into the group (null: none)"
  value       = one(aws_iam_role_policy.writer[*].role)
}
