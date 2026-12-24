# Emails about the database instance itself: CloudWatch alarms on four of its metrics and on refused logins in its log,
# and an EventBridge rule for the event RDS writes when memory ran low. AWS evaluates them, so they work when the
# monitoring server doesn't.

data "aws_caller_identity" "current" {}

locals {
  full_name = "${var.name_prefix}-db"

  # The description is in the email: what happens, and where to look
  alarms = {
    "cpu-high" = {
      metric      = "CPUUtilization"
      statistic   = "Average"
      comparison  = "GreaterThanThreshold"
      threshold   = var.cpu_max_percent
      description = "The database's processors were more than ${var.cpu_max_percent} % busy for 10 minutes (normal: about 5 %, in load tests up to 40 %). Every statement gets slower, and the instance uses up its CPU credits: without credits the extra time is charged."
    }
    "disk-burst-low" = {
      metric      = "EBSByteBalance%"
      statistic   = "Minimum"
      comparison  = "LessThanThreshold"
      threshold   = var.disk_burst_min_percent
      description = "The database reads more from disk than it may in the long run: less than ${var.disk_burst_min_percent} % of its burst credit is left. At 0 % every read gets about 20 times slower, and the database usually crashes within the hour."
    }
    "reads-slow" = {
      metric      = "ReadLatency"
      statistic   = "Average"
      comparison  = "GreaterThanThreshold"
      threshold   = var.read_latency_max_ms / 1000 # the metric is in seconds
      description = "A read from the database's disk takes longer than ${var.read_latency_max_ms} ms (normal: about 1 ms). Queries pile up, and the database can crash within minutes."
    }
    "storage-low" = {
      metric      = "FreeStorageSpace"
      statistic   = "Minimum"
      comparison  = "LessThanThreshold"
      threshold   = var.free_storage_min_gb * pow(1024, 3) # the metric is in bytes
      description = "Less than ${var.free_storage_min_gb} GB are free on the database's disk. When it is full, the database stops."
    }
  }
}

# --- Alarms on the instance's metrics -----------------------------------------------------

resource "aws_cloudwatch_metric_alarm" "this" {
  for_each = local.alarms

  alarm_name        = "${local.full_name}-${each.key}"
  alarm_description = "${each.value.description} What to do: ${var.runbooks_url}/db-${each.key}.md"

  namespace   = "AWS/RDS"
  metric_name = each.value.metric
  dimensions  = { DBInstanceIdentifier = var.db_instance_id }
  statistic   = each.value.statistic

  comparison_operator = each.value.comparison
  threshold           = each.value.threshold

  # Two values in a row: 10 minutes. RDS sends the burst credit only every 5 minutes
  period              = 300
  evaluation_periods  = 2
  datapoints_to_alarm = 2

  # No values at night and during a crash: the alarm keeps its state, and "recovered" is only mailed once it was measured
  treat_missing_data = "ignore"

  actions_enabled = true
  alarm_actions   = [var.topic_arn]
  ok_actions      = [var.topic_arn]
}

# --- The event RDS writes when memory ran low ---------------------------------------------
# Matched by its ID: its category ("notification") also holds the daily start and stop.

resource "aws_cloudwatch_event_rule" "memory_critical" {
  name        = "${local.full_name}-memory-critical"
  description = "RDS reports that the database ran critically low on memory"
  state       = "ENABLED"

  event_pattern = jsonencode({
    # Nobody but AWS can send as "aws.rds"; the second source is for testing the way to the email
    source      = ["aws.rds", "datasite.test"]
    detail-type = ["RDS DB Instance Event"]
    detail = {
      EventID          = ["RDS-EVENT-0404"] # "critically low on memory ... RDS automatically set the value of shared_buffers"
      SourceIdentifier = [var.db_instance_id]
    }
  })
}

resource "aws_cloudwatch_event_target" "memory_critical" {
  rule      = aws_cloudwatch_event_rule.memory_critical.name
  target_id = "alerts-topic"
  arn       = var.topic_arn
  role_arn  = aws_iam_role.events.arn # so the topic needs no policy that lets a whole AWS service in

  input_transformer {
    input_paths = {
      db      = "$.detail.SourceIdentifier"
      time    = "$.detail.Date"
      message = "$.detail.Message"
    }

    # One quoted string per line. Not jsonencode: it would escape the < and > of the placeholders
    input_template = join("\n", [for line in [
      "The database <db> ran critically low on memory. RDS reported at <time>:",
      "<message>",
      "What to do: ${var.runbooks_url}/db-memory-critical.md",
    ] : "\"${line}\""])
  }
}

resource "aws_iam_role" "events" {
  name                 = "${local.full_name}-alert-events"
  description          = "Lets one EventBridge rule send to the alerts topic"
  permissions_boundary = var.permissions_boundary_arn

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
        ArnLike      = { "aws:SourceArn" = aws_cloudwatch_event_rule.memory_critical.arn }
      }
    }]
  })
}

resource "aws_iam_role_policy" "events" {
  name = "send-to-the-alerts-topic"
  role = aws_iam_role.events.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "SendToTheAlertsTopic"
      Effect   = "Allow"
      Action   = "sns:Publish"
      Resource = var.topic_arn
    }]
  })
}

# --- Refused logins, counted in the database log ------------------------------------------
# Class 28 of the error codes: a wrong password (28P01), an unknown login or a connection without TLS (28000). Only the
# FATAL line counts; a DETAIL line with the same code follows it. The code is the field between colons that
# log_line_prefix puts there (%e); a client's port, which may be 28000 too, is in brackets.

locals {
  logins_failed = "${local.full_name}-logins-failed"
}

resource "aws_cloudwatch_log_metric_filter" "logins_failed" {
  name           = local.logins_failed
  log_group_name = var.postgres_log_group
  pattern        = "%:28[0-9A-Z]{3}:.*:FATAL:%"

  metric_transformation {
    namespace = "${var.name_prefix}/database"
    name      = "LoginsFailed"
    value     = "1"
    unit      = "Count"
  }
}

resource "aws_cloudwatch_metric_alarm" "logins_failed" {
  alarm_name        = local.logins_failed
  alarm_description = "More than ${var.failed_logins_max} logins to the database were refused within 5 minutes: a wrong password, an unknown login or a connection without TLS. Only machines inside the network reach the database. What to do: ${var.runbooks_url}/db-logins-failed.md"

  namespace   = aws_cloudwatch_log_metric_filter.logins_failed.metric_transformation[0].namespace
  metric_name = aws_cloudwatch_log_metric_filter.logins_failed.metric_transformation[0].name
  statistic   = "Sum"

  comparison_operator = "GreaterThanThreshold"
  threshold           = var.failed_logins_max
  period              = 300
  evaluation_periods  = 1
  datapoints_to_alarm = 1

  # The filter sends a value only when a line matches: no value means no refused login
  treat_missing_data = "notBreaching"

  actions_enabled = true
  alarm_actions   = [var.topic_arn]
  ok_actions      = [var.topic_arn]
}
