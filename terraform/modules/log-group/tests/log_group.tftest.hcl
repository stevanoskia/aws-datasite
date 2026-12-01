# Offline tests: the AWS provider is mocked, so nothing is created and no login is needed.

mock_provider "aws" {
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:eu-north-1:123456789012:log-group:/test/app" }
  }
}

variables {
  name             = "/test/app"
  retention_days   = 90
  writer_role_name = "test-app"
}

run "the_group_keeps_its_lines_as_long_as_set" {
  assert {
    condition     = aws_cloudwatch_log_group.this.name == "/test/app" && aws_cloudwatch_log_group.this.retention_in_days == 90
    error_message = "The group must have the given name and keep its lines exactly retention_days."
  }
}

run "the_writer_may_only_add_lines_to_this_group" {
  assert {
    condition = jsondecode(aws_iam_role_policy.writer[0].policy).Statement == [{
      Sid      = "WriteThisGroupOnly"
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = ["arn:aws:logs:eu-north-1:123456789012:log-group:/test/app", "arn:aws:logs:eu-north-1:123456789012:log-group:/test/app:*"]
    }]
    error_message = "The writer may create streams and add lines in this group: no reading, no deleting, no other group."
  }

  assert {
    condition     = aws_iam_role_policy.writer[0].role == "test-app"
    error_message = "The right must go to the writer role."
  }

  # One role can write to several groups: each right needs its own name, or one would replace the other
  assert {
    condition     = aws_iam_role_policy.writer[0].name == "write-logs-test-app"
    error_message = "The right must be named after its group."
  }
}

run "a_group_written_by_an_aws_service_gives_no_right" {
  variables {
    writer_role_name = null
  }

  assert {
    condition     = length(aws_iam_role_policy.writer) == 0
    error_message = "Without a writer role no policy may be made."
  }
}

run "rejects_a_retention_cloudwatch_does_not_offer" {
  command = plan

  variables {
    retention_days = 45
  }

  expect_failures = [var.retention_days]
}

run "rejects_lines_kept_forever" {
  command = plan

  variables {
    retention_days = 0
  }

  expect_failures = [var.retention_days]
}
