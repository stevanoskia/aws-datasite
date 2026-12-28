# The monitoring server, and the collector on the app server that feeds it:
#
#   app server: Alloy ──scrapes──> app /metrics (localhost) and the server itself (CPU, memory, disk, network)
#               Alloy, k6 ──remote write :9090──> monitoring server: Prometheus <── Grafana (localhost:3000, through the tunnel only)
#               the app ──the steps of its requests :4318──> monitoring server: Tempo <── Grafana (localhost:3200)
#   monitoring server: Prometheus ──scrapes──> postgres_exporter (same server) ──5432, TLS──> database (login shop_monitor)
#                      Grafana ──reads──> CloudWatch (the database instance's metrics, the app's log, the database's log),
#                                         and through it Performance Insights (the instance's swap traffic and processor time),
#                                     the database itself (same login as the exporter: statistics and the size history)
#   monitoring and NAT server: CloudWatch agent ──HTTPS──> CloudWatch (processor, memory, disk, network of the server itself)
#
# Nothing on the monitoring server accepts a connection except Prometheus' port and Tempo's, and only from the app server's
# security group. Grafana listens on the server's localhost: the SSM tunnel (operator role, company address) is its door.
# It is the only container on the server's own network, and so the only one that gets the role's credentials.
# The exporter opens no port; the database lets in the monitoring server's security group on 5432 (rule made here).
#
# The password of the exporter's and Grafana's database login is set outside Terraform (db/set_app_password.py
# --role shop_monitor), into a secret only this server's role may read. Until it is set, the exporter is not started and
# Grafana's data source "Database" shows an error (scripts/database_login.sh says so).
#
# A load test runs on the app server too (document <prefix>-loadtest, scripts/loadtest.sh): the app can't be reached
# from outside the VPC. The pipeline starts it with the deploy user; the profiles are the files written by this module.
#
# Every container's output goes to CloudWatch Logs: the monitoring server's into its own group (made here), the app
# server's agents' into the group that 30-app makes, because 30-app owns that server's rights.
#
# Grafana also checks the alert rules (files/obs/alerting) and sends them to the alerts topic with this server's role.
# The topic's address holds the account's number, so it is not in the files: scripts/alerts_topic.sh finds it out.
# What Grafana can't report is that it has stopped itself. So it sends a heartbeat, and CloudWatch mails when that ends (below).
# CloudWatch also mails when this server's disk fills up.
# It also writes the alerts' states to Prometheus, whose rules (files/obs/alerting/banner.yaml) make the banner's level of them.
#
# The configuration files live in files/. Terraform puts them into two SSM documents, and an association runs each
# document on its server whenever the files change: config change -> plan -> approval -> apply -> servers updated.

data "aws_region" "current" {}
data "aws_caller_identity" "current" {}

