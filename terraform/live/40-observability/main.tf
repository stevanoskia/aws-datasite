# 40-observability: the monitoring server and the collector on the app server. Applied by the CI pipeline.
#
#   data.network    reads the outputs of 10-network (subnet, app security group)
#   data.app        reads the outputs of 30-app (the app server)
#   data.db         the database's security group and the database itself (20-data), found by their names: the exporter
#                   gets a way in, and Grafana asks Performance Insights for the database by its resource ID
#   module.obs      monitoring server (Prometheus, Tempo, the database exporter, and Grafana, which also reads CloudWatch and
#                   mails its alerts through the topic of 00-bootstrap) and,
#                   on the app server, the collector (Alloy) and the background traffic (k6 with loadgen/: a change there
#                   is applied through this stack). Also the alarms in CloudWatch that mail when Grafana falls silent or this
#                   server's disk fills up,
#                   and the CloudWatch agent on the monitoring and the NAT server, which sends their figures
#   aws_ssm_parameter.prometheus_address  where the app finds Prometheus (its banner, ADR-0014)
#   aws_ssm_parameter.traces_address      where the app sends the steps of its requests (ADR-0015)
#   module.schedule weekdays 07:00-19:00 only, like the app server

data "terraform_remote_state" "network" {
  backend = "s3"

  config = {
    bucket = var.state_bucket
    key    = "10-network/terraform.tfstate"
    region = var.region
  }
}

data "terraform_remote_state" "app" {
  backend = "s3"

  config = {
    bucket = var.state_bucket
    key    = "30-app/terraform.tfstate"
    region = var.region
  }
}

# Made by 20-data (module rds-postgres). Found by name, so that 20-data needs no new output (a new output of a lower
# stack can only be read after its own apply: a second push)
data "aws_security_group" "db" {
  name   = "${var.project}-db"
  vpc_id = data.terraform_remote_state.network.outputs.vpc_id
}

# For its resource ID, which a recreated database gets anew: the next plan of this stack then changes the dashboard and
# Grafana's right
data "aws_db_instance" "db" {
  db_instance_identifier = "${var.project}-db"
}

# The boundary is created by 00-bootstrap; every role this stack creates must carry it
data "aws_iam_policy" "boundary" {
  name = "${var.project}-boundary"
}

module "obs" {
  source = "../../modules/observability"

  name_prefix              = var.project
  document_prefix          = "datasite" # SSM document names that start with "aws" are reserved
  vpc_id                   = data.terraform_remote_state.network.outputs.vpc_id
  subnet_id                = data.terraform_remote_state.network.outputs.app_subnet_ids[var.instance_az_index]
  app_security_group_id    = data.terraform_remote_state.network.outputs.app_security_group_id
  app_instance_id          = data.terraform_remote_state.app.outputs.app_instance_id
  nat_instance_id          = data.terraform_remote_state.network.outputs.nat_instance_id
  metrics_namespace        = "aws-datasite/servers" # the NAT server's right to write there is made by 10-network
  agents_log_group         = "/datasite/agents"     # made by 30-app, which owns the app server's rights
  db_security_group_id     = data.aws_security_group.db.id
  db_address_parameter     = "/datasite/db/address" # made by 20-data
  db_resource_id           = data.aws_db_instance.db.resource_id
  permissions_boundary_arn = data.aws_iam_policy.boundary.arn

  # What the dashboards search: the app's log (made by 30-app) and the database's (made by 20-data)
  grafana_log_groups = ["/datasite/app", "/aws/rds/instance/${var.project}-db/postgresql"]

  alerts_topic_name = "${var.project}-alerts" # made by 00-bootstrap, with the email subscription
  runbooks_url      = "https://github.com/stevanoskia/aws-datasite/blob/main/docs/runbooks"

  background_rate = var.background_rate
  loadgen_files   = { for name in fileset("${path.module}/../../../loadgen", "*.{js,json}") : name => file("${path.module}/../../../loadgen/${name}") }
}

# For the app, which asks Prometheus for the level of its banner. The app server reads it when it starts a version
resource "aws_ssm_parameter" "prometheus_address" {
  name        = "/datasite/obs/prometheus" # names that start with "aws" are reserved by AWS
  description = "Private address and port of Prometheus"
  type        = "String"
  value       = module.obs.prometheus_address
}

# The same for Tempo
resource "aws_ssm_parameter" "traces_address" {
  name        = "/datasite/obs/traces"
  description = "Private address and port on which Tempo takes traces (OpenTelemetry over HTTP)"
  type        = "String"
  value       = module.obs.traces_address
}

module "schedule" {
  source = "../../modules/scheduler"

  name_prefix              = var.project
  name                     = "obs"
  instance_ids             = [module.obs.instance_id]
  permissions_boundary_arn = data.aws_iam_policy.boundary.arn
}
