# Offline tests: the AWS provider is mocked, so nothing is created and no login is needed.
# The scripts themselves are tested in scripts/tests/test_deploy_scripts.py.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_region" {
    defaults = { region = "eu-north-1" }
  }
  mock_resource "aws_ecr_repository" {
    defaults = {
      arn            = "arn:aws:ecr:eu-north-1:123456789012:repository/test/app"
      repository_url = "123456789012.dkr.ecr.eu-north-1.amazonaws.com/test/app"
    }
  }
}

variables {
  name_prefix          = "test"
  document_prefix      = "testshop"
  host_role_name       = "test-app"
  db_address_parameter = "/test/db/address"
  app_secret_name      = "test/app-db"

  prometheus_address_parameter = "/test/obs/prometheus"
  traces_address_parameter     = "/test/obs/traces"
  migrate_secret_name          = "test/migrate-db"
  log_group_name               = "/test/app"
  agents_project               = "test-agents"
  generated_data_end           = "2026-11-01"
}

run "the_app_s_output_goes_to_its_log_group" {
  assert {
    condition     = contains(jsondecode(aws_ssm_document.this["deploy"].content).mainSteps[0].inputs.runCommand, "LOG_GROUP='/test/app'")
    error_message = "The deploy script must get the log group that the app's container writes to."
  }
}

run "a_version_is_never_replaced" {
  assert {
    condition     = aws_ecr_repository.app.image_tag_mutability == "IMMUTABLE"
    error_message = "Image tags must be immutable: a rollback must get exactly what was tested."
  }

  assert {
    condition     = aws_ecr_repository.app.image_scanning_configuration[0].scan_on_push
    error_message = "Images must be scanned when they are pushed."
  }
}

run "the_only_input_is_a_commit" {
  assert {
    condition = alltrue([
      for document in aws_ssm_document.this :
      keys(jsondecode(document.content).parameters) == ["ImageTag"]
      && jsondecode(document.content).parameters.ImageTag.allowedPattern == "^[0-9a-f]{40}$"
    ])
    error_message = "A document takes something other than a commit as input: that input would end up in a shell script."
  }

  assert {
    condition     = toset(keys(aws_ssm_document.this)) == toset(["deploy", "migrate"])
    error_message = "Exactly the deploy and the migrate document are expected."
  }
}

run "the_banner_s_only_input_is_one_of_two_words" {
  assert {
    condition = (
      jsondecode(aws_ssm_document.banner.content).parameters.Mode.allowedValues == ["maintenance", "automatic"]
      && keys(jsondecode(aws_ssm_document.banner.content).parameters) == ["Mode"]
    )
    error_message = "The banner's document must take the two words only: its input ends up in a shell script."
  }

  assert {
    condition = (
      aws_ssm_document.banner.name == "testshop-banner"
      && jsondecode(aws_ssm_document.banner.content).mainSteps[0].inputs.runCommand[0] == "#!/bin/bash"
      && contains(jsondecode(aws_ssm_document.banner.content).mainSteps[0].inputs.runCommand, "set -euo pipefail")
      && length(setintersection(jsondecode(aws_ssm_document.banner.content).mainSteps[0].inputs.runCommand, ["STATE='/etc/shop'", "PORT='8000'"])) == 2
      && !strcontains(aws_ssm_document.banner.content, "secret")
    )
    error_message = "The banner's document must carry the name the deploy user may run, run in bash, stop at the first error, know the folder and the port, and no secret."
  }
}

run "the_size_snapshot_takes_no_input_and_gets_what_it_needs" {
  assert {
    condition     = !can(jsondecode(aws_ssm_document.snapshot.content).parameters)
    error_message = "The snapshot's document must take no input: only the schedule runs it."
  }

  assert {
    condition = (
      aws_ssm_document.snapshot.name == "testshop-snapshot"
      && jsondecode(aws_ssm_document.snapshot.content).mainSteps[0].inputs.runCommand[0] == "#!/bin/bash"
      && contains(jsondecode(aws_ssm_document.snapshot.content).mainSteps[0].inputs.runCommand, "set -euo pipefail")
      && length(setintersection(jsondecode(aws_ssm_document.snapshot.content).mainSteps[0].inputs.runCommand, [
        "REPOSITORY='123456789012.dkr.ecr.eu-north-1.amazonaws.com/test/app'",
        "REGION='eu-north-1'",
        "DB_ADDRESS_PARAMETER='/test/db/address'",
        "STATE='/etc/shop'",
        "RUN_DIR='/run'",
        "MIGRATE_SECRET='test/migrate-db'",
      ])) == 6
      && !strcontains(aws_ssm_document.snapshot.content, "test/app-db")
    )
    error_message = "The snapshot's document must run in bash, stop at the first error, and know the image, the database and the migration login (not the app's)."
  }
}