locals {
  full_name = "${var.name_prefix}-obs"
  # The database login on the monitoring server (password, address, certificate authorities): outside the folder that
  # install.sh replaces at every change. The exporter and Grafana have their own copies, each readable by root and by its user only
  login_dir = "/etc/datasite/postgres-exporter"

  # Values the files need, filled in by templatefile()
  values = {
    prometheus_port = var.prometheus_port
    traces_port     = var.traces_port
    grafana_port    = var.grafana_port
    app_port        = var.app_port
    images          = var.images
    region          = data.aws_region.current.region # where the containers' output goes (CloudWatch Logs)
  }

  prometheus_address = "${module.host.private_ip}:${var.prometheus_port}"
  traces_address     = "${module.host.private_ip}:${var.traces_port}"

  # The two topics Grafana sends to
  topics = { for key, name in { alerts = var.alerts_topic_name, heartbeat = aws_sns_topic.heartbeat.name } :
    key => "arn:aws:sns:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:${name}"
  }

  # The servers' working hours (module scheduler: 07:00-19:00 in Berlin) on CloudWatch's clock, which is UTC. Right in winter
  # only: from the change to summer time on, both are one less
  heartbeat_hours = { from = 6, until = 18 }

  obs_files = {
    "compose.yaml" = templatefile("${path.module}/files/obs/compose.yaml", merge(local.values, {
      log_group     = module.obs_logs.name
      login_dir     = local.login_dir
      monitor_login = var.monitor_login
    }))
    "prometheus.yml"                              = file("${path.module}/files/obs/prometheus.yml")
    "banner.yaml"                                 = file("${path.module}/files/obs/alerting/banner.yaml")
    "tempo.yaml"                                  = file("${path.module}/files/obs/tempo.yaml")
    "grafana/provisioning/datasources/files.yaml" = templatefile("${path.module}/files/obs/grafana/datasources.yaml", merge(local.values, { db_name = var.db_name, monitor_login = var.monitor_login }))
    "grafana/provisioning/dashboards/files.yaml"  = file("${path.module}/files/obs/grafana/dashboards.yaml")
    "grafana/dashboards/service.json"             = file("${path.module}/files/obs/grafana/service.json")
    "grafana/dashboards/host.json"                = file("${path.module}/files/obs/grafana/host.json")
    "grafana/dashboards/loadtest.json"            = file("${path.module}/files/obs/grafana/loadtest.json")
    "grafana/dashboards/database.json"            = templatefile("${path.module}/files/obs/grafana/database.json", { db_resource_id = var.db_resource_id })
    "grafana/dashboards/queries.json"             = file("${path.module}/files/obs/grafana/queries.json")
    "grafana/dashboards/storage.json"             = file("${path.module}/files/obs/grafana/storage.json")
    "grafana/dashboards/dblog.json"               = file("${path.module}/files/obs/grafana/dblog.json")
    "grafana/dashboards/errors.json"              = file("${path.module}/files/obs/grafana/errors.json")
    "grafana/dashboards/request.json"             = file("${path.module}/files/obs/grafana/request.json")
    # Written as JSON, which every test can read, and shipped as YAML, which it also is: Grafana reads its notification
    # policies from YAML files only
    "grafana/provisioning/alerting/rules.yaml"         = file("${path.module}/files/obs/alerting/rules.json")
    "grafana/provisioning/alerting/notifications.yaml" = file("${path.module}/files/obs/alerting/notifications.json")
  }

  app_compose = templatefile("${path.module}/files/app/compose.yaml", merge(local.values, {
    background_rate = var.background_rate
    otlp_endpoint   = local.prometheus_address # k6 wants host and port only
    log_group       = var.agents_log_group
  }))

  app_files = merge(
    {
      "compose.yaml" = local.app_compose
      "config.alloy" = templatefile("${path.module}/files/app/config.alloy", merge(local.values, {
        remote_write_url = "http://${local.prometheus_address}/api/v1/write"
      }))
    },
    { for name, content in var.loadgen_files : "loadgen/${name}" => content },
  )

  # Values for scripts/database_login.sh, put in front of it as shell variables
  login_settings = {
    REGION               = data.aws_region.current.region
    MONITOR_SECRET       = module.monitor_secret.name
    DB_ADDRESS_PARAMETER = var.db_address_parameter
    DB_NAME              = var.db_name
    LOGIN_DIR            = local.login_dir
    APPLICATION_NAME     = "obs-exporter" # shown in the database's log lines (%a) and in pg_stat_activity
    CA_URL               = var.db_ca_bundle.url
    CA_SHA256            = var.db_ca_bundle.sha256
    EXPORTER_UID         = "65534" # "nobody", the user the exporter's image runs as
    GRAFANA_UID          = "472"   # the user Grafana's image runs as
  }

  # Each server gets: its files (compressed), its preparation (the monitoring server: the database login and the
  # addresses of its two topics), then install.sh, which starts the compose project
  documents = {
    obs = {
      project     = "datasite-obs"
      files       = local.obs_files
      instance_id = module.host.instance_id
      prepare = concat(
        [for name, value in local.login_settings : "${name}='${value}'"],
        split("\n", trimspace(file("${path.module}/scripts/database_login.sh"))),
        ["ALERTS_TOPIC='${var.alerts_topic_name}'", "HEARTBEAT_TOPIC='${aws_sns_topic.heartbeat.name}'"],
        split("\n", trimspace(file("${path.module}/scripts/alerts_topic.sh"))),
      )
    }
    app = { project = "datasite-agents", files = local.app_files, instance_id = var.app_instance_id, prepare = [] }
  }

  # The load test: the profiles a run may choose (background is the always-on traffic, not a test)
  profiles  = try(sort([for name in keys(jsondecode(var.loadgen_files["profiles.json"]).profiles) : name if name != "background"]), [])
  endpoints = try(sort(keys(jsondecode(var.loadgen_files["profiles.json"]).endpoints)), [])
  loadtest_settings = {
    PROJECT       = "datasite-agents"
    PROJECT_DIR   = "/opt/datasite/datasite-agents" # where install.sh puts that project's files
    APP_CONTAINER = "${var.name_prefix}-app"        # started by the deploy script (module app-deploy)
    APP_PORT      = tostring(var.app_port)
    K6_IMAGE      = var.images.k6
    K6_CONTAINER  = "datasite-loadtest"
    OTLP_ENDPOINT = local.prometheus_address
    LOCK_FILE     = var.deploy_lock_file
    MAX_SECONDS   = tostring(var.loadtest_max_minutes * 60)
    MAX_RATE      = "50"
    STOP_AT       = var.server_stop_time
    TIMEZONE      = var.server_timezone
  }

  # The folder of each file on the Linux server. Not dirname(): on Windows it returns "grafana\dashboards"
  directory = { for path in setunion(keys(local.obs_files), keys(local.app_files)) :
    path => length(split("/", path)) > 1 ? join("/", slice(split("/", path), 0, length(split("/", path)) - 1)) : "."
  }
}

