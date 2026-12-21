# Runs one fixed script (an SSM document without parameters) on one server, on a schedule.
# EventBridge Scheduler calls SSM Run Command directly, so there is no Lambda function and nothing to install on the server.
# The role may run exactly this document on exactly this server.

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

locals {
  full_name = "${var.name_prefix}-schedule-${var.name}"
  arn_end   = "${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}"
}

resource "aws_iam_role" "scheduler" {
  name                 = local.full_name
  description          = "Lets EventBridge Scheduler run ${var.document_name} on one server"
  permissions_boundary = var.permissions_boundary_arn

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
      }
    }]
  })
}

resource "aws_iam_role_policy" "scheduler" {
  name = "run-this-document-on-this-server"
  role = aws_iam_role.scheduler.id

  # SendCommand needs both: the document and the server it runs on
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid    = "RunCommand"
      Effect = "Allow"
      Action = "ssm:SendCommand"
      Resource = [
        "arn:aws:ssm:${local.arn_end}:document/${var.document_name}",
        "arn:aws:ec2:${local.arn_end}:instance/${var.instance_id}",
      ]
    }]
  })
}

# Schedules can't carry tags, but their group can
resource "aws_scheduler_schedule_group" "this" {
  name = local.full_name
}

resource "aws_scheduler_schedule" "run" {
  name                         = local.full_name
  group_name                   = aws_scheduler_schedule_group.this.name
  schedule_expression          = var.cron
  schedule_expression_timezone = var.timezone

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = "arn:aws:scheduler:::aws-sdk:ssm:sendCommand"
    role_arn = aws_iam_role.scheduler.arn
    input = jsonencode({
      DocumentName   = var.document_name
      InstanceIds    = [var.instance_id]
      TimeoutSeconds = 600 # the server has to take the command within 10 minutes
    })

    # By default a call that fails is repeated for a day: with the server stopped, the script would run the next morning instead
    retry_policy {
      maximum_event_age_in_seconds = 900
      maximum_retry_attempts       = 5
    }
  }
}
