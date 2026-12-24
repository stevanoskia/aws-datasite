# Offline tests: the AWS provider is mocked, so nothing is created and no login is needed.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/test" }
  }
  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:eu-north-1:123456789012:rule/test-db-memory-critical" }
  }
}

variables {
  name_prefix              = "test"
  db_instance_id           = "test-db"
  topic_arn                = "arn:aws:sns:eu-north-1:123456789012:test-alerts"
  runbooks_url             = "https://example.com/runbooks"
  postgres_log_group       = "/aws/rds/instance/test-db/postgresql"
  permissions_boundary_arn = "arn:aws:iam::123456789012:policy/test-boundary"
}

# An alarm on a metric or an instance that doesn't exist is accepted by AWS and never fires
run "every_alarm_watches_this_instance_for_ten_minutes" {
  assert {
    condition = alltrue([
      for alarm in aws_cloudwatch_metric_alarm.this :
      alarm.namespace == "AWS/RDS" && alarm.dimensions == tomap({ DBInstanceIdentifier = "test-db" })
      && alarm.period == 300 && alarm.evaluation_periods == 2 && alarm.datapoints_to_alarm == 2
    ])
    error_message = "Each alarm must watch the given instance, and need two 5-minute values in a row."
  }

  assert {
    condition     = toset(keys(aws_cloudwatch_metric_alarm.this)) == toset(["cpu-high", "disk-burst-low", "reads-slow", "storage-low"])
    error_message = "The four alarms on the instance must exist."
  }
}

run "the_limits_are_in_the_units_of_the_metrics" {
  assert {
    condition = (
      aws_cloudwatch_metric_alarm.this["cpu-high"].metric_name == "CPUUtilization"
      && aws_cloudwatch_metric_alarm.this["cpu-high"].comparison_operator == "GreaterThanThreshold"
      && aws_cloudwatch_metric_alarm.this["cpu-high"].statistic == "Average"
      && aws_cloudwatch_metric_alarm.this["cpu-high"].threshold == 70
    )
    error_message = "The processor alarm must fire above 70 on average (the metric is in percent; its maximum is one busy minute)."
  }

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.this["disk-burst-low"].metric_name == "EBSByteBalance%"
      && aws_cloudwatch_metric_alarm.this["disk-burst-low"].comparison_operator == "LessThanThreshold"
      && aws_cloudwatch_metric_alarm.this["disk-burst-low"].statistic == "Minimum"
      && aws_cloudwatch_metric_alarm.this["disk-burst-low"].threshold == 30
    )
    error_message = "The disk burst alarm must fire below 30 (the metric is in percent)."
  }

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.this["reads-slow"].metric_name == "ReadLatency"
      && aws_cloudwatch_metric_alarm.this["reads-slow"].comparison_operator == "GreaterThanThreshold"
      && aws_cloudwatch_metric_alarm.this["reads-slow"].statistic == "Average"
      && aws_cloudwatch_metric_alarm.this["reads-slow"].threshold == 0.01
    )
    error_message = "The slow reads alarm must fire above 0.01 (the metric is in seconds)."
  }

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.this["storage-low"].metric_name == "FreeStorageSpace"
      && aws_cloudwatch_metric_alarm.this["storage-low"].comparison_operator == "LessThanThreshold"
      && aws_cloudwatch_metric_alarm.this["storage-low"].statistic == "Minimum"
      && aws_cloudwatch_metric_alarm.this["storage-low"].threshold == 4294967296
    )
    error_message = "The free storage alarm must fire below 4 GB (the metric is in bytes)."
  }
}

run "firing_and_recovery_are_both_mailed_with_the_runbook" {
  assert {
    condition = alltrue([
      for alarm in aws_cloudwatch_metric_alarm.this :
      alarm.alarm_actions == toset([var.topic_arn]) && alarm.ok_actions == toset([var.topic_arn]) && alarm.actions_enabled
    ])
    error_message = "Each alarm must send to the topic when it fires and when it recovers."
  }

  assert {
    condition = alltrue([
      for key, alarm in aws_cloudwatch_metric_alarm.this :
      strcontains(alarm.alarm_description, "https://example.com/runbooks/db-${key}.md")
    ])
    error_message = "The description (it is in the email) must link the alarm's own runbook."
  }
}

# The instance sends no values at night and while it recovers from a crash. "notBreaching" would report a recovery
# in the middle of the crash, "breaching" would fire every evening
run "no_values_means_no_change" {
  assert {
    condition     = alltrue([for alarm in aws_cloudwatch_metric_alarm.this : alarm.treat_missing_data == "ignore"])
    error_message = "Without values an alarm must keep its state."
  }
}

run "the_memory_event_of_this_instance_is_matched" {
  assert {
    condition = jsondecode(aws_cloudwatch_event_rule.memory_critical.event_pattern) == {
      source      = ["aws.rds", "datasite.test"]
      detail-type = ["RDS DB Instance Event"]
      detail = {
        EventID          = ["RDS-EVENT-0404"]
        SourceIdentifier = ["test-db"]
      }
    }
    error_message = "The rule must match only the low-memory event of PostgreSQL, of the given instance (and the test source)."
  }

  assert {
    condition     = aws_cloudwatch_event_rule.memory_critical.state == "ENABLED"
    error_message = "The rule must be switched on."
  }
}

