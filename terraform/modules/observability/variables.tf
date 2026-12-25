variable "name_prefix" {
  description = "Prefix for resource names, e.g. aws-datasite"
  type        = string
}

variable "document_prefix" {
  description = "Prefix of the SSM document names, e.g. datasite (gives datasite-obs-stack, datasite-app-stack)"
  type        = string

  validation {
    condition     = !can(regex("^(aws|amazon|amzn)", lower(var.document_prefix)))
    error_message = "SSM document names that start with aws, amazon or amzn are reserved by AWS (CreateDocument fails)."
  }
}

variable "vpc_id" {
  description = "VPC of the monitoring server"
  type        = string
}

variable "subnet_id" {
  description = "Private subnet of the monitoring server"
  type        = string
}

variable "app_security_group_id" {
  description = "Security group of the app server, the only sender to Prometheus and Tempo"
  type        = string
}

variable "app_instance_id" {
  description = "App server, which gets the collector"
  type        = string
}

variable "nat_instance_id" {
  description = "NAT server, which gets the CloudWatch agent like the monitoring server (its role's right is made by module nat-instance)"
  type        = string
}

variable "metrics_namespace" {
  description = "CloudWatch namespace of the monitoring and the NAT server's own figures; the dashboard \"Servers\" reads it"
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9_-]+/[A-Za-z0-9_-]+$", var.metrics_namespace)) && !startswith(var.metrics_namespace, "AWS/")
    error_message = "Name one namespace in full, as project/name: the right is limited to it, and AWS/ is reserved."
  }
}

variable "db_security_group_id" {
  description = "Security group of the database (module rds-postgres): it lets the monitoring server's exporter in"
  type        = string
}

variable "db_address_parameter" {
  description = "SSM parameter with the database's private address (made by 20-data); the monitoring server reads it"
  type        = string
}

variable "db_name" {
  description = "Database the exporter and Grafana connect to"
  type        = string
  default     = "shop"
}

variable "monitor_login" {
  description = "The database login of the exporter and of Grafana (db/migrations/0007_monitor_login.sql); its password is set by db/set_app_password.py"
  type        = string
  default     = "shop_monitor"
}

variable "db_ca_bundle" {
  description = "Certificate authorities of the database's region: the exporter and Grafana check who they talk to. The same file as in app/Dockerfile"
  type = object({
    url    = string
    sha256 = string
  })
  default = {
    url    = "https://truststore.pki.rds.amazonaws.com/eu-north-1/eu-north-1-bundle.pem"
    sha256 = "8d8dc42958c7b9351846609d552b4b38f3b19c92c9d4816b2f814fd148fe18be"
  }

  validation {
    condition     = startswith(var.db_ca_bundle.url, "https://") && can(regex("^[0-9a-f]{64}$", var.db_ca_bundle.sha256))
    error_message = "The bundle comes over HTTPS and is checked by its SHA-256 checksum (64 hex characters)."
  }
}

variable "agents_log_group" {
  description = "CloudWatch log group of the containers on the app server (made by 30-app, which owns the server's rights)"
  type        = string
}

variable "obs_log_group" {
  description = "CloudWatch log group of the monitoring server's containers (made here)"
  type        = string
  default     = "/datasite/obs"
}

variable "obs_log_retention_days" {
  description = "Days CloudWatch keeps the monitoring server's container output"
  type        = number
  default     = 14
}

variable "db_resource_id" {
  description = "Resource ID of the database (db-...), by which Performance Insights knows it. A recreated database gets a new one"
  type        = string

  validation {
    condition     = can(regex("^db-[A-Z0-9]+$", var.db_resource_id))
    error_message = "Give the resource ID (db- and capital letters and digits), not the database's name: Grafana's right is limited to it, so a pattern such as * would open every database."
  }
}

variable "grafana_log_groups" {
  description = "CloudWatch log groups whose lines Grafana may read: exactly those its dashboards search"
  type        = list(string)

  validation {
    condition     = length(var.grafana_log_groups) > 0 && alltrue([for name in var.grafana_log_groups : can(regex("^/[A-Za-z0-9_./-]+$", name))])
    error_message = "Name each log group in full (/datasite/app): a pattern such as * would let Grafana read other logs."
  }
}

variable "alerts_topic_name" {
  description = "Name of the SNS topic that Grafana sends its alerts to (made by 00-bootstrap, with the email subscription)"
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9_-]{1,256}$", var.alerts_topic_name))
    error_message = "The topic's name only: its full address holds the account's number, which must not get into the files."
  }
}

variable "runbooks_url" {
  description = "Folder of the runbooks; the email about a silent monitoring server links its own there"
  type        = string
}

