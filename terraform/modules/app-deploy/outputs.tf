output "repository_url" {
  description = "Address of the image registry"
  value       = aws_ecr_repository.app.repository_url
}

output "repository_arn" {
  description = "ARN of the image registry"
  value       = aws_ecr_repository.app.arn
}

output "document_names" {
  description = "SSM documents: deploy, migrate"
  value       = { for key, document in aws_ssm_document.this : key => document.name }
}

output "snapshot_document_name" {
  description = "SSM document that saves the sizes of the tables and indexes"
  value       = aws_ssm_document.snapshot.name
}

output "upkeep_document_name" {
  description = "SSM document that calculates the stored sales, ratings and lists again"
  value       = aws_ssm_document.upkeep.name
}
