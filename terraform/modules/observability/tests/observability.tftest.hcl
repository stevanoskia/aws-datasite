# Offline tests: the AWS provider is mocked, so nothing is created and no login is needed.
# What the containers do is checked in scripts/tests/test_observability_files.py, and on the servers.

mock_provider "aws" {
  mock_data "aws_ssm_parameter" {
    defaults = { insecure_value = "ami-0123456789abcdef0" }
  }
  mock_resource "aws_instance" {
    defaults = { id = "i-0obs0000000000000", private_ip = "10.30.11.20" }
  }
  mock_resource "aws_ssm_document" {
    defaults = { latest_version = "3" }
  }
  mock_data "aws_region" {
    defaults = { region = "eu-north-1" }
  }
  mock_resource "aws_secretsmanager_secret" {
    defaults = { arn = "arn:aws:secretsmanager:eu-north-1:123456789012:secret:test/monitor-db-AbCdEf" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/test-obs" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
}

variables {
  name_prefix              = "test"
  document_prefix          = "datasite"
  vpc_id                   = "vpc-0123456789abcdef0"
  subnet_id                = "subnet-0123456789abcdef0"
  app_security_group_id    = "sg-0app0000000000000"
  app_instance_id          = "i-0app0000000000000"
  permissions_boundary_arn = "arn:aws:iam::123456789012:policy/test-boundary"
  nat_instance_id          = "i-0nat0000000000000"
  metrics_namespace        = "test/servers"
  agents_log_group         = "/test/agents"
  db_security_group_id     = "sg-0db00000000000000"
  db_address_parameter     = "/test/db/address"
  db_resource_id           = "db-TEST0000000000000000000000"
  grafana_log_groups       = ["/test/app", "/test/database"]
  alerts_topic_name        = "test-alerts"
  runbooks_url             = "https://example.com/runbooks"
  # The real traffic files, so that the document test below covers them too
  loadgen_files = { for name in fileset("../../../loadgen", "*.{js,json}") : name => file("../../../loadgen/${name}") }
}

run "only_the_app_server_reaches_prometheus" {
  assert {
    condition = (
      aws_vpc_security_group_ingress_rule.prometheus_from_app.referenced_security_group_id == var.app_security_group_id
      && aws_vpc_security_group_ingress_rule.prometheus_from_app.cidr_ipv4 == null
      && aws_vpc_security_group_ingress_rule.prometheus_from_app.from_port == 9090
      && aws_vpc_security_group_ingress_rule.prometheus_from_app.to_port == 9090
    )
    error_message = "Prometheus must accept port 9090 from the app server's security group only."
  }

  assert {
    condition = (
      aws_vpc_security_group_egress_rule.app_to_prometheus.security_group_id == var.app_security_group_id
      && aws_vpc_security_group_egress_rule.app_to_prometheus.referenced_security_group_id == aws_security_group.obs.id
      && aws_vpc_security_group_egress_rule.app_to_prometheus.from_port == 9090
    )
    error_message = "The app server may send to the monitoring server's port 9090 only."
  }
}

run "only_the_app_server_sends_traces" {
  assert {
    condition = (
      aws_vpc_security_group_ingress_rule.traces_from_app.security_group_id == aws_security_group.obs.id
      && aws_vpc_security_group_ingress_rule.traces_from_app.referenced_security_group_id == var.app_security_group_id
      && aws_vpc_security_group_ingress_rule.traces_from_app.cidr_ipv4 == null
      && aws_vpc_security_group_ingress_rule.traces_from_app.from_port == 4318
      && aws_vpc_security_group_ingress_rule.traces_from_app.to_port == 4318
    )
    error_message = "Tempo must accept traces on port 4318 from the app server's security group only."
  }

  assert {
    condition = (
      aws_vpc_security_group_egress_rule.app_to_traces.security_group_id == var.app_security_group_id
      && aws_vpc_security_group_egress_rule.app_to_traces.referenced_security_group_id == aws_security_group.obs.id
      && aws_vpc_security_group_egress_rule.app_to_traces.cidr_ipv4 == null
      && aws_vpc_security_group_egress_rule.app_to_traces.from_port == 4318
      && aws_vpc_security_group_egress_rule.app_to_traces.to_port == 4318
    )
    error_message = "The app server may send traces to the monitoring server's port 4318, and nowhere else."
  }

  assert {
    # The address the app gets, and the port Tempo is published on
    condition = (
      output.traces_address == "10.30.11.20:4318"
      && strcontains(local.obs_files["compose.yaml"], "      - \"4318:4318\"\n")
      && strcontains(local.obs_files["compose.yaml"], "      - \"127.0.0.1:3200:3200\"\n")
      && contains(keys(local.obs_files), "tempo.yaml")
    )
    error_message = "The address for the traces must be the monitoring server's, on the port that Tempo is published on."
  }
}

# --- The database exporter ----------------------------------------------------------------

run "only_the_monitoring_server_reaches_the_database" {
  assert {
    condition = (
      aws_vpc_security_group_ingress_rule.db_from_obs.security_group_id == var.db_security_group_id
      && aws_vpc_security_group_ingress_rule.db_from_obs.referenced_security_group_id == aws_security_group.obs.id
      && aws_vpc_security_group_ingress_rule.db_from_obs.cidr_ipv4 == null
      && aws_vpc_security_group_ingress_rule.db_from_obs.from_port == 5432
      && aws_vpc_security_group_ingress_rule.db_from_obs.to_port == 5432
    )
    error_message = "The database must let in the monitoring server's security group on 5432 only."
  }

  assert {
    condition = (
      aws_vpc_security_group_egress_rule.obs_to_db.security_group_id == aws_security_group.obs.id
      && aws_vpc_security_group_egress_rule.obs_to_db.referenced_security_group_id == var.db_security_group_id
      && aws_vpc_security_group_egress_rule.obs_to_db.cidr_ipv4 == null
      && aws_vpc_security_group_egress_rule.obs_to_db.from_port == 5432
      && aws_vpc_security_group_egress_rule.obs_to_db.to_port == 5432
    )
    error_message = "The monitoring server may send to the database's security group on 5432 only."
  }
}

run "the_exporter_login_is_prepared_on_the_monitoring_server_only" {
  assert {
    condition = alltrue([
      for line in ["MONITOR_SECRET='test/monitor-db'", "DB_ADDRESS_PARAMETER='/test/db/address'", "EXPORTER_UID='65534'", "GRAFANA_UID='472'"] :
      contains(jsondecode(aws_ssm_document.stack["obs"].content).mainSteps[0].inputs.runCommand, line)
    ])
    error_message = "The monitoring server's document must prepare the exporter's login from its own secret and 20-data's address."
  }

  assert {
    # Before install.sh starts the containers: else the exporter never starts, or starts without its login
    condition = (
      index(jsondecode(aws_ssm_document.stack["obs"].content).mainSteps[0].inputs.runCommand, "  export COMPOSE_PROFILES=database # the exporter's service (compose.yaml)")
      < index(jsondecode(aws_ssm_document.stack["obs"].content).mainSteps[0].inputs.runCommand, "docker compose --project-name \"$PROJECT\" up --detach --force-recreate --remove-orphans")
    )
    error_message = "The exporter's login must be prepared before install.sh starts the containers."
  }

  assert {
    condition     = !strcontains(aws_ssm_document.stack["app"].content, "MONITOR_SECRET")
    error_message = "Only the monitoring server prepares the exporter's login."
  }
}

run "only_the_monitoring_server_reads_the_exporter_s_password_and_the_database_address" {
  assert {
    condition     = module.monitor_secret.name == "test/monitor-db"
    error_message = "The exporter's password must be in a secret of its own (the name db/set_app_password.py writes to)."
  }

  assert {
    condition = (
      aws_iam_role_policy.read_db_address.role == module.host.role_name
      && jsondecode(aws_iam_role_policy.read_db_address.policy).Statement[0].Action == "ssm:GetParameter"
      && jsondecode(aws_iam_role_policy.read_db_address.policy).Statement[0].Resource == "arn:aws:ssm:eu-north-1:123456789012:parameter/test/db/address"
    )
    error_message = "The monitoring server's role may read the database's address parameter, and nothing else of SSM's parameters."
  }
}

# --- Grafana reads CloudWatch ---------------------------------------------------------------

run "grafana_reads_lines_of_the_given_log_groups_only" {
  assert {
    condition     = aws_iam_role_policy.grafana_cloudwatch.role == module.host.role_name
    error_message = "The right belongs to the monitoring server's role: no key, and no other server gets it."
  }

  assert {
    # Every action that returns lines is in one statement, and that one names the groups
    condition = alltrue([
      for statement in jsondecode(aws_iam_role_policy.grafana_cloudwatch.policy).Statement :
      length(setintersection(toset(statement.Action), ["logs:StartQuery", "logs:GetLogEvents", "logs:FilterLogEvents", "logs:GetLogRecord", "logs:StartLiveTail"])) == 0
      || toset(statement.Resource) == toset([
        "arn:aws:logs:eu-north-1:123456789012:log-group:/test/app", "arn:aws:logs:eu-north-1:123456789012:log-group:/test/app:*",
        "arn:aws:logs:eu-north-1:123456789012:log-group:/test/database", "arn:aws:logs:eu-north-1:123456789012:log-group:/test/database:*",
      ])
    ])
    error_message = "Grafana may read the lines of exactly the log groups given to the module."
  }

  assert {
    condition     = anytrue([for statement in jsondecode(aws_iam_role_policy.grafana_cloudwatch.policy).Statement : contains(statement.Action, "logs:StartQuery")])
    error_message = "Without logs:StartQuery no log panel shows anything."
  }

  assert {
    # Named actions only, and none that changes anything (StopQuery ends a search that Grafana started)
    condition = alltrue(flatten([
      for statement in jsondecode(aws_iam_role_policy.grafana_cloudwatch.policy).Statement : [
        for action in statement.Action : can(regex("^(cloudwatch:(Get|List)[A-Za-z]+|pi:GetResourceMetrics|logs:(Get|Describe)[A-Za-z]+|logs:(Start|Stop)Query)$", action))
      ]
    ]))
    error_message = "Grafana only reads CloudWatch."
  }
}

run "grafana_reads_the_operating_system_s_figures_of_this_database_only" {
  assert {
    # pi:GetResourceMetrics also returns the load by statement, with the statement's text: no other database's
    condition = flatten([
      for statement in jsondecode(aws_iam_role_policy.grafana_cloudwatch.policy).Statement : statement.Resource
      if anytrue([for action in statement.Action : startswith(action, "pi:")])
    ]) == ["arn:aws:pi:eu-north-1:123456789012:metrics/rds/db-TEST0000000000000000000000"]
    error_message = "Grafana may ask Performance Insights about the given database, and no other."
  }

  assert {
    condition = (
      strcontains(local.obs_files["grafana/dashboards/database.json"], "DB_PERF_INSIGHTS('RDS', 'db-TEST0000000000000000000000', 'os.swap.in.avg')")
      && !strcontains(local.obs_files["grafana/dashboards/database.json"], "db_resource_id")
      && can(jsondecode(local.obs_files["grafana/dashboards/database.json"]))
    )
    error_message = "The Database dashboard must ask for the database whose ID the module got."
  }
}

run "rejects_a_pattern_as_database" {
  command = plan

  variables {
    db_resource_id = "*"
  }

  expect_failures = [var.db_resource_id]
}

run "rejects_the_database_s_name_instead_of_its_id" {
  command = plan

  variables {
    db_resource_id = "test-db" # CloudWatch answers "not authorized for this account", which points to the wrong cause
  }

  expect_failures = [var.db_resource_id]
}

run "grafana_may_only_send_to_its_two_topics" {
  assert {
    condition = (
      aws_iam_role_policy.grafana_alerts.role == module.host.role_name
      && jsondecode(aws_iam_role_policy.grafana_alerts.policy).Statement == [{
        Sid    = "SendAlertsAndTheHeartbeat"
        Effect = "Allow"
        Action = "sns:Publish"
        Resource = [
          "arn:aws:sns:eu-north-1:123456789012:test-alerts",
          "arn:aws:sns:eu-north-1:123456789012:test-heartbeat",
        ]
      }]
    )
    error_message = "The monitoring server may publish to the alerts topic and the heartbeat's topic, and nothing else."
  }
}

# --- The monitoring and the NAT server's own figures ------------------------------------------

run "the_monitoring_server_writes_figures_into_one_namespace_only" {
  assert {
    condition = (
      aws_iam_role_policy.own_metrics.role == module.host.role_name
      && jsondecode(aws_iam_role_policy.own_metrics.policy).Statement == [{
        Sid       = "WriteIntoThisNamespace"
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = "test/servers" } }
      }]
    )
    error_message = "The monitoring server may write metrics into its own namespace, and nothing else."
  }
}