run "the_daily_upkeep_takes_no_input_and_gets_what_it_needs" {
  assert {
    condition     = !can(jsondecode(aws_ssm_document.upkeep.content).parameters)
    error_message = "The upkeep's document must take no input: only the schedule runs it."
  }

  assert {
    condition = (
      aws_ssm_document.upkeep.name == "testshop-upkeep"
      && jsondecode(aws_ssm_document.upkeep.content).mainSteps[0].inputs.runCommand[0] == "#!/bin/bash"
      && contains(jsondecode(aws_ssm_document.upkeep.content).mainSteps[0].inputs.runCommand, "set -euo pipefail")
      && length(setintersection(jsondecode(aws_ssm_document.upkeep.content).mainSteps[0].inputs.runCommand, [
        "REPOSITORY='123456789012.dkr.ecr.eu-north-1.amazonaws.com/test/app'",
        "DB_ADDRESS_PARAMETER='/test/db/address'",
        "STATE='/etc/shop'",
        "RUN_DIR='/run'",
        "MIGRATE_SECRET='test/migrate-db'",
        "AGENTS_PROJECT='test-agents'",
        "DATA_END='2026-11-01'",
        "LOCK_WAIT='600'",
        "STEP_TIMEOUT='300'",
      ])) == 9
      && !strcontains(aws_ssm_document.upkeep.content, "test/app-db")
    )
    error_message = "The upkeep's document must run in bash, stop at the first error, and know the image, the database, the migration login (not the app's), the traffic to pause and its limits."
  }
}

run "the_migration_knows_whose_traffic_to_pause" {
  assert {
    condition     = contains(jsondecode(aws_ssm_document.this["migrate"].content).mainSteps[0].inputs.runCommand, "AGENTS_PROJECT='test-agents'")
    error_message = "The migrate script must get the compose project of the background traffic."
  }
}

run "each_script_gets_only_its_own_secret" {
  assert {
    condition = (
      contains(jsondecode(aws_ssm_document.this["deploy"].content).mainSteps[0].inputs.runCommand, "APP_SECRET='test/app-db'")
      && !strcontains(aws_ssm_document.this["deploy"].content, "test/migrate-db")
      && contains(jsondecode(aws_ssm_document.this["migrate"].content).mainSteps[0].inputs.runCommand, "MIGRATE_SECRET='test/migrate-db'")
      && !strcontains(aws_ssm_document.this["migrate"].content, "test/app-db")
    )
    error_message = "The deploy script must not get the migration login, nor the other way round."
  }

  assert {
    condition = alltrue([
      for document in aws_ssm_document.this :
      jsondecode(document.content).mainSteps[0].inputs.runCommand[0] == "#!/bin/bash"
      && contains(jsondecode(document.content).mainSteps[0].inputs.runCommand, "set -euo pipefail")
    ])
    error_message = "The scripts must run in bash and stop at the first error."
  }
}

run "the_server_may_pull_from_this_registry_only" {
  assert {
    condition = alltrue([
      for statement in jsondecode(aws_iam_role_policy.host.policy).Statement :
      statement.Resource == "*" ? statement.Action == "ecr:GetAuthorizationToken" : true
    ])
    error_message = "Only the login to the registry may apply to every resource."
  }

  assert {
    condition = toset(flatten([
      for statement in jsondecode(aws_iam_role_policy.host.policy).Statement : statement.Action
    ])) == toset(["ecr:GetAuthorizationToken", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ssm:GetParameter"])
    error_message = "The server must be able to pull and read the address, nothing else (no push, no other parameters)."
  }

  assert {
    condition = toset(flatten([
      for statement in jsondecode(aws_iam_role_policy.host.policy).Statement : statement.Resource if statement.Action == "ssm:GetParameter"
      ])) == toset([
      "arn:aws:ssm:eu-north-1:123456789012:parameter/test/db/address",
      "arn:aws:ssm:eu-north-1:123456789012:parameter/test/obs/prometheus",
      "arn:aws:ssm:eu-north-1:123456789012:parameter/test/obs/traces",
    ])
    error_message = "The server may read the addresses of the database, of Prometheus and for the traces, and no other parameter."
  }
}

run "the_documents_are_named_after_their_prefix" {
  assert {
    condition     = aws_ssm_document.this["deploy"].name == "testshop-deploy" && aws_ssm_document.this["migrate"].name == "testshop-migrate"
    error_message = "The documents must be called <document_prefix>-deploy and <document_prefix>-migrate: the deploy user's rights name them."
  }
}

run "rejects_a_reserved_document_prefix" {
  command = plan

  variables {
    document_prefix = "Amazon-shop"
  }

  expect_failures = [var.document_prefix]
}

run "rejects_a_reserved_parameter_name" {
  command = plan

  variables {
    db_address_parameter = "/AWS-project/db/address"
  }

  expect_failures = [var.db_address_parameter]
}

run "rejects_a_reserved_parameter_name_for_prometheus" {
  command = plan

  variables {
    prometheus_address_parameter = "/SSM/obs/prometheus"
  }

  expect_failures = [var.prometheus_address_parameter]
}

run "rejects_a_reserved_parameter_name_for_the_traces" {
  command = plan

  variables {
    traces_address_parameter = "/aws/obs/traces"
  }

  expect_failures = [var.traces_address_parameter]
}

run "the_deploy_script_gets_the_names_of_its_parameters" {
  assert {
    condition = alltrue([
      for line in ["DB_ADDRESS_PARAMETER='/test/db/address'", "PROMETHEUS_ADDRESS_PARAMETER='/test/obs/prometheus'", "TRACES_ADDRESS_PARAMETER='/test/obs/traces'"] :
      contains(jsondecode(aws_ssm_document.this["deploy"].content).mainSteps[0].inputs.runCommand, line)
    ])
    error_message = "The deploy script reads three addresses: each needs the name of its parameter."
  }
}

run "rejects_a_relative_parameter_name" {
  command = plan

  variables {
    db_address_parameter = "test/db/address"
  }

  expect_failures = [var.db_address_parameter]
}