variable "permissions_boundary_arn" {
  description = "Permissions boundary every project IAM role must carry"
  type        = string
}

variable "instance_type" {
  description = "Instance type of the monitoring server (free-tier-eligible ARM)"
  type        = string
  default     = "t4g.small"
}

variable "volume_size" {
  description = "Disk of the monitoring server in GB (Prometheus is capped at 12 GB of it; Tempo keeps a week, without a cap)"
  type        = number
  default     = 20
}

variable "disk_max_percent" {
  description = "Alarm when the monitoring server's disk is fuller than this, in percent"
  type        = number
  default     = 80

  validation {
    condition     = var.disk_max_percent >= 50 && var.disk_max_percent <= 90
    error_message = "50 to 90: below, normal use rings; above, there is no time left to do something."
  }
}

variable "prometheus_port" {
  description = "Port of Prometheus on the monitoring server"
  type        = number
  default     = 9090
}

variable "traces_port" {
  description = "Port of the monitoring server on which Tempo takes traces (OpenTelemetry over HTTP) from the app server"
  type        = number
  default     = 4318
}

variable "grafana_port" {
  description = "Port of Grafana on the monitoring server's localhost"
  type        = number
  default     = 3000
}

variable "app_port" {
  description = "Port of the app on the app server's localhost"
  type        = number
  default     = 8000
}

variable "images" {
  description = "Container images, pinned by digest"
  type = object({
    prometheus        = string
    grafana           = string
    alloy             = string
    k6                = string
    postgres_exporter = string
    tempo             = string
  })
  default = {
    prometheus        = "prom/prometheus:v3.16.0@sha256:e04987641b57704f408e31f6373ba4138ecf27cb4a165d24aabb6c38fddd0f06"
    grafana           = "grafana/grafana:13.3.2@sha256:81556409ba48b2b922e0adb69a2511337d8ba7578f11962eefa6149a2d815101"
    alloy             = "grafana/alloy:v1.22.0@sha256:9acc2529bc1edb7f5b2bd801dd8334ebc80c158e3a9e5526ecd7c9a273d43189"
    k6                = "grafana/k6:2.4.0@sha256:d41bb79cd8de5a7ad619b53570e3712633e8bff0937010a5c6c57a4747e7a276"
    postgres_exporter = "prometheuscommunity/postgres-exporter:v0.21.1@sha256:3b8e05a84282cd1199ad2fb6c66f362738bf4c68c1547d8f4226a34a7dd6d8d7"
    tempo             = "grafana/tempo:3.1.2@sha256:9864b014568ad47fb5e8aab0a7b177c93fd4c0de73d80b2d7375a17cf0b0a731"
  }

  validation {
    condition     = alltrue([for image in values(var.images) : can(regex("@sha256:[0-9a-f]{64}$", image))])
    error_message = "Every image must be pinned by its digest (name:tag@sha256:...)."
  }
}

variable "background_rate" {
  description = "Requests per second of the background traffic on the app server (loadgen, profile background); 0 = none"
  type        = number
  default     = 1.5

  validation {
    condition     = var.background_rate >= 0 && var.background_rate <= 5
    error_message = "Background traffic is 0 to 5 requests per second (load tests run separately)."
  }

  validation {
    condition     = var.background_rate == 0 || alltrue([for name in ["shop.js", "profiles.json"] : contains(keys(var.loadgen_files), name)])
    error_message = "Background traffic needs loadgen_files with shop.js and profiles.json."
  }
}

variable "loadgen_files" {
  description = "The traffic generator's files (loadgen/ in the repository), by file name; written to the app server"
  type        = map(string)
  default     = {}
}

variable "deploy_lock_file" {
  description = "Lock file of the deploy script on the app server (module app-deploy: RUN_DIR/shop-deploy.lock); a load test holds it too"
  type        = string
  default     = "/run/shop-deploy.lock"
}

variable "loadtest_max_minutes" {
  description = "Longest load test, warm-up included: the pipeline's AWS session lasts an hour"
  type        = number
  default     = 50

  validation {
    condition     = var.loadtest_max_minutes >= 1 && var.loadtest_max_minutes <= 50
    error_message = "A load test lasts at most 50 minutes: the pipeline must still read its result within its one-hour session."
  }
}

variable "server_stop_time" {
  description = "When the app server stops on working days (module scheduler), as HH:MM; a load test must end before"
  type        = string
  default     = "19:00"

  validation {
    condition     = can(regex("^([01][0-9]|2[0-3]):[0-5][0-9]$", var.server_stop_time))
    error_message = "Must be a time of day as HH:MM."
  }
}

variable "server_timezone" {
  description = "Time zone of server_stop_time"
  type        = string
  default     = "Europe/Berlin"
}