run "each_measured_server_gets_the_agent_with_its_own_name" {
  assert {
    condition = (
      tolist(aws_ssm_association.server_metrics["obs"].targets[0].values) == tolist([module.host.instance_id])
      && tolist(aws_ssm_association.server_metrics["nat"].targets[0].values) == tolist(["i-0nat0000000000000"])
      && length(aws_ssm_association.server_metrics) == 2
    )
    error_message = "The agent must run on the monitoring and on the NAT server, and on no other."
  }

  assert {
    condition = alltrue([
      for server in ["obs", "nat"] : (
        strcontains(aws_ssm_document.server_metrics[server].content, base64encode(local.agent_settings[server]))
        && jsondecode(local.agent_settings[server]).metrics.namespace == "test/servers"
        && alltrue([for part in values(jsondecode(local.agent_settings[server]).metrics.metrics_collected) : part.append_dimensions == { Server = server }])
      )
    ])
    error_message = "Each server must report under its own name: two servers under one name would be one mixed line."
  }

  assert {
    condition = alltrue([
      for server in ["obs", "nat"] : (
        aws_ssm_association.server_metrics[server].document_version == aws_ssm_document.server_metrics[server].latest_version
        && aws_ssm_association.server_metrics[server].wait_for_success_timeout_seconds > 0
        && !strcontains(aws_ssm_document.server_metrics[server].content, "{{")
      )
    ])
    error_message = "The apply must run the newest document and wait for it, and SSM must find no parameter in it."
  }

  assert {
    # The script uses what the lines above it set
    condition = alltrue([
      for name in ["SETTINGS=", "AGENT_CTL=", "new="] : anytrue([
        for line in jsondecode(aws_ssm_document.server_metrics["nat"].content).mainSteps[0].inputs.runCommand : startswith(line, name)
      ])
    ])
    error_message = "The document must set every value that scripts/server_metrics.sh uses."
  }
}