# --- The server ----------------------------------------------------------------------------

resource "aws_security_group" "obs" {
  name        = local.full_name
  description = "Monitoring server: Prometheus from the app server only, outbound HTTPS"
  vpc_id      = var.vpc_id

  tags = {
    Name = local.full_name
  }
}

resource "aws_vpc_security_group_ingress_rule" "prometheus_from_app" {
  security_group_id            = aws_security_group.obs.id
  description                  = "Remote write from the app server (Alloy, k6)"
  ip_protocol                  = "tcp"
  from_port                    = var.prometheus_port
  to_port                      = var.prometheus_port
  referenced_security_group_id = var.app_security_group_id
}

resource "aws_vpc_security_group_egress_rule" "obs_https" {
  security_group_id = aws_security_group.obs.id
  description       = "HTTPS out (SSM, images)"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

# The app server may send to Prometheus (its group has outbound HTTPS and database rules only)
resource "aws_vpc_security_group_egress_rule" "app_to_prometheus" {
  security_group_id            = var.app_security_group_id
  description                  = "Remote write to Prometheus on the monitoring server"
  ip_protocol                  = "tcp"
  from_port                    = var.prometheus_port
  to_port                      = var.prometheus_port
  referenced_security_group_id = aws_security_group.obs.id
}

# The app sends the steps of its requests to Tempo: the same two servers, a second port
resource "aws_vpc_security_group_ingress_rule" "traces_from_app" {
  security_group_id            = aws_security_group.obs.id
  description                  = "Traces from the app server (the app)"
  ip_protocol                  = "tcp"
  from_port                    = var.traces_port
  to_port                      = var.traces_port
  referenced_security_group_id = var.app_security_group_id
}

resource "aws_vpc_security_group_egress_rule" "app_to_traces" {
  security_group_id            = var.app_security_group_id
  description                  = "Traces to Tempo on the monitoring server"
  ip_protocol                  = "tcp"
  from_port                    = var.traces_port
  to_port                      = var.traces_port
  referenced_security_group_id = aws_security_group.obs.id
}

# The exporter and Grafana reach the database: the only way out of this server besides HTTPS. The database's own security group
# (20-data) gets the matching rule here, because this stack comes later and only reads the lower stacks.
# (The groups' descriptions stay as they are: a changed description replaces a security group.)
resource "aws_vpc_security_group_egress_rule" "obs_to_db" {
  security_group_id            = aws_security_group.obs.id
  description                  = "PostgreSQL to the database (exporter, Grafana)"
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  referenced_security_group_id = var.db_security_group_id
}

resource "aws_vpc_security_group_ingress_rule" "db_from_obs" {
  security_group_id            = var.db_security_group_id
  description                  = "PostgreSQL from the monitoring server (exporter, Grafana)"
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  referenced_security_group_id = aws_security_group.obs.id
}

# The password of the exporter's and Grafana's login: set by db/set_app_password.py, readable by this server's role only
module "monitor_secret" {
  source = "../app-secret"

  name_prefix      = var.name_prefix
  name             = "monitor-db"
  description      = "Database login of the exporter (${var.monitor_login}), set by db/set_app_password.py"
  reader_role_name = module.host.role_name
  reader_role_arn  = module.host.role_arn
}

# ... and the database's address, which 20-data keeps in a parameter
resource "aws_iam_role_policy" "read_db_address" {
  name = "read-db-address"
  role = module.host.role_name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "ReadTheDatabaseAddress"
      Effect   = "Allow"
      Action   = "ssm:GetParameter"
      Resource = "arn:aws:ssm:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:parameter${var.db_address_parameter}"
    }]
  })
}

