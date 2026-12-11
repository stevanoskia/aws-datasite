# Emails about the database instance itself: CloudWatch alarms on three of its metrics, and an EventBridge rule for the
# event RDS writes when memory ran low. AWS evaluates both, so they work when the monitoring server doesn't.

data "aws_caller_identity" "current" {}

locals {
  full_name = "${var.name_prefix}-db"

  # The description is in the email: what happens, and where to look
  alarms = {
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