run "rejects_a_pattern_as_namespace" {
  command = plan

  variables {
    metrics_namespace = "*"
  }

  expect_failures = [var.metrics_namespace]
}

# --- The heartbeat --------------------------------------------------------------------------

run "an_alarm_mails_when_the_heartbeat_stops" {
  assert {
    # The messages Grafana sent, not what was delivered: nobody subscribes to this topic
    condition = [
      for query in aws_cloudwatch_metric_alarm.silent.metric_query : [
        one(query.metric).namespace, one(query.metric).metric_name, one(query.metric).stat, tostring(one(query.metric).period),
        jsonencode(one(query.metric).dimensions),
      ] if query.id == "messages"
    ] == [["AWS/SNS", "NumberOfMessagesPublished", "Sum", "300", jsonencode({ TopicName = "test-heartbeat" })]]
    error_message = "The alarm must count the messages sent to the heartbeat's topic, per 5 minutes."
  }

  assert {
    # Less than one message in three periods in a row: a restart of Grafana takes a minute
    condition = (
      aws_cloudwatch_metric_alarm.silent.comparison_operator == "LessThanThreshold"
      && aws_cloudwatch_metric_alarm.silent.threshold == 1
      && aws_cloudwatch_metric_alarm.silent.evaluation_periods == 3
      && aws_cloudwatch_metric_alarm.silent.datapoints_to_alarm == 3
    )
    error_message = "The alarm must fire after 15 minutes without a single message, and not earlier."
  }

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.silent.actions_enabled
      && toset(aws_cloudwatch_metric_alarm.silent.alarm_actions) == toset(["arn:aws:sns:eu-north-1:123456789012:test-alerts"])
      && toset(aws_cloudwatch_metric_alarm.silent.ok_actions) == toset(["arn:aws:sns:eu-north-1:123456789012:test-alerts"])
    )
    error_message = "Silence and its end must go to the topic with the emails, not to the heartbeat's own."
  }

  assert {
    condition     = endswith(aws_cloudwatch_metric_alarm.silent.alarm_description, " What to do: https://example.com/runbooks/monitoring-silent.md")
    error_message = "The email must end with the link to its runbook."
  }
}

