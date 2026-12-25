# How a new version of the app reaches the app server:
#
#   pipeline ──push──> image registry (ECR) <──pull── app server
#   pipeline ──SSM Run Command "deploy" (one input: the commit)──> app server: check database, start, test, else roll back
#   pipeline ──SSM Run Command "migrate" (apply role only, after an approval)──> app server: run the migrations
#   pipeline ──SSM Run Command "banner" (one input: maintenance or automatic)──> app server: switch the maintenance banner
#   schedule ──SSM Run Command "snapshot" (no input)──> app server: save the sizes of the tables and indexes, every evening
#   schedule ──SSM Run Command "upkeep" (no input)──> app server: calculate the stored sales, ratings and lists again, every morning
#
# The scripts are fixed here; the pipeline can only choose the version, and one of two words for the banner. The server's rights to pull images and
# read the addresses of the database, of Prometheus and for the traces are added to its role.

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

locals {
  region    = data.aws_region.current.region
  arn_end   = "${local.region}:${data.aws_caller_identity.current.account_id}"
  container = "${var.name_prefix}-app"

  # Values for the scripts, put in front of them as shell variables
  settings = {
    REPOSITORY           = aws_ecr_repository.app.repository_url
    REGION               = local.region
    DB_ADDRESS_PARAMETER = var.db_address_parameter
    STATE                = "/etc/shop"
    RUN_DIR              = "/run"  # in memory: gone after a restart
    APP_UID              = "10001" # the user the app's image runs as
    CONTAINER            = local.container
    PORT                 = tostring(var.app_port)
    LOG_GROUP            = var.log_group_name # the app's output goes to CloudWatch Logs
  }

  scripts = {
    deploy = merge(local.settings, {
      APP_SECRET                   = var.app_secret_name
      PROMETHEUS_ADDRESS_PARAMETER = var.prometheus_address_parameter
      TRACES_ADDRESS_PARAMETER     = var.traces_address_parameter
    })
    migrate = merge(local.settings, {
      MIGRATE_SECRET = var.migrate_secret_name
      AGENTS_PROJECT = var.agents_project # its background traffic pauses during a migration
    })
  }

  snapshot_settings = {
    REPOSITORY           = local.settings.REPOSITORY
    REGION               = local.settings.REGION
    DB_ADDRESS_PARAMETER = local.settings.DB_ADDRESS_PARAMETER
    STATE                = local.settings.STATE
    RUN_DIR              = local.settings.RUN_DIR
    MIGRATE_SECRET       = var.migrate_secret_name # its login owns the size history
  }

  # Seconds the upkeep waits at most: for a deploy that is running, and for each of its steps
  upkeep_waits = { lock = 600, step = 300 }
  upkeep_settings = merge(local.snapshot_settings, {
    AGENTS_PROJECT = var.agents_project # its background traffic pauses meanwhile
    DATA_END       = var.generated_data_end
    LOCK_WAIT      = tostring(local.upkeep_waits.lock)
    STEP_TIMEOUT   = tostring(local.upkeep_waits.step)
  })

  banner_settings = {
    STATE = local.settings.STATE
    PORT  = local.settings.PORT
  }
}

# --- Image registry -------------------------------------------------------------------------

resource "aws_ecr_repository" "app" {
  name                 = "${var.name_prefix}/app"
  image_tag_mutability = "IMMUTABLE" # a version, once pushed, is never replaced: a rollback gets exactly what was tested

  image_scanning_configuration {
    scan_on_push = true # known vulnerabilities of the system packages (basic scanning, free)
  }

  force_delete = true # the images can be built again from Git; a destroy must not be blocked by them
}

resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name

  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the newest images only"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = var.images_to_keep }
      action       = { type = "expire" }
    }]
  })
}

# --- Rights of the app server ---------------------------------------------------------------

