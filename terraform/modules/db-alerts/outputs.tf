output "alarm_names" {
  description = "Names of the CloudWatch alarms"
  value       = concat([for alarm in aws_cloudwatch_metric_alarm.this : alarm.alarm_name], [aws_cloudwatch_metric_alarm.logins_failed.alarm_name])
}

output "event_rule_name" {
  description = "Name of the EventBridge rule for the low-memory event"
  value       = aws_cloudwatch_event_rule.memory_critical.name
}