run "an_alarm_mails_before_the_monitoring_server_s_disk_is_full" {
  assert {
    # The figure is known by exactly these names. With any other the alarm would never have a value, and never ring
    condition = (
      aws_cloudwatch_metric_alarm.storage_low.namespace == "test/servers"
      && aws_cloudwatch_metric_alarm.storage_low.metric_name == "disk_used_percent"
      && aws_cloudwatch_metric_alarm.storage_low.dimensions == tomap({ Server = "obs", path = "/", fstype = "xfs" })
      && jsondecode(local.agent_settings["obs"]).metrics.metrics_collected.disk == {
        measurement       = ["used_percent"]
        resources         = ["/"]
        drop_device       = true
        append_dimensions = { Server = "obs" }
      }
    )
    error_message = "The alarm must read the figure that the monitoring server's agent sends."
  }

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.storage_low.comparison_operator == "GreaterThanThreshold"
      && aws_cloudwatch_metric_alarm.storage_low.threshold == 80
      && aws_cloudwatch_metric_alarm.storage_low.statistic == "Maximum"
      && aws_cloudwatch_metric_alarm.storage_low.period == 300
      && aws_cloudwatch_metric_alarm.storage_low.evaluation_periods == 2
      && aws_cloudwatch_metric_alarm.storage_low.datapoints_to_alarm == 2
    )
    error_message = "The alarm must fire above 80 % for two 5-minute values in a row."
  }

  assert {
    # At night the server is off and sends nothing: a full disk must not be reported as over
    condition     = aws_cloudwatch_metric_alarm.storage_low.treat_missing_data == "ignore"
    error_message = "While the server is off the alarm must keep its state."
  }

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.storage_low.actions_enabled
      && toset(aws_cloudwatch_metric_alarm.storage_low.alarm_actions) == toset(["arn:aws:sns:eu-north-1:123456789012:test-alerts"])
      && toset(aws_cloudwatch_metric_alarm.storage_low.ok_actions) == toset(["arn:aws:sns:eu-north-1:123456789012:test-alerts"])
      && endswith(aws_cloudwatch_metric_alarm.storage_low.alarm_description, " What to do: https://example.com/runbooks/monitoring-storage-low.md")
    )
    error_message = "The alarm and its end must be mailed, with the link to the runbook."
  }
}

