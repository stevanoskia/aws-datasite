output "instance_id" {
  description = "Monitoring server (target of SSM sessions and of the schedule)"
  value       = module.host.instance_id
}

output "security_group_id" {
  description = "Security group of the monitoring server (the database will allow it for its exporter)"
  value       = aws_security_group.obs.id
}

output "prometheus_address" {
  description = "Private address and port of Prometheus; only the app server gets through to it"
  value       = local.prometheus_address
}

output "traces_address" {
  description = "Private address and port on which Tempo takes the app's traces; only the app server gets through to it"
  value       = local.traces_address
}

output "document_names" {
  description = "SSM documents that configure the two servers"
  value       = { for key, document in aws_ssm_document.stack : key => document.name }
}

output "app_compose" {
  description = "The app server's compose file as written there (for tests and review)"
  value       = local.app_compose
}

output "loadtest_document_name" {
  description = "SSM document that runs a load test on the app server (null without the traffic files)"
  value       = one(aws_ssm_document.loadtest[*].name)
}