run "the_memory_event_is_mailed_as_text" {
  assert {
    condition = (
      aws_cloudwatch_event_target.memory_critical.arn == var.topic_arn
      && aws_cloudwatch_event_target.memory_critical.rule == aws_cloudwatch_event_rule.memory_critical.name
      && aws_cloudwatch_event_target.memory_critical.role_arn == aws_iam_role.events.arn
    )
    error_message = "The rule must send to the topic, with its own role."
  }

  # EventBridge wants each line in quotes; an escaped <message> would be mailed as it stands
  assert {
    condition = alltrue([
      for line in split("\n", aws_cloudwatch_event_target.memory_critical.input_transformer[0].input_template) :
      startswith(line, "\"") && endswith(line, "\"") && length(split("\"", line)) == 3
    ])
    error_message = "Each line of the email must be one quoted string."
  }

  assert {
    condition = alltrue([
      for name in keys(aws_cloudwatch_event_target.memory_critical.input_transformer[0].input_paths) :
      strcontains(aws_cloudwatch_event_target.memory_critical.input_transformer[0].input_template, "<${name}>")
    ]) && strcontains(aws_cloudwatch_event_target.memory_critical.input_transformer[0].input_template, "https://example.com/runbooks/db-memory-critical.md")
    error_message = "The email must carry the instance, the time, the event's message and the runbook."
  }
}

run "the_rule_may_only_send_to_the_topic" {
  assert {
    condition = jsondecode(aws_iam_role_policy.events.policy).Statement == [{
      Sid      = "SendToTheAlertsTopic"
      Effect   = "Allow"
      Action   = "sns:Publish"
      Resource = var.topic_arn
    }]
    error_message = "The role may publish to the alerts topic and nothing else."
  }

  assert {
    condition = jsondecode(aws_iam_role.events.assume_role_policy).Statement == [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = "123456789012" }
        ArnLike      = { "aws:SourceArn" = "arn:aws:events:eu-north-1:123456789012:rule/test-db-memory-critical" }
      }
    }]
    error_message = "Only this rule may use the role."
  }

  assert {
    condition     = aws_iam_role.events.permissions_boundary == var.permissions_boundary_arn
    error_message = "The role must carry the permissions boundary."
  }
}

# The metric is in percent: 0.7 would ring all day
run "rejects_a_processor_limit_as_a_fraction" {
  command = plan

  variables {
    cpu_max_percent = 0.7
  }

  expect_failures = [var.cpu_max_percent]
}

run "rejects_a_burst_limit_that_is_no_percentage" {
  command = plan

  variables {
    disk_burst_min_percent = 0
  }

  expect_failures = [var.disk_burst_min_percent]
}

# --- Refused logins ---

run "refused_logins_are_counted_in_the_database_log" {
  assert {
    condition = (
      aws_cloudwatch_log_metric_filter.logins_failed.log_group_name == "/aws/rds/instance/test-db/postgresql"
      && aws_cloudwatch_log_metric_filter.logins_failed.pattern == "%:28[0-9A-Z]{3}:.*:FATAL:%"
      && aws_cloudwatch_log_metric_filter.logins_failed.metric_transformation[0].value == "1"
    )
    error_message = "The filter must count each FATAL line with an error code of class 28 in the PostgreSQL log, once."
  }

  # A filter and an alarm that name different metrics: the alarm waits for values that never come
  assert {
    condition = (
      aws_cloudwatch_metric_alarm.logins_failed.namespace == aws_cloudwatch_log_metric_filter.logins_failed.metric_transformation[0].namespace
      && aws_cloudwatch_metric_alarm.logins_failed.metric_name == aws_cloudwatch_log_metric_filter.logins_failed.metric_transformation[0].name
      && !startswith(aws_cloudwatch_metric_alarm.logins_failed.namespace, "AWS/")
    )
    error_message = "The alarm must watch the filter's own metric (AWS/ namespaces are reserved)."
  }
}

run "more_than_five_refused_logins_in_five_minutes_are_mailed" {
  assert {
    condition = (
      aws_cloudwatch_metric_alarm.logins_failed.statistic == "Sum"
      && aws_cloudwatch_metric_alarm.logins_failed.comparison_operator == "GreaterThanThreshold"
      && aws_cloudwatch_metric_alarm.logins_failed.threshold == 5
      && aws_cloudwatch_metric_alarm.logins_failed.period == 300
      && aws_cloudwatch_metric_alarm.logins_failed.evaluation_periods == 1
    )
    error_message = "The alarm must fire when more than 5 logins are refused within one 5-minute period."
  }

  # Without a refused login the filter sends nothing: that is no login problem, and "ignore" would never recover
  assert {
    condition     = aws_cloudwatch_metric_alarm.logins_failed.treat_missing_data == "notBreaching"
    error_message = "No value must count as no refused login."
  }

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.logins_failed.alarm_actions == toset([var.topic_arn])
      && aws_cloudwatch_metric_alarm.logins_failed.ok_actions == toset([var.topic_arn])
      && aws_cloudwatch_metric_alarm.logins_failed.actions_enabled
      && strcontains(aws_cloudwatch_metric_alarm.logins_failed.alarm_description, "https://example.com/runbooks/db-logins-failed.md")
    )
    error_message = "The alarm and its recovery must go to the topic, with the runbook."
  }

  assert {
    condition     = contains(output.alarm_names, aws_cloudwatch_metric_alarm.logins_failed.alarm_name)
    error_message = "The alarm must be listed with the others."
  }
}

run "rejects_no_limit_for_refused_logins" {
  command = plan

  variables {
    failed_logins_max = 0
  }

  expect_failures = [var.failed_logins_max]
}

# The limit is given in milliseconds: 0.01 (seconds) would fire all day
run "rejects_a_latency_limit_in_seconds" {
  command = plan

  variables {
    read_latency_max_ms = 0.01
  }

  expect_failures = [var.read_latency_max_ms]
}