run "a_server_that_is_off_is_silence_in_working_hours_only" {
  assert {
    # A topic without messages has no figures at all, which must count as 0
    condition = {
      for query in aws_cloudwatch_metric_alarm.silent.metric_query : query.id => query.expression if query.id != "messages"
      } == {
      filled     = "FILL(messages, 0)"
      heartbeats = "IF(DAY(filled) < 6 AND HOUR(filled) >= 6 AND HOUR(filled) < 18, filled, filled / 0)"
    }
    error_message = "Monday to Friday from 06:00 to 18:00 UTC no message must count as 0; at any other time there must be no value (a division by 0)."
  }

  assert {
    condition     = [for query in aws_cloudwatch_metric_alarm.silent.metric_query : query.id if query.return_data == true] == ["heartbeats"]
    error_message = "The alarm must judge the figure that knows the working hours."
  }

  assert {
    # Counted as healthy, the evening would mail an OK in the middle of a failure; counted as bad, every evening would ring
    condition     = aws_cloudwatch_metric_alarm.silent.treat_missing_data == "ignore"
    error_message = "Outside the working hours the alarm must keep its state."
  }
}

# The plan prints the documents, and the pipeline's log is public: a compressed account number would pass its filter
run "the_alert_files_reach_the_server_without_the_account_s_number" {
  assert {
    condition = alltrue([
      for name in ["rules", "notifications"] : strcontains(
        aws_ssm_document.stack["obs"].content,
        base64gzip(file("files/obs/alerting/${name}.json")),
      )
    ])
    error_message = "Both alert files must be in the monitoring server's document."
  }

  assert {
    condition     = alltrue([for path, content in local.obs_files : !strcontains(content, "123456789012")])
    error_message = "No file may hold the account's number: the server puts the topic's address together (scripts/alerts_topic.sh)."
  }

  # After "new" is made, and before install.sh moves the folder and starts Grafana
  assert {
    condition = (
      length(regexall("(?s)new=.*ALERTS_TOPIC='test-alerts'.*HEARTBEAT_TOPIC='test-heartbeat'.*get-caller-identity.*mv ..[$]new", aws_ssm_document.stack["obs"].content)) == 1
      && !strcontains(aws_ssm_document.stack["app"].content, "_TOPIC")
    )
    error_message = "The monitoring server (only) must write the addresses of both topics before its containers start."
  }
}