# Grafana reads CloudWatch with this server's role: metrics, Performance Insights of the given database only, and the
# lines of the given log groups only
resource "aws_iam_role_policy" "grafana_cloudwatch" {
  name = "grafana-read-cloudwatch"
  role = module.host.role_name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadMetrics"
        Effect   = "Allow"
        Action   = ["cloudwatch:GetMetricData", "cloudwatch:ListMetrics"]
        Resource = "*" # these actions can't be limited to a namespace or an instance
      },
      {
        # CloudWatch asks Performance Insights with the caller's rights (metric math function DB_PERF_INSIGHTS)
        Sid      = "ReadThisDatabasesOperatingSystem"
        Effect   = "Allow"
        Action   = ["pi:GetResourceMetrics"]
        Resource = ["arn:aws:pi:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:metrics/rds/${var.db_resource_id}"]
      },
      {
        Sid    = "ReadTheseLogGroups"
        Effect = "Allow"
        Action = ["logs:StartQuery", "logs:GetLogGroupFields", "logs:GetLogEvents"]
        # The group itself (searches) and its streams (the lines around one line)
        Resource = flatten([for name in var.grafana_log_groups : [
          "arn:aws:logs:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:log-group:${name}",
          "arn:aws:logs:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:log-group:${name}:*",
        ]])
      },
      {
        Sid      = "FollowItsSearches"
        Effect   = "Allow"
        Action   = ["logs:GetQueryResults", "logs:StopQuery", "logs:DescribeLogGroups"]
        Resource = "*" # a search is known by its random ID only; DescribeLogGroups gives names, no lines
      },
    ]
  })
}

# ... and sends its alerts to the topic that 00-bootstrap makes (it mails them), and its heartbeat to the one below
resource "aws_iam_role_policy" "grafana_alerts" {
  name = "grafana-send-alerts"
  role = module.host.role_name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "SendAlertsAndTheHeartbeat"
      Effect   = "Allow"
      Action   = "sns:Publish"
      Resource = [local.topics.alerts, local.topics.heartbeat]
    }]
  })
}

# ... and writes its own figures (the CloudWatch agent, below). The NAT server's role gets the same right in 10-network
resource "aws_iam_role_policy" "own_metrics" {
  name = "write-own-metrics"
  role = module.host.role_name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "WriteIntoThisNamespace"
      Effect    = "Allow"
      Action    = "cloudwatch:PutMetricData"
      Resource  = "*" # the action knows no resource; the condition limits it
      Condition = { StringEquals = { "cloudwatch:namespace" = var.metrics_namespace } }
    }]
  })
}

# The containers' output (Prometheus, Grafana): CloudWatch Logs, written by this server's role only
module "obs_logs" {
  source = "../log-group"

  name             = var.obs_log_group
  retention_days   = var.obs_log_retention_days
  writer_role_name = module.host.role_name
}

module "host" {
  source = "../docker-host"

  name_prefix              = var.name_prefix
  name                     = "obs"
  subnet_id                = var.subnet_id
  security_group_id        = aws_security_group.obs.id
  instance_type            = var.instance_type
  volume_size              = var.volume_size
  permissions_boundary_arn = var.permissions_boundary_arn
}

# --- Configuration on both servers ---------------------------------------------------------

resource "aws_ssm_document" "stack" {
  for_each = local.documents

  name            = "${var.document_prefix}-${each.key}-stack"
  document_type   = "Command"
  document_format = "JSON"

  content = jsonencode({
    schemaVersion = "2.2"
    description   = "Write the ${each.value.project} files and start its containers (terraform/modules/observability/files)"
    mainSteps = [{
      action = "aws:runShellScript"
      name   = "install"
      inputs = {
        timeoutSeconds = "900"
        runCommand = concat(
          ["#!/bin/bash", "set -euo pipefail", "PROJECT='${each.value.project}'", "new=\"$(mktemp -d)\""],
          flatten([for path, content in each.value.files : [
            "mkdir -p \"$new/${local.directory[path]}\"",
            "echo '${base64gzip(content)}' | base64 -d | gunzip > \"$new/${path}\"",
          ]]),
          each.value.prepare,
          split("\n", trimspace(file("${path.module}/scripts/install.sh"))),
        )
      }
    }]
  })
}

