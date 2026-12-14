# Offline tests: the AWS provider is mocked, so nothing is created and no login is needed.

mock_provider "aws" {}

variables {
  name_prefix              = "test"
  vpc_id                   = "vpc-0123456789abcdef0"
  subnet_ids               = ["subnet-0aaaaaaaaaaaaaaaa", "subnet-0bbbbbbbbbbbbbbbb"]
  availability_zone        = "eu-north-1b"
  client_security_group_id = "sg-0123456789abcdef0"
}

run "only_the_client_group_can_connect" {
  assert {
    condition = (
      aws_vpc_security_group_ingress_rule.from_client.referenced_security_group_id == var.client_security_group_id
      && aws_vpc_security_group_ingress_rule.from_client.cidr_ipv4 == null
      && aws_vpc_security_group_ingress_rule.from_client.from_port == 5432
      && aws_vpc_security_group_ingress_rule.from_client.to_port == 5432
      && aws_vpc_security_group_ingress_rule.from_client.ip_protocol == "tcp"
    )
    error_message = "Inbound must be PostgreSQL from the client security group only."
  }

  assert {
    condition     = length(aws_security_group.db.ingress) == 0 && length(aws_security_group.db.egress) == 0
    error_message = "The database security group must have no inline rules (and so no outbound)."
  }

  assert {
    condition     = aws_db_instance.this.publicly_accessible == false && toset(aws_db_instance.this.vpc_security_group_ids) == toset([aws_security_group.db.id])
    error_message = "The database must be private and use only its own security group."
  }
}

run "data_and_password_are_protected" {
  assert {
    condition     = aws_db_instance.this.storage_encrypted && aws_db_instance.this.deletion_protection && aws_db_instance.this.skip_final_snapshot == false
    error_message = "Encryption, deletion protection and a final snapshot are required."
  }

  assert {
    condition     = aws_db_instance.this.manage_master_user_password && aws_db_instance.this.password == null
    error_message = "The master password must be managed by RDS, not by Terraform."
  }

  assert {
    condition     = anytrue([for p in aws_db_parameter_group.this.parameter : p.name == "rds.force_ssl" && p.value == "1"])
    error_message = "TLS must be required."
  }
}

run "backups_and_maintenance_run_while_the_instance_is_on" {
  assert {
    condition     = aws_db_instance.this.backup_retention_period >= 1
    error_message = "Automated backups must be on."
  }

  # on from 07:00 to 19:00 Berlin = 06:00-18:00 UTC in winter, 05:00-17:00 UTC in summer
  assert {
    condition = alltrue([
      for hour in [for t in split("-", aws_db_instance.this.backup_window) : tonumber(split(":", t)[0])] : hour >= 6 && hour < 17
    ])
    error_message = "The backup window is outside the running hours, so no backup would be made."
  }

  assert {
    condition = alltrue([
      for part in split("-", aws_db_instance.this.maintenance_window) :
      contains(["mon", "tue", "wed", "thu", "fri"], split(":", part)[0]) && tonumber(split(":", part)[1]) >= 6 && tonumber(split(":", part)[1]) < 17
    ])
    error_message = "The maintenance window is outside the running hours."
  }
}

run "query_statistics_are_on" {
  assert {
    condition = anytrue([
      for p in aws_db_parameter_group.this.parameter :
      p.name == "shared_preload_libraries" && p.apply_method == "pending-reboot"
      && length(setsubtract(["pg_stat_statements", "auto_explain"], split(",", p.value))) == 0
    ])
    error_message = "pg_stat_statements and auto_explain must be loaded (a static setting)."
  }

  assert {
    condition     = anytrue([for p in aws_db_parameter_group.this.parameter : p.name == "auto_explain.log_analyze" && p.value == "0"])
    error_message = "auto_explain.log_analyze slows every statement down and must be off by default."
  }

  assert {
    condition     = aws_db_parameter_group.this.family == "postgres18"
    error_message = "The parameter group family must match the engine version."
  }
}

