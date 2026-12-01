# One CloudWatch log group, and the right of one role to write into it: create streams and add lines, nothing else.
# Reading the lines is up to people (their own login) and, later, Grafana's role.

resource "aws_cloudwatch_log_group" "this" {
  name              = var.name
  retention_in_days = var.retention_days
}

resource "aws_iam_role_policy" "writer" {
  count = var.writer_role_name == null ? 0 : 1

  name = "write-logs${replace(var.name, "/", "-")}" # /datasite/app -> write-logs-datasite-app
  role = var.writer_role_name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid    = "WriteThisGroupOnly"
      Effect = "Allow"
      Action = ["logs:CreateLogStream", "logs:PutLogEvents"]
      # The group itself (create a stream) and its streams (add lines)
      Resource = [aws_cloudwatch_log_group.this.arn, "${aws_cloudwatch_log_group.this.arn}:*"]
    }]
  })
}
