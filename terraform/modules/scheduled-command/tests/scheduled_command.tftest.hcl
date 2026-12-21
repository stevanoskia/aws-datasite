# Offline tests: the AWS provider is mocked, so nothing is created and no login is needed.

mock_provider "aws" {
  mock_data "aws_region" {
    defaults = { region = "eu-north-1" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/test" }
  }
}

variables {
  name_prefix              = "test"
  name                     = "size-snapshot"
  document_name            = "testshop-snapshot"
  instance_id              = "i-0aaaaaaaaaaaaaaaa"
  cron                     = "cron(30 18 ? * MON-FRI *)"
  permissions_boundary_arn = "arn:aws:iam::123456789012:policy/test-boundary"
}

run "the_role_can_only_run_this_document_on_this_server" {
  assert {
    condition = (
      length(jsondecode(aws_iam_role_policy.scheduler.policy).Statement) == 1
      && jsondecode(aws_iam_role_policy.scheduler.policy).Statement[0].Action == "ssm:SendCommand"
      && toset(jsondecode(aws_iam_role_policy.scheduler.policy).Statement[0].Resource) == toset([
        "arn:aws:ssm:eu-north-1:123456789012:document/testshop-snapshot",
        "arn:aws:ec2:eu-north-1:123456789012:instance/i-0aaaaaaaaaaaaaaaa",
      ])
    )
    error_message = "The role may do more than run this document on this server (with another document it could run any command)."
  }

  assert {
    condition     = aws_iam_role.scheduler.permissions_boundary == var.permissions_boundary_arn
    error_message = "The role must carry the permissions boundary."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role.scheduler.assume_role_policy).Statement[0].Principal.Service == "scheduler.amazonaws.com"
      && try(jsondecode(aws_iam_role.scheduler.assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceAccount"], "") == "123456789012"
    )
    error_message = "Only EventBridge Scheduler of this account may use the role."
  }
}

run "it_runs_the_document_on_time_or_not_at_all" {
  assert {
    condition = (
      aws_scheduler_schedule.run.schedule_expression == "cron(30 18 ? * MON-FRI *)"
      && aws_scheduler_schedule.run.schedule_expression_timezone == "Europe/Berlin"
      && aws_scheduler_schedule.run.flexible_time_window[0].mode == "OFF"
    )
    error_message = "The schedule must run at the given time in Berlin's time zone."
  }

  assert {
    condition = (
      aws_scheduler_schedule.run.target[0].arn == "arn:aws:scheduler:::aws-sdk:ssm:sendCommand"
      && jsondecode(aws_scheduler_schedule.run.target[0].input).DocumentName == "testshop-snapshot"
      && jsondecode(aws_scheduler_schedule.run.target[0].input).InstanceIds == ["i-0aaaaaaaaaaaaaaaa"]
    )
    error_message = "The schedule must send exactly this document to exactly this server."
  }

  assert {
    condition     = try(aws_scheduler_schedule.run.target[0].retry_policy[0].maximum_event_age_in_seconds, 86400) <= 1800
    error_message = "A call that failed must not be repeated for hours: the script would run the next morning."
  }
}