# Runs the document when it is created, whenever a new version replaces it, and on a new server.
# The apply waits until it has succeeded, so a broken configuration fails the apply instead of staying unnoticed.
resource "aws_ssm_association" "stack" {
  for_each = local.documents

  association_name                 = "${var.document_prefix}-${each.key}-stack"
  name                             = aws_ssm_document.stack[each.key].name
  document_version                 = aws_ssm_document.stack[each.key].latest_version
  wait_for_success_timeout_seconds = 900

  targets {
    key    = "InstanceIds"
    values = [each.value.instance_id]
  }

  # Terraform waits for success only when it creates an association: an updated one still shows the last run's status.
  # A new association for every changed document makes each change wait, so a broken configuration fails the apply.
  lifecycle {
    replace_triggered_by = [aws_ssm_document.stack[each.key].content]
  }
}

# --- The other two servers' own figures -------------------------------------------------------
# The app server's come from Alloy. The monitoring and the NAT server get Amazon's agent, which only sends: Prometheus would need
# a way into the NAT server, and a figure of the monitoring server is wanted most when Prometheus has no memory left.

locals {
  measured_servers = { obs = module.host.instance_id, nat = var.nat_instance_id }

  agent_settings = { for server in keys(local.measured_servers) :
    server => templatefile("${path.module}/files/server/cloudwatch-agent.json", { namespace = var.metrics_namespace, server = server })
  }
}

resource "aws_ssm_document" "server_metrics" {
  for_each = local.measured_servers

  name            = "${var.document_prefix}-${each.key}-metrics"
  document_type   = "Command"
  document_format = "JSON"

  content = jsonencode({
    schemaVersion = "2.2"
    description   = "Install the CloudWatch agent, which sends this server's processor, memory, disk and network figures (terraform/modules/observability/files/server)"
    mainSteps = [{
      action = "aws:runShellScript"
      name   = "install"
      inputs = {
        timeoutSeconds = "600"
        runCommand = concat(
          [
            "#!/bin/bash", "set -euo pipefail",
            "SETTINGS='/etc/datasite/cloudwatch-agent.json'",
            "AGENT_CTL='/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl'",
            "new=\"$(mktemp)\"",
            "echo '${base64encode(local.agent_settings[each.key])}' | base64 -d > \"$new\"",
          ],
          split("\n", trimspace(file("${path.module}/scripts/server_metrics.sh"))),
        )
      }
    }]
  })
}

# As above: every change makes a new association, whose success the apply waits for
resource "aws_ssm_association" "server_metrics" {
  for_each = local.measured_servers

  association_name                 = "${var.document_prefix}-${each.key}-metrics"
  name                             = aws_ssm_document.server_metrics[each.key].name
  document_version                 = aws_ssm_document.server_metrics[each.key].latest_version
  wait_for_success_timeout_seconds = 900

  targets {
    key    = "InstanceIds"
    values = [each.value]
  }

  lifecycle {
    replace_triggered_by = [aws_ssm_document.server_metrics[each.key].content]
  }
}

# --- Does the monitoring still work? ---------------------------------------------------------
# One of Grafana's rules always fires (files/obs/alerting, folder "Heartbeat"). It sends about one message a minute, the same way
# as the alerts, to a topic that nobody subscribes to. CloudWatch counts them. When they stop, no alert could be sent either: the
# server is off, Grafana or Prometheus has stopped, or nothing gets out of the network.

resource "aws_sns_topic" "heartbeat" {
  name = "${var.name_prefix}-heartbeat"
}