resource "aws_iam_role_policy" "host" {
  name = "pull-images-read-db-address"
  role = var.host_role_name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "LogInToTheRegistry"
        Effect   = "Allow"
        Action   = "ecr:GetAuthorizationToken"
        Resource = "*" # this action has no resource
      },
      {
        Sid      = "PullFromThisRepository"
        Effect   = "Allow"
        Action   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
        Resource = aws_ecr_repository.app.arn
      },
      {
        Sid    = "ReadTheAddresses"
        Effect = "Allow"
        Action = "ssm:GetParameter"
        Resource = [
          for name in [var.db_address_parameter, var.prometheus_address_parameter, var.traces_address_parameter] : "arn:aws:ssm:${local.arn_end}:parameter${name}"
        ]
      },
    ]
  })
}

# --- The fixed scripts ----------------------------------------------------------------------

resource "aws_ssm_document" "this" {
  for_each = local.scripts

  name            = "${var.document_prefix}-${each.key}"
  document_type   = "Command"
  document_format = "JSON"

  content = jsonencode({
    schemaVersion = "2.2"
    description   = "${each.key} a version of the app (fixed script, see terraform/modules/app-deploy/scripts)"
    parameters = {
      ImageTag = {
        type           = "String"
        description    = "Git commit of the version"
        allowedPattern = "^[0-9a-f]{40}$"
      }
    }
    mainSteps = [{
      action = "aws:runShellScript"
      name   = each.key
      inputs = {
        timeoutSeconds = "900"
        runCommand = concat(
          ["#!/bin/bash"],
          [for name, value in each.value : "${name}='${value}'"],
          split("\n", trimspace(file("${path.module}/scripts/${each.key}.sh"))),
        )
      }
    }]
  })
}

# The maintenance banner: its own document, because it takes a word and not a version
resource "aws_ssm_document" "banner" {
  name            = "${var.document_prefix}-banner"
  document_type   = "Command"
  document_format = "JSON"

  content = jsonencode({
    schemaVersion = "2.2"
    description   = "Switches the maintenance banner of the shop's pages (fixed script, see terraform/modules/app-deploy/scripts)"
    parameters = {
      Mode = {
        type          = "String"
        description   = "maintenance: on, for 12 hours at most; automatic: the alerts decide"
        allowedValues = ["maintenance", "automatic"]
      }
    }
    mainSteps = [{
      action = "aws:runShellScript"
      name   = "banner"
      inputs = {
        timeoutSeconds = "120"
        runCommand = concat(
          ["#!/bin/bash"],
          [for name, value in local.banner_settings : "${name}='${value}'"],
          split("\n", trimspace(file("${path.module}/scripts/banner.sh"))),
        )
      }
    }]
  })
}

# The daily size snapshot: no input at all. A schedule runs it (module scheduled-command), not the pipeline
resource "aws_ssm_document" "snapshot" {
  name            = "${var.document_prefix}-snapshot"
  document_type   = "Command"
  document_format = "JSON"

  content = jsonencode({
    schemaVersion = "2.2"
    description   = "Saves the size and the use of every table and index (fixed script, see terraform/modules/app-deploy/scripts)"
    mainSteps = [{
      action = "aws:runShellScript"
      name   = "snapshot"
      inputs = {
        timeoutSeconds = "300"
        runCommand = concat(
          ["#!/bin/bash"],
          [for name, value in local.snapshot_settings : "${name}='${value}'"],
          split("\n", trimspace(file("${path.module}/scripts/snapshot.sh"))),
        )
      }
    }]
  })
}

# The daily upkeep: no input either, a schedule runs it. If SSM had to end the script, the background traffic would stay away: the time is
# longer than all of the script's own limits together
resource "aws_ssm_document" "upkeep" {
  name            = "${var.document_prefix}-upkeep"
  document_type   = "Command"
  document_format = "JSON"

  content = jsonencode({
    schemaVersion = "2.2"
    description   = "Calculates the stored sales, ratings and lists of top products again (fixed script, see terraform/modules/app-deploy/scripts)"
    mainSteps = [{
      action = "aws:runShellScript"
      name   = "upkeep"
      inputs = {
        timeoutSeconds = "2700"
        runCommand = concat(
          ["#!/bin/bash"],
          [for name, value in local.upkeep_settings : "${name}='${value}'"],
          split("\n", trimspace(file("${path.module}/scripts/upkeep.sh"))),
        )
      }
    }]
  })
}
