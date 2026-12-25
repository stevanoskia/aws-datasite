# aws-datasite

A small internal web application on AWS, used to practise cloud infrastructure, deployment automation and PostgreSQL performance work:

- **Infrastructure:** Terraform, built in reusable modules: a private VPC, EC2, and RDS PostgreSQL on the smallest practical instance.
- **CI/CD:** GitHub Actions. AWS access goes through two key-only IAM users that can only assume tightly scoped roles (OIDC is blocked in
  this account, see [ADR-0001](docs/adr/0001-ci-access-without-oidc.md)). Tests gate every deploy, and infrastructure changes are applied only after approval.
- **Workload:** a FastAPI app with parameterized SQL ([ADR-0007](docs/adr/0007-application.md)), plus reproducible simulated traffic (k6) with read-heavy and write-heavy patterns.
- **Database:** query analysis (`pg_stat_statements`, `EXPLAIN (ANALYZE, BUFFERS)`), indexing strategies, storage growth, maintenance.
- **Observability:** Prometheus and Grafana for metrics, CloudWatch Logs for app and database logs, with dashboards and alerts.
- **Security:** nothing is publicly reachable; access goes through a private path only.

## Architecture

Target architecture. Parts marked ✅ exist.

```
  Laptop on the company VPN                                 GitHub Actions (GitHub-hosted runners)
    │ SSM Session Manager port forwarding                     │ access key → assume role ci-plan / ci-apply ✅
    │ (IAM-authenticated, no inbound ports)                   │ infra pipeline: validate → plan → approval → apply ✅
    │ app, Grafana and psql on localhost                      │ app pipeline: test → build → (migrate) → deploy ✅
    │                                                         │ deploy = fixed script via SSM Run Command (no SSH) ✅
 ┌──▼───────────────────────── VPC 10.30.0.0/16, eu-north-1 ✅ ─────────▼────────────────────┐
 │ public subnet                                                                              │
 │   NAT instance (outbound only, nothing in from the internet) ✅                            │
 │                                                                                            │
 │ private-app subnets (2 AZs), no public IPs                                                 │
 │   app host:  FastAPI app ✅ · k6 traffic generator · Grafana Alloy (metrics ✅)            │
 │   obs host:  Prometheus ✅ · Grafana ✅ (reads CloudWatch, the db) · postgres_exporter ✅  │
 │              Tempo ✅ (store for the steps of a request)                                   │
 │                                                                                            │
 │ private-db subnets (2 AZs), no route out                                                   │
 │   RDS PostgreSQL 18 (db.t4g.micro), encrypted, not public, point-in-time recovery ✅       │
 │                                                                                            │
 │ SGs chained: app → db, app → obs (metrics, traces), obs → db; nothing open to the internet │
 │ VPC flow logs · S3 gateway endpoint · container and RDS logs → CloudWatch Logs → Grafana   │
 └────────────────────────────────────────────────────────────────────────────────────────────┘

 Outside the VPC
   Terraform state: S3 bucket, versioned, encrypted, locked ✅
   Alerts: database alarms (CloudWatch) and RDS events (EventBridge) → SNS topic → email ✅ · monthly budget with alerts ✅
           rules about the inside of the database, the app's connections and answers, and monitoring's sources (Grafana) → the same topic ✅
           Grafana's heartbeat → its own topic, and an alarm (CloudWatch) when it stops ✅ · alarm on the monitoring server's disk ✅
   Scheduler: stops and starts hosts and database outside working hours ✅
```

| Terraform stack | Contents |
|---|---|
| `00-bootstrap` | State bucket, alerts topic, budget, CI access ([ADR-0001](docs/adr/0001-ci-access-without-oidc.md), [ADR-0002](docs/adr/0002-terraform-layout-and-state.md)), the operator role for private access ([ADR-0003](docs/adr/0003-network-isolation-and-private-access.md)) |
| `10-network` | VPC, subnets, NAT instance, flow logs ([ADR-0003](docs/adr/0003-network-isolation-and-private-access.md)) |
| `20-data` | RDS PostgreSQL, its settings, its log export and automatic stop ([ADR-0005](docs/adr/0005-database.md), [ADR-0012](docs/adr/0012-central-logs.md)), email alerts about the instance and refused logins ([ADR-0013](docs/adr/0013-database-alerts.md)) |
| `30-app` | App server with Docker, automatic stop ([ADR-0004](docs/adr/0004-servers-and-automatic-stop.md)), the app's database password ([ADR-0006](docs/adr/0006-application-database-login.md)), image registry and deploy scripts ([ADR-0008](docs/adr/0008-deployment.md)), a daily snapshot of the table and index sizes ([ADR-0005](docs/adr/0005-database.md#size-history)), a daily upkeep that calculates the shop's expensive figures and renews the database's statistics ([ADR-0005](docs/adr/0005-database.md#daily-upkeep)), log groups of the app server ([ADR-0012](docs/adr/0012-central-logs.md)); the app shows a banner while it has a problem ([ADR-0014](docs/adr/0014-banner.md)) |
| `40-observability` | Monitoring server with Prometheus, Grafana (which also reads the instance's metrics and the logs from CloudWatch, and statement statistics and index sizes from the database) the database exporter (and its way into the database) and Tempo for the steps of each request ([ADR-0015](docs/adr/0015-traces.md)), email alerts about the database, the app, the monitoring's own sources, Grafana falling silent and the server's disk ([ADR-0013](docs/adr/0013-database-alerts.md)), the CloudWatch agent on the monitoring and the NAT server, and on the app server the collector, the background traffic and the load-test script ([ADR-0009](docs/adr/0009-metrics-prometheus-grafana.md), [ADR-0010](docs/adr/0010-traffic-generator.md), [ADR-0011](docs/adr/0011-load-tests-from-the-pipeline.md)) |

## Documentation

- [docs/requirements.md](docs/requirements.md): the requirement checklist
- [docs/deployment.md](docs/deployment.md): how changes are deployed, and how to go back
- [docs/schema.md](docs/schema.md): the database schema, its data and its sizes
- [docs/](docs/README.md): decision records, investigations and runbooks, written as each part is built