resource "aws_cloudwatch_metric_alarm" "silent" {
  alarm_name        = "${local.full_name}-silent"
  alarm_description = "The monitoring server has sent no sign of life for 15 minutes, so Grafana's alerts about the database and the app would not reach you now. The alarms in CloudWatch still work. What to do: ${var.runbooks_url}/monitoring-silent.md"

  # Three periods of 5 minutes in a row without a single message. A changed file restarts Grafana for about a minute
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = 3
  datapoints_to_alarm = 3

  # Outside the working hours there is no value (see below): the alarm keeps its state, and mails nothing
  treat_missing_data = "ignore"

  metric_query {
    id = "messages"

    metric {
      namespace   = "AWS/SNS"
      metric_name = "NumberOfMessagesPublished"
      dimensions  = { TopicName = aws_sns_topic.heartbeat.name }
      period      = 300
      stat        = "Sum"
    }
  }

  # A topic that gets no message has no figures at all: they count as 0
  metric_query {
    id         = "filled"
    expression = "FILL(messages, 0)"
  }

  # Only while the server should run (Monday is day 1). At any other time a division by 0, which is no value
  metric_query {
    id          = "heartbeats"
    label       = "Heartbeats of the monitoring in 5 minutes"
    expression  = "IF(DAY(filled) < 6 AND HOUR(filled) >= ${local.heartbeat_hours.from} AND HOUR(filled) < ${local.heartbeat_hours.until}, filled, filled / 0)"
    return_data = true
  }

  actions_enabled = true
  alarm_actions   = [local.topics.alerts]
  ok_actions      = [local.topics.alerts]

  # The association has waited until Grafana runs: the first figures arrive soon after the alarm is made
  depends_on = [aws_ssm_association.stack]
}

# --- Is there room on the monitoring server's disk? ------------------------------------------
# Prometheus stops at 12 GB by itself, Tempo deletes by age only. A full disk stops both, and Docker with them. The figure comes from
# the CloudWatch agent (above), under exactly these names; Grafana could not report the disk it needs itself.

resource "aws_cloudwatch_metric_alarm" "storage_low" {
  alarm_name        = "${local.full_name}-storage-low"
  alarm_description = "The monitoring server's disk is more than ${var.disk_max_percent} % full (normal: about 25 %). When it is full, the metrics, the traces and Grafana's alerts stop. The shop isn't affected. What to do: ${var.runbooks_url}/monitoring-storage-low.md"

  namespace   = var.metrics_namespace
  metric_name = "disk_used_percent"
  dimensions  = { Server = "obs", path = "/", fstype = "xfs" }
  statistic   = "Maximum"
  period      = 300

  comparison_operator = "GreaterThanThreshold"
  threshold           = var.disk_max_percent
  evaluation_periods  = 2
  datapoints_to_alarm = 2

  # The server is off at night and sends nothing: the alarm keeps its state
  treat_missing_data = "ignore"

  actions_enabled = true
  alarm_actions   = [local.topics.alerts]
  ok_actions      = [local.topics.alerts]
}

# --- Load tests -----------------------------------------------------------------------------

resource "aws_ssm_document" "loadtest" {
  count = length(local.profiles) > 0 ? 1 : 0

  name            = "${var.document_prefix}-loadtest"
  document_type   = "Command"
  document_format = "JSON"

  content = jsonencode({
    schemaVersion = "2.2"
    description   = "Run one load-test profile against the app (fixed script, see terraform/modules/observability/scripts/loadtest.sh)"
    # SSM refuses a value that doesn't match before anything runs: the script can put them in quotes safely
    parameters = {
      Profile  = { type = "String", description = "Profile of loadgen/profiles.json", allowedValues = local.profiles }
      Endpoint = { type = "String", description = "Only this endpoint, at the profile's shape; all: the profile's mix", default = "all", allowedValues = concat(["all"], local.endpoints) }
      Rate     = { type = "String", description = "Requests per second; empty: the profile's", default = "", allowedPattern = "^([0-9]{1,2}([.][0-9]{1,2})?)?$" }
      Peak     = { type = "String", description = "spike only: the burst is PEAK times the rate; empty: the profile's", default = "", allowedPattern = "^([1-9][0-9]?)?$" }
      Duration = { type = "String", description = "Measured time, e.g. 10m or 90s", default = "10m", allowedPattern = "^[1-9][0-9]{0,3}[sm]$" }
      Warmup   = { type = "String", description = "Time before the measurement, e.g. 1m; 0s: none", default = "1m", allowedPattern = "^[0-9]{1,4}[sm]$" }
      Seed     = { type = "String", description = "The same seed sends the same requests", default = "1", allowedPattern = "^[0-9]{1,9}$" }
    }
    mainSteps = [{
      action = "aws:runShellScript"
      name   = "loadtest"
      inputs = {
        timeoutSeconds = tostring(var.loadtest_max_minutes * 60 + 600)
        runCommand = concat(
          ["#!/bin/bash"],
          [for name, value in local.loadtest_settings : "${name}='${value}'"],
          split("\n", trimspace(file("${path.module}/scripts/loadtest.sh"))),
        )
      }
    }]
  })
}