run "rejects_the_topic_s_full_address" {
  command = plan

  variables {
    alerts_topic_name = "arn:aws:sns:eu-north-1:123456789012:test-alerts"
  }

  expect_failures = [var.alerts_topic_name]
}

run "rejects_a_pattern_as_log_group" {
  command = plan

  variables {
    grafana_log_groups = ["/test/app", "/test/*"]
  }

  expect_failures = [var.grafana_log_groups]
}

run "grafana_s_data_sources_are_filled_in" {
  assert {
    condition = (
      strcontains(local.obs_files["grafana/provisioning/datasources/files.yaml"], "url: http://127.0.0.1:9090\n")
      && strcontains(local.obs_files["grafana/provisioning/datasources/files.yaml"], "defaultRegion: eu-north-1\n")
      && strcontains(local.obs_files["grafana/provisioning/datasources/files.yaml"], "url: http://127.0.0.1:3200\n")
      && strcontains(local.obs_files["compose.yaml"], "GF_SERVER_HTTP_PORT: \"3000\"\n")
    )
    error_message = "Grafana must ask Prometheus on the server's port, CloudWatch in this region, and listen on the port the tunnel uses."
  }

  assert {
    condition = (
      strcontains(local.obs_files["grafana/provisioning/datasources/files.yaml"], "    user: shop_monitor\n")
      && strcontains(local.obs_files["grafana/provisioning/datasources/files.yaml"], "      database: shop\n")
      && strcontains(local.obs_files["grafana/provisioning/datasources/files.yaml"], "$__file{/run/secrets/db-password}")
      && strcontains(local.obs_files["compose.yaml"], "- /etc/datasite/postgres-exporter/grafana-password:/run/secrets/db-password:ro\n")
    )
    error_message = "Grafana must log in to the database as the monitoring login, with the password from the file that the server writes."
  }
}

run "documents_fit_into_ssm" {
  # CreateDocument refuses more than 64 KB, which only an apply would show
  assert {
    condition     = alltrue([for key in ["obs", "app"] : length(aws_ssm_document.stack[key].content) < 64000])
    error_message = "A document is close to SSM's limit of 64 KB (its files are compressed already)."
  }
}

run "each_server_s_containers_log_into_their_own_group" {
  assert {
    condition = (
      strcontains(local.obs_files["compose.yaml"], "awslogs-group: /datasite/obs")
      && strcontains(local.app_files["compose.yaml"], "awslogs-group: /test/agents")
      && alltrue([for key in ["obs", "app"] : strcontains(local.documents[key].files["compose.yaml"], "awslogs-region: eu-north-1")])
    )
    error_message = "The monitoring server's containers must write to its group, the app server's to the agents' group, in this region."
  }

  assert {
    condition     = module.obs_logs.name == "/datasite/obs" && module.obs_logs.retention_days == 14
    error_message = "The monitoring server's group must exist here and keep its lines 14 days."
  }

  assert {
    condition     = module.obs_logs.writer_role_name == module.host.role_name
    error_message = "Only the monitoring server's role may write into its group."
  }
}

