output "role_name" {
  description = "Role the schedule uses"
  value       = aws_iam_role.scheduler.name
}
