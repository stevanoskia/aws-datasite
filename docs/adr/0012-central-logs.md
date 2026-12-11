# ADR-0012: Central logs in CloudWatch Logs

## Context
- The app writes one JSON line per request (request ID, route, status, durations; [ADR-0007](0007-application.md)). These
  lines stayed on the app server in Docker's own files: 3 × 10 MB, about 12 hours of the background traffic. Every deploy
  removes the old container, and its lines with it.
- PostgreSQL's log (slow statements with their plans, lock waits, errors; [ADR-0005](0005-database.md)) stayed on the RDS
  instance: 3 days (`rds.log_retention_period`, at most 7), readable only by downloading files, and not searchable.
- The output of the other containers (Alloy, the background traffic, Prometheus, Grafana) was lost at every configuration
  apply, which recreates them.
- On 2026-12-01 the database crashed twice. The cause was found in downloaded log files and in the RDS event log, while
  part of the app's lines of that morning were already gone (a deploy and a restart).
- Logs must be collected in one place, with a retention that is chosen, not given by a server's disk.

## Decision
**All logs go to CloudWatch Logs**, into groups that Terraform makes with a fixed retention:

| Group | Written by | Kept | Code |
|---|---|---|---|
| `/datasite/app` | the app's container | 90 days | [`live/30-app`](../../terraform/live/30-app/main.tf), [`deploy.sh`](../../terraform/modules/app-deploy/scripts/deploy.sh) |
| `/datasite/agents` | Alloy and the background traffic on the app server | 14 days | `live/30-app`, [`files/app/compose.yaml`](../../terraform/modules/observability/files/app/compose.yaml) |
| `/datasite/obs` | Prometheus and Grafana on the monitoring server | 14 days | [`modules/observability`](../../terraform/modules/observability/main.tf) |
| `/aws/rds/instance/aws-datasite-db/postgresql` and `.../upgrade` | the RDS log export | 90 days | [`modules/rds-postgres`](../../terraform/modules/rds-postgres/main.tf) |

- **Module [`log-group`](../../terraform/modules/log-group/main.tf):** one group with its retention (only the values
  CloudWatch offers; "forever" is refused), and for one role the right to create streams and add lines in that group, and
  nothing else: no reading, no deleting, no other group.
- **Containers:** Docker's `awslogs` driver sends each container's output. The Docker daemon on the server writes it with the
  server's role, so a container needs no AWS rights of its own for it. Each container writes its
  own stream: the app one per start (`<commit>/<start time>`), the others one per service (`alloy`, `traffic`,
  `prometheus`, `grafana`). `docker logs` keeps working on the server, from Docker's local copy.
- **Never waiting for CloudWatch:** `mode=non-blocking` with a 4 MB buffer. A slow or unreachable CloudWatch never holds a
  request up; once the buffer is full, lines are dropped.
- **Deploy pre-flight:** before the running version is touched, the deploy starts a short container with the driver in
  blocking mode. If the server can't write to its group, that container can't start, and the deploy stops with exit
  code 12: nothing changed. The schema check and the migrations keep their output in the SSM command output.
- **Read in Grafana:** the dashboards *Errors* and *Database log* search `/datasite/app` and the PostgreSQL group with Logs
  Insights, next to the metrics ([ADR-0009](0009-metrics-prometheus-grafana.md)). The other groups are read in the AWS console or CLI.
- **Database:** the export groups are made before the export is switched on. RDS writes into fixed names; without the
  groups it would make them itself and keep the lines forever. RDS still keeps its own files for 3 days.

## Alternatives considered
| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Loki on the monitoring server | LogQL, labels, cheap storage, made for Grafana | About 300 MB of the server's 2 GB; the database log needs a Lambda or a pull from CloudWatch anyway; one more component to keep running | CloudWatch receives the database log natively and needs nothing on the servers |
| A second RDS instance for logs | SQL over the lines | About $7–9 a month, a shipper to write and run, its own backups and limits | Retention is a setting in CloudWatch, and its Logs Insights queries cover the searches |
| Longer local files (json-file, `rds.log_retention_period` 7 days) | Nothing new | Still lost at each deploy or new server; not searchable; at most 7 days for the database | Not central |
| CloudWatch agent on the servers | Also reads the system logs | One more agent per server to install and update | The containers' output is what is needed; the Docker driver needs no installation |

## Consequences
- **Cost:** about 0.5 GB of app lines and well under 0.5 GB of database lines a month at the background traffic's rate,
  inside CloudWatch's free tier of 5 GB ingested and 5 GB stored a month. Above it, ingestion costs a few tenths of a
  dollar per GB. Load tests add a few MB each.