run "the_database_log_goes_to_cloudwatch_for_90_days" {
  assert {
    condition     = toset(aws_db_instance.this.enabled_cloudwatch_logs_exports) == toset(["postgresql", "upgrade"])
    error_message = "RDS must export its PostgreSQL and upgrade logs to CloudWatch."
  }

  # RDS writes into /aws/rds/instance/<identifier>/<log>: any other name, and RDS makes its own group, kept forever
  assert {
    condition = alltrue([
      for log in ["postgresql", "upgrade"] :
      aws_cloudwatch_log_group.exports[log].name == "/aws/rds/instance/${aws_db_instance.this.identifier}/${log}"
      && aws_cloudwatch_log_group.exports[log].retention_in_days == 90
    ])
    error_message = "The groups must carry the names RDS writes to and keep the lines 90 days."
  }
}

run "the_log_says_who_what_and_why" {
  # RDS accepts only its default prefix or this one; the error code (%e) and the application (%a) are in this one only
  assert {
    condition     = anytrue([for p in aws_db_parameter_group.this.parameter : p.name == "log_line_prefix" && p.value == "%m:%r:%u@%d:[%p]:%l:%e:%s:%v:%x:%c:%q%a:"])
    error_message = "log_line_prefix must be RDS's extended prefix, with error code and application name."
  }

  assert {
    condition = anytrue([
      for p in aws_db_parameter_group.this.parameter :
      p.name == "log_connections" && contains(split(",", p.value), "authorization") && !contains(split(",", p.value), "all")
    ])
    error_message = "Logins must be logged with who logged in (authorization), without every step of every connection."
  }

  assert {
    condition     = anytrue([for p in aws_db_parameter_group.this.parameter : p.name == "log_disconnections" && p.value == "1"])
    error_message = "The end of each session must be logged."
  }

  # mod or all would log every write with its values, and passwords in plain text
  assert {
    condition     = anytrue([for p in aws_db_parameter_group.this.parameter : p.name == "log_statement" && p.value == "ddl"])
    error_message = "log_statement must be ddl: schema changes only."
  }

  # -1 logs values of any length, 0 none
  assert {
    condition = anytrue([
      for p in aws_db_parameter_group.this.parameter :
      p.name == "log_parameter_max_length_on_error" && tonumber(p.value) > 0 && tonumber(p.value) <= 1024
    ])
    error_message = "A failed statement's parameter values must be logged, cut at 1 KB at most."
  }

  # every setting here applies without a restart: a pending reboot would wait until the next stop and start
  assert {
    condition = alltrue([
      for p in aws_db_parameter_group.this.parameter :
      p.apply_method == "immediate" if startswith(p.name, "log_")
    ])
    error_message = "The log settings are dynamic and must apply immediately."
  }
}

# log_autovacuum_min_duration alone logs nothing on RDS: its own switch stands at "warning" unless it is set here
run "autovacuum_is_logged" {
  assert {
    condition = anytrue([
      for p in aws_db_parameter_group.this.parameter :
      p.name == "rds.force_autovacuum_logging_level" && p.value == "log" && p.apply_method == "immediate"
    ])
    error_message = "rds.force_autovacuum_logging_level must be log, or autovacuum runs never reach the log."
  }

  assert {
    condition     = anytrue([for p in aws_db_parameter_group.this.parameter : p.name == "log_autovacuum_min_duration" && tonumber(p.value) >= 0])
    error_message = "log_autovacuum_min_duration must be set: -1 logs no run."
  }
}

# The alarm about refused logins counts lines in this group: the other group has no logins
run "the_postgresql_log_group_is_handed_on" {
  assert {
    condition     = output.postgresql_log_group == aws_cloudwatch_log_group.exports["postgresql"].name && endswith(output.postgresql_log_group, "/postgresql")
    error_message = "The output must name the group with the PostgreSQL log."
  }
}

run "rejects_database_logs_kept_forever" {
  command = plan

  variables {
    log_retention_days = 0
  }

  expect_failures = [var.log_retention_days]
}

run "rejects_a_single_zone" {
  command = plan

  variables {
    subnet_ids = ["subnet-0aaaaaaaaaaaaaaaa"]
  }

  expect_failures = [var.subnet_ids]
}

run "rejects_backups_switched_off" {
  command = plan

  variables {
    backup_retention_days = 0
  }

  expect_failures = [var.backup_retention_days]
}