run "the_collector_sends_to_the_monitoring_server" {
  assert {
    condition     = strcontains(local.app_files["config.alloy"], "url = \"http://10.30.11.20:9090/api/v1/write\"")
    error_message = "Alloy must send to Prometheus on the monitoring server's private address."
  }

  assert {
    condition     = output.prometheus_address == "10.30.11.20:9090"
    error_message = "The app must get the address that Alloy sends to: host and port, without http://."
  }
}

run "each_server_gets_its_own_configuration" {
  assert {
    condition     = tolist(aws_ssm_association.stack["obs"].targets[0].values) == tolist([module.host.instance_id])
    error_message = "The monitoring stack must run on the monitoring server."
  }

  assert {
    condition     = tolist(aws_ssm_association.stack["app"].targets[0].values) == tolist([var.app_instance_id])
    error_message = "The collector must run on the app server."
  }

  assert {
    condition     = alltrue([for key in ["obs", "app"] : aws_ssm_association.stack[key].document_version == aws_ssm_document.stack[key].latest_version])
    error_message = "An association must follow the newest version of its document, or a changed file never reaches the server."
  }

  assert {
    condition     = alltrue([for key in ["obs", "app"] : aws_ssm_association.stack[key].wait_for_success_timeout_seconds > 0])
    error_message = "The apply must wait for the servers, so a broken configuration fails it."
  }
}

run "documents_contain_no_parameter_syntax" {
  # SSM reads {{ }} as a document parameter: CreateDocument fails, or the text is replaced
  assert {
    condition     = alltrue([for key in ["obs", "app"] : !strcontains(aws_ssm_document.stack[key].content, "{{")])
    error_message = "A document contains {{ }}; SSM would read it as a parameter."
  }
}

run "files_go_into_linux_folders_from_any_computer" {
  # dirname() returns "grafana\dashboards" on Windows: an apply from there would write the wrong folders
  assert {
    condition = (
      local.directory["grafana/dashboards/host.json"] == "grafana/dashboards"
      && local.directory["grafana/provisioning/datasources/files.yaml"] == "grafana/provisioning/datasources"
      && local.directory["loadgen/shop.js"] == "loadgen"
      && local.directory["compose.yaml"] == "."
    )
    error_message = "Each file's folder must be its path up to the last /, with / as separator."
  }
}

run "rejects_a_reserved_document_prefix" {
  command = plan

  variables {
    document_prefix = "aws-datasite"
  }

  expect_failures = [var.document_prefix]
}

run "rejects_an_image_without_digest" {
  command = plan

  variables {
    images = {
      prometheus = "prom/prometheus:latest"
      grafana    = "grafana/grafana:13.3.2@sha256:81556409ba48b2b922e0adb69a2511337d8ba7578f11962eefa6149a2d815101"
      alloy      = "grafana/alloy:v1.22.0@sha256:9acc2529bc1edb7f5b2bd801dd8334ebc80c158e3a9e5526ecd7c9a273d43189"
      k6         = "grafana/k6:2.4.0@sha256:d41bb79cd8de5a7ad619b53570e3712633e8bff0937010a5c6c57a4747e7a276"

      postgres_exporter = "prometheuscommunity/postgres-exporter:v0.21.1@sha256:3b8e05a84282cd1199ad2fb6c66f362738bf4c68c1547d8f4226a34a7dd6d8d7"
      tempo             = "grafana/tempo:3.1.2@sha256:9864b014568ad47fb5e8aab0a7b177c93fd4c0de73d80b2d7375a17cf0b0a731"
    }
  }

  expect_failures = [var.images]
}

run "background_traffic_reports_to_the_monitoring_server" {
  assert {
    condition     = strcontains(output.app_compose, "\n  traffic:\n") && strcontains(output.app_compose, "PROFILE: background")
    error_message = "With a rate above 0, the app server must run the background traffic."
  }

  assert {
    condition = (
      strcontains(output.app_compose, "K6_OTEL_HTTP_EXPORTER_ENDPOINT: 10.30.11.20:9090\n")
      && strcontains(output.app_compose, "K6_OTEL_HTTP_EXPORTER_URL_PATH: /api/v1/otlp/v1/metrics\n")
    )
    error_message = "k6 must send to Prometheus' OpenTelemetry receiver on the monitoring server (host and port, no scheme)."
  }

  assert {
    condition     = strcontains(output.app_compose, "RATE: \"1.5\"\n")
    error_message = "The traffic must use the rate given to the module."
  }

  assert {
    condition = (
      local.app_files["loadgen/shop.js"] == file("../../../loadgen/shop.js")
      && local.app_files["loadgen/profiles.json"] == file("../../../loadgen/profiles.json")
    )
    error_message = "The traffic files must reach the app server unchanged (not rendered as templates)."
  }
}