- **Through the NAT instance:** the servers reach CloudWatch over HTTPS through the NAT instance (an interface endpoint
  would cost about $8 a month). If the NAT instance stops before a server, the server's last lines can be lost.
- **Lines can be lost on purpose:** non-blocking mode drops lines when CloudWatch can't be reached for longer than the
  buffer lasts.
- **What the lines contain:** the app logs no addresses, query strings or error messages (ADR-0007). The database log holds
  SQL text, the parameter values of slow and of failed statements, schema changes, and every login with its user,
  database, application and client address (private addresses only); the data is generated. No password appears in
  either; the one statement that would carry one is kept out of the log (ADR-0005). The groups are private to the account.
- **A missing group or right stops containers:** a container with the driver doesn't start without them. The stacks make
  the groups and the rights before the servers use them; the deploy refuses with exit code 12; for Alloy and the traffic
  container the apply fails visibly.

## Validation
- Module tests with a mocked provider:
  - `log-group`, 5: the retention is set; the writer may create streams and add lines in its own group only; no right
    without a writer; a retention CloudWatch doesn't offer, and "forever", are refused.
  - `rds-postgres`, 2 more: the PostgreSQL and upgrade logs are exported into groups with the names RDS writes to, kept
    90 days; "forever" is refused.
  - `app-deploy`, 1 more: the deploy script gets the app's group.
  - `observability`, 1 more: each server's containers write into their own group, in the region; the monitoring server's
    group keeps 14 days and only that server's role may write into it.
- Script tests ([`test_deploy_scripts.py`](../../scripts/tests/test_deploy_scripts.py),
  [`test_observability_files.py`](../../scripts/tests/test_observability_files.py),
  [`test_names_match.py`](../../scripts/tests/test_names_match.py)):
  - The app container starts with the driver: non-blocking, 4 MB, its group and region, a stream per start named after
    the version. The schema check keeps its output in the deploy output.
  - When the server can't write its logs, the deploy stops with exit code 12 and the running version stays; the
    pre-flight runs in blocking mode. The deploy workflow reports exit code 12.
  - Every container in both compose files writes to CloudWatch, non-blocking, in a stream named after it. The collector's
    group is one that `30-app` makes.
- 16 deliberate mistakes, each planted alone in a copy: a write right on `logs:*` or on every group, lines kept forever, one
  policy name for several groups, the database group under another name, the export switched off, the deploy without
  its group, a blocking app container, an ignored or non-blocking pre-flight, the schema check's output in CloudWatch,
  the traffic container or the monitoring server without CloudWatch or blocking, a group that 30-app doesn't make, the
  monitoring server in the agents' group, exit code 12 without its message. All 16 caught.
- In the account, after the apply and a redeploy:
  - The groups exist with their retention: `/datasite/app` 90 days, `/datasite/agents` and `/datasite/obs` 14 days, the
    two RDS groups 90 days. RDS reports the export as switched on.
  - The app's stream `<commit>/<start time>` received lines within the first minutes after the deploy, with the fields of
    ADR-0007 and no addresses or query strings. Alloy, the traffic container, Prometheus and Grafana each write their own
    stream. The database's lines arrive within minutes.
- After the first night the previous day's lines were still there. After the servers' overnight stop and start, Docker
  restarted the app's container, and it kept writing to the same stream.
- The lines answered a real question the next morning: the app answered 503 to 235 background requests in the first
  3 minutes after the start. Its pool's warnings ("connection timeout expired", then "connection failed") show that the app
  was up 3 minutes before the database had finished starting, and that it recovered by itself 2 seconds after the
  database was ready.
- Volume (CloudWatch's `IncomingBytes`): the app 2.0 MB per working hour at 1.5 requests per second, about 0.5 GB a month
  on the stop schedule; the database log about 5 KB an hour without slow statements; the four other containers together
  about 0.1 MB an hour.
- When the export is switched on, RDS also sends the log files it still holds: 49,124 lines (16.7 MB) with their original
  times. A filter search finds them (all 788 statement timeouts of one earlier day, as in the downloaded files), but Logs
  Insights doesn't, because it returns no lines dated before the group was created.

## Outcome and further improvements
The output of every container and the database log leave the servers and are kept for a chosen time; the app's and the
database's lines are searched in Grafana, next to the metrics. Recommended next: alerts on log patterns, such as `FATAL` in
the database log; an interface endpoint for CloudWatch Logs if traffic through the NAT instance becomes a concern.
