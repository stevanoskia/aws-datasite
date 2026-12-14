output "instance_id" {
  description = "Identifier of the database instance"
  value       = aws_db_instance.this.identifier
}

output "address" {
  description = "Private DNS name of the database"
  value       = aws_db_instance.this.address
}

output "postgresql_log_group" {
  description = "CloudWatch log group that gets the PostgreSQL log"
  value       = aws_cloudwatch_log_group.exports["postgresql"].name
}

output "security_group_id" {
  description = "Security group of the database"
  value       = aws_security_group.db.id
}