run "no_background_traffic_at_rate_zero" {
  variables {
    background_rate = 0
  }

  assert {
    condition     = !strcontains(output.app_compose, "traffic:") && strcontains(output.app_compose, "\n  alloy:\n")
    error_message = "Rate 0 must remove the traffic container and keep the collector."
  }
}

run "rejects_background_traffic_without_its_files" {
  command = plan

  variables {
    loadgen_files = {}
  }

  expect_failures = [var.background_rate]
}

run "rejects_a_background_rate_that_is_a_load_test" {
  command = plan

  variables {
    background_rate = 20
  }

  expect_failures = [var.background_rate]
}

# --- Load tests ---------------------------------------------------------------------------

run "a_load_test_may_choose_every_profile_but_the_background" {
  assert {
    condition = (
      toset(jsondecode(aws_ssm_document.loadtest[0].content).parameters.Profile.allowedValues)
      == setsubtract(toset(keys(jsondecode(var.loadgen_files["profiles.json"]).profiles)), ["background"])
    )
    error_message = "A load test may run every profile of profiles.json except the always-on background traffic."
  }
}

run "a_load_test_may_choose_one_endpoint_or_all" {
  assert {
    condition = (
      toset(jsondecode(aws_ssm_document.loadtest[0].content).parameters.Endpoint.allowedValues)
      == setunion(toset(keys(jsondecode(var.loadgen_files["profiles.json"]).endpoints)), ["all"])
      && jsondecode(aws_ssm_document.loadtest[0].content).parameters.Endpoint.default == "all"
    )
    error_message = "A load test may run the profile's whole mix (the default) or one endpoint of profiles.json."
  }
}

run "the_load_test_script_gets_exactly_the_documented_parameters" {
  # A {{ Name }} without a parameter fails the document; a parameter without a {{ Name }} does nothing
  assert {
    condition = (
      toset(flatten(regexall("[{][{] ([A-Za-z]+) [}][}]", file("${path.module}/scripts/loadtest.sh"))))
      == toset(keys(jsondecode(aws_ssm_document.loadtest[0].content).parameters))
    )
    error_message = "The parameters of the load-test document and the {{ Name }} values in loadtest.sh must be the same."
  }

  assert {
    condition = alltrue([
      for name, parameter in jsondecode(aws_ssm_document.loadtest[0].content).parameters :
      can(parameter.allowedValues) || can(regex("^[\\^].*[$]$", parameter.allowedPattern))
    ])
    error_message = "Every parameter must be checked as a whole (allowedValues, or a pattern from ^ to $): the script puts them in quotes."
  }
}

run "a_load_test_holds_the_deploy_lock_and_fits_the_pipeline_session" {
  assert {
    condition = (
      contains(jsondecode(aws_ssm_document.loadtest[0].content).mainSteps[0].inputs.runCommand, "LOCK_FILE='/run/shop-deploy.lock'")
      && contains(jsondecode(aws_ssm_document.loadtest[0].content).mainSteps[0].inputs.runCommand, "MAX_SECONDS='3000'")
    )
    error_message = "A load test must hold the deploy script's lock and last at most 50 minutes."
  }
}

run "rejects_a_load_test_longer_than_the_pipeline_session" {
  command = plan

  variables {
    loadtest_max_minutes = 60
  }

  expect_failures = [var.loadtest_max_minutes]
}

run "no_load_test_without_the_traffic_files" {
  command = plan

  variables {
    loadgen_files   = {}
    background_rate = 0
  }

  assert {
    condition     = length(aws_ssm_document.loadtest) == 0
    error_message = "Without profiles there is nothing to run."
  }
}
