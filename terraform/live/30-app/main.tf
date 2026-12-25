# 30-app: the app server. Applied by the CI pipeline.
#
#   data.network       reads the outputs of 10-network (subnet, security group)
#   module.app_host    private server with Docker
#   module.db_secret   the app's database password, readable by this server only
#   module.migrate_secret  the migration login's password, readable by this server only
#   module.deploy      image registry and the fixed deploy and migrate scripts (ADR-0008)
#   module.*_logs      CloudWatch log groups the app server writes to: the app, and the agents next to it (ADR-0012)
#   module.schedule    weekdays 07:00-19:00 only
#   module.size_snapshot   runs the deploy module's snapshot script every weekday evening, before the servers stop (ADR-0005)
#   module.daily_upkeep    runs its upkeep script every weekday morning: stored sales, ratings and lists of top products (ADR-0005)

data "terraform_remote_state" "network" {
  backend = "s3"

  config = {
    bucket = var.state_bucket
    key    = "10-network/terraform.tfstate"
    region = var.region
  }
}

# The boundary is created by 00-bootstrap; every role this stack creates must carry it
data "aws_iam_policy" "boundary" {
  name = "${var.project}-boundary"
}

module "app_host" {
  source = "../../modules/docker-host"

  name_prefix              = var.project
  name                     = "app"
  subnet_id                = data.terraform_remote_state.network.outputs.app_subnet_ids[var.instance_az_index]
  security_group_id        = data.terraform_remote_state.network.outputs.app_security_group_id
  permissions_boundary_arn = data.aws_iam_policy.boundary.arn
}

# Filled by db/set_app_password.py
module "db_secret" {
  source = "../../modules/app-secret"

  name_prefix      = var.project
  name             = "app-db"
  description      = "Database login of the app, set by db/set_app_password.py"
  reader_role_name = module.app_host.role_name
  reader_role_arn  = module.app_host.role_arn
}

# Filled by db/set_app_password.py --role shop_migrate
module "migrate_secret" {
  source = "../../modules/app-secret"

  name_prefix      = var.project
  name             = "migrate-db"
  description      = "Migration login (owns the tables), set by db/set_app_password.py"
  reader_role_name = module.app_host.role_name
  reader_role_arn  = module.app_host.role_arn
}

module "deploy" {
  source = "../../modules/app-deploy"

  name_prefix                  = var.project
  document_prefix              = "datasite" # SSM document names that start with "aws" are reserved
  host_role_name               = module.app_host.role_name
  db_address_parameter         = "/datasite/db/address"     # made by 20-data
  prometheus_address_parameter = "/datasite/obs/prometheus" # made by 40-observability, which may not exist yet
  traces_address_parameter     = "/datasite/obs/traces"     # the same
  app_secret_name              = module.db_secret.name
  migrate_secret_name          = module.migrate_secret.name
  log_group_name               = module.app_logs.name
  agents_project               = "datasite-agents" # started by 40-observability
  generated_data_end           = jsondecode(file("${path.module}/../../../loadgen/profiles.json")).data.last_day
}

# The app's own output: kept as long as the project runs
module "app_logs" {
  source = "../../modules/log-group"

  name             = "/datasite/app" # names that start with "aws" are AWS's own
  retention_days   = 90
  writer_role_name = module.app_host.role_name
}

# The collector and the background traffic on the same server (written by 40-observability's containers)
module "agent_logs" {
  source = "../../modules/log-group"

  name             = "/datasite/agents"
  retention_days   = 14
  writer_role_name = module.app_host.role_name
}

module "schedule" {
  source = "../../modules/scheduler"

  name_prefix              = var.project
  name                     = "app"
  instance_ids             = [module.app_host.instance_id]
  permissions_boundary_arn = data.aws_iam_policy.boundary.arn
}

# Before the stop at 19:00: the evening stop sets the database's counters back to zero
module "size_snapshot" {
  source = "../../modules/scheduled-command"

  name_prefix              = var.project
  name                     = "size-snapshot"
  document_name            = module.deploy.snapshot_document_name
  instance_id              = module.app_host.instance_id
  cron                     = "cron(30 18 ? * MON-FRI *)"
  permissions_boundary_arn = data.aws_iam_policy.boundary.arn
}

# After the start at 07:00: the database restarts once more in the first minutes, and after a weekend it makes a backup until about 07:08
module "daily_upkeep" {
  source = "../../modules/scheduled-command"

  name_prefix              = var.project
  name                     = "daily-upkeep"
  document_name            = module.deploy.upkeep_document_name
  instance_id              = module.app_host.instance_id
  cron                     = "cron(20 7 ? * MON-FRI *)"
  permissions_boundary_arn = data.aws_iam_policy.boundary.arn
}
