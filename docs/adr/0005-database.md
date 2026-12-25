# ADR-0005: Database

## Context
The project needs PostgreSQL on the smallest practical RDS instance, private, and set up so that slow queries, plans and I/O can be investigated.

## Decision
**RDS PostgreSQL 18.7 on `db.t4g.micro`** (2 burstable vCPU, 1 GB memory), one zone, 20 GB gp3, in the db tier without any route out.

| Area | Choice | Reason |
|---|---|---|
| Access | Port 5432 from the app server's security group only; no outbound rule | Least privilege |
| Encryption | Disk encrypted; `rds.force_ssl = 1` | Connections without TLS are refused |
| Master password | Created and rotated by RDS in Secrets Manager | Never in code or in the Terraform state |
| Zone | Same as the app server | No cross-zone latency or cost in the measurements |
| Minor version upgrades | Off | Measurements must not change with the version |
| Backups | 1 day, window inside the running hours | Free plan limit; a stopped instance makes no backups |
| Protection | Deletion protection and a final snapshot | No accidental loss |
| Disk | 20 GB | Can grow later, can never shrink |

**Settings for the investigations:** `pg_stat_statements` and `auto_explain` are loaded; statements slower than 500 ms are logged with their plan;
lock waits, temporary files over 1 MB and autovacuum runs over 1 s are logged; I/O timing is on. For autovacuum RDS has a switch of its own,
`rds.force_autovacuum_logging_level`: at its default (`warning`) no autovacuum run is logged, whatever `log_autovacuum_min_duration` says,
so it is set to `log`. `auto_explain.log_analyze` is **off**, because it
instruments every statement; it is switched on only during an investigation. Performance Insights keeps 7 days (free).
The log is exported to CloudWatch Logs (`/aws/rds/instance/aws-datasite-db/postgresql`) and kept 90 days there; RDS keeps its
own files for 3 days ([ADR-0012](0012-central-logs.md)).

**What the log says:** every line of a session starts with its time in milliseconds, the client's address, user and database, the
error code (SQLSTATE, `00000` without an error), the session ID and the client's application name (`shop-app` for the app);
RDS offers only this prefix besides its default. Logins are logged with who logged in and how long the setup took
(`log_connections = authorization,setup_durations`), and each session's end with its duration. Schema changes are logged with
their text (`log_statement = ddl`), and a failed statement's parameter values, cut at 256 bytes. All of these apply without a
restart.

Code: [`modules/rds-postgres`](../../terraform/modules/rds-postgres/main.tf), [`live/20-data`](../../terraform/live/20-data/main.tf).

### Size history
Growth has to be followed for longer than the metrics are kept (30 days), and an index can only be called unused after many days of
counting, while the counters of this database start again every evening (see Consequences). So a snapshot is stored in the database
itself, in the table `ops.size_history`: **every weekday at 18:30**, half an hour before the evening stop.

| Part | Choice |
|---|---|
| Content | One row for the database and one for every table and index: size, estimated and dead rows, how often it was scanned, and since when that is counted (`stats_since`) |
| Start | EventBridge Scheduler runs a fixed script on the app server through SSM. Its role may run this one script on this one server ([`modules/scheduled-command`](../../terraform/modules/scheduled-command/main.tf)) |
| Script | [`snapshot.sh`](../../terraform/modules/app-deploy/scripts/snapshot.sh) takes `psql` from the migration image of the running version and works as `shop_migrate`, whose role owns the table. It waits at most 10 s for a lock, so it may run next to a deploy or a load test |
| A run that fails | The start is tried again for 15 minutes at most, so that it can't happen the next morning instead. The [morning check](../../scripts/morning_check.py) reports a snapshot that failed or is missing |

`stats_since` makes the days addable: the scans of a period are the last snapshot of each counting period, summed. The dashboard
*Storage and indexes* does that for every index, and shows the sizes day by day ([ADR-0009](0009-metrics-prometheus-grafana.md)).

### Daily upkeep
Some of what the shop shows is too expensive to calculate for every request, and the planner statistics of the large tables would never be
renewed by themselves (see Consequences). A script does both **every weekday at 07:20**, after the servers have started:

| Step | What it does | Read, temporary files (measured on a copy) |
|---|---|---|
| Ratings of the products | Refreshes the materialized view `mv_product_rating` without blocking its readers | 146 MB, 26 MB |
| Daily sales | Calculates the last 35 days of the table `daily_sales` again | 85 MB, 74 MB |
| Best-selling products | Stores the 100 best of the last 7, 30 and 90 finished days in `top_products_lists`, and those of the three periods that the load tests ask for | 434 MB, 398 MB |
| Statistics, on Mondays only | `ANALYZE` of the nine tables that change or are large | 1.1 GB, none |

| Part | Choice |
|---|---|
| Start | EventBridge Scheduler and SSM, like the size snapshot |
| Script | [`upkeep.sh`](../../terraform/modules/app-deploy/scripts/upkeep.sh): `psql` from the migration image, as `shop_migrate`. It holds the deploy lock, so it never runs next to a deploy, a migration or a load test, and the background traffic pauses meanwhile |
| SQL | Two functions, `ops.refresh_daily_sales` and `ops.refresh_top_products` ([0019](../../db/migrations/0019_daily_upkeep.sql)) |
| A step that fails | The others still run, and what it should have replaced stays as it was. The run ends with exit code 40, and the [morning check](../../scripts/morning_check.py) reports it, as it does a run that is missing |

**Daily sales are a table, not a materialized view,** because PostgreSQL always calculates a materialized view in full: 1.4 GB read and as much
again in temporary files, for 35 days that can still change. How the app uses the lists: [ADR-0007](0007-application.md#kept-reports).

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Aurora Serverless | Costs more at its minimum; its storage behaves differently from standard PostgreSQL |
| PostgreSQL on an own EC2 server | Cheaper, but no managed backups, patching or metrics; the goal asks for RDS |
| Larger instance | Not available on the Free plan, and the limits of a small instance are the point |
| Multi-AZ | Twice the cost; can be tested once as an experiment |
| Password in a Terraform variable | It would end up in the state |
| IAM database authentication | A token per connection; adds overhead to exactly what is measured |
| 30 GB disk | Not needed for about 8 GB of data |
| Size snapshot by `pg_cron`, inside the database | A third library to load, which needs a restart; the PostgreSQL image of the tests doesn't have it, so the job could not be tested |
| Size snapshot by a scheduled GitHub workflow | Starts late at busy times, and would need a login into the account every day |
| Sizes only as metrics | Kept 30 days, and the database exporter knows neither the size nor the scans of a single index |
| Daily sales: refresh the whole materialized view every day | 1,355 MB read and 1,418 MB of temporary files instead of 85 and 74 MB, for the same rows |
| `ANALYZE` every day | 1.1 GB read each time. It corrects the planner's estimate, but no statement was found that gets a cheaper plan by it within a week |
| `ANALYZE` through lower autovacuum limits per table | It would come at any time of the day, next to the requests |
| Best-selling products: one statement for the three periods | Reads 30 % fewer pages but needs as many temporary files, and is a second statement beside the app's own that has to give the same answer |
| Upkeep in the evening, before the stop | The lists would lack the day that has just ended for the whole next day |

## Consequences
- **Memory:** the data will be several times larger than memory, so plans and I/O matter.
- **Burstable CPU:** results depend on CPU credits, so they must be checked before each measurement.
- **Connections:** only about 100 are possible; pooling becomes a topic.
- **Recovery:** point-in-time restore reaches back one day only.
- **Deletion protection** must be switched off on purpose before the database can be destroyed.
- **Passwords and the log:** with schema changes logged, `CREATE ROLE` and `ALTER ROLE ... PASSWORD` are written to the log,
  in plain text if the password is typed into the statement. [`db/set_app_password.py`](../../db/set_app_password.py) sends only
  the SCRAM verifier and switches statement logging off for its one transaction (`SET LOCAL log_statement = 'none'`, as AWS
  recommends). A password set any other way, such as a client's user dialog or psql's `\password`, is logged, as text or as
  a verifier. RDS's own actions as `rdsadmin`, the rotation of the master password among them, are logged only when
  `rds.force_admin_logging_level` is set, according to AWS; it is not set here.
- **Log volume:** a login is two lines and a session end one; the app keeps its connections in a pool. RDS's internal user
  `rdsadmin` logs its own logins too: about 90 lines (16 KB) an hour. The database exporter (`shop_monitor`,
  [ADR-0009](0009-metrics-prometheus-grafana.md)) logs in for every scrape, every 30 s: about 360 lines an hour.
- **The statistics start again every evening.** RDS's stop ends PostgreSQL without a shutdown, starts it for a crash recovery and only then
  shuts it down properly. The log shows it at every stop: "database system was interrupted", "not properly shut down; automatic recovery in
  progress", then "received fast shutdown request". After a crash recovery PostgreSQL resets all its statistics counters: those of
  `pg_stat_statements`, of each database and of each table (`n_dead_tup`, `n_mod_since_analyze`, `last_autovacuum`). The morning's start
  is clean and keeps them.
- **Autovacuum counts from zero each day:** it decides by those counters. RDS vacuums a table when a tenth of its rows are dead, and
  analyzes it when a twentieth changed. The background traffic adds about 6,300 rows a day (4,500 events, 1,000 orders,
  720 reviews) and changes the status of up to 9,700 orders and their payments, in tables of 0.1 to 15 million rows. So no
  large table reaches either limit within a day. `orders` therefore has a limit of its own, 2,000 dead rows
  ([INV-07](../investigations/07-cleanup.md)). The planner statistics of all of them are renewed by the daily upkeep on Mondays; the dead rows of the
  other large tables are not removed automatically. `pg_stat_statements` holds at most one working day.
- **The upkeep looks back 35 days:** an order that is cancelled or returned later than that stays in the daily sales. `ops.refresh_daily_sales` takes
  an earlier day by hand.
- **Daily sales end with yesterday** (UTC). At the weekend nothing is calculated, so on Monday until 07:20 they end with Thursday.
- **The upkeep needs the whole database for some seconds.** Queries of the monitoring can be cut off then. The morning check shows them as a note when they fall
  into the time of an upkeep; any other error, login or time stays a finding.
- **The background traffic pauses during the upkeep,** and a deploy or a load test that starts meanwhile waits for it.
- **The size history has gaps:** no snapshot on weekends, and none on a day when the servers are stopped before 18:30. What happens
  between 18:30 and the stop is counted nowhere.
- **Every reload of the settings,** each morning's start included, logs that RDS's own `unix_socket_permissions` needs a
  restart and that the configuration file "contains errors; unaffected changes were applied". Both come from RDS, not
  from this parameter group, and the other settings apply.
- **Minor versions are upgraded by hand:** automatic upgrades are off, so security releases have to be followed and installed. The
  version in the module, the PostgreSQL image of the test workflows and the migration image change in one commit. The database is away
  for under a minute. An upgrade can't be undone in place: the way back is a snapshot taken before it, restored as a new instance.
- **Cost (estimate):** about $0.20 per working day, plus about $3 per month for disk and the secret.

## Validation
Offline module tests run in the pipeline before every plan; they caught all 20 mistakes made on purpose. Checked against AWS on 2026-11-24:

| Check | Result |
|---|---|
| Version, class, encryption, not public, backups, deletion protection | as designed |
| Security group | inbound 5432 from the app group only, no outbound |
| `psql` through the app server | ACCEPT on the database's network interface |
| Connection attempt from another server in the VPC (the NAT instance) | REJECT on the database's network interface, no reply |
| Name of the database | resolves to a private address only |

The log settings: one more module test (the prefix with error code and application, logins with who logged in, session ends,
schema changes only, parameter values between 1 byte and 1 KB, every log setting applied without a restart); 11 mistakes
planted one at a time, all caught. [`db/test.sh`](../../db/test.sh) logs schema changes on its test database and lets the
server send its log lines to psql (`client_min_messages = log`): a plain `ALTER ROLE` shows up there, the password script's
statement must not. In the pipeline the planted mistakes "no `SET LOCAL`" and "`SET LOCAL` outside a transaction" were both
caught (43 of 43 mistakes in `db/`).

The size snapshot: [`db/test.sh`](../../db/test.sh) takes one as the migration login and checks its content on PostgreSQL 18, also that the
counting starts again after a reset. The server's script runs against stand-ins for Docker and AWS (what it starts, that a failure is
reported, that no password stays behind), the schedule's module has offline tests, and a test keeps the times of the snapshot, of the
evening stop and of the morning check together. 26 mistakes planted one at a time in the script, the modules and the morning check: all
caught. The IAM simulator allows a role with the project's boundary to run `datasite-snapshot`, and refuses it `datasite-migrate`.

The daily upkeep was tried before it was built, on a copy with all 41.7 million rows and 18,000 newer orders, in the pipeline
([script](../../db/investigations/09-daily-upkeep.sh)). Pages and temporary files carry over to RDS, times don't:

| Question | Result |
|---|---|
| Are the finished lists what the report would answer? | Yes: 600 places, no difference. Reading a list takes 36 pages |
| Do the last 35 days give the same daily sales as a full calculation? | Yes, no row is different |
| Does the refresh of the ratings block a reader? | A reader waited 28 ms at most; without `concurrently` 334 ms, the whole refresh |
| What does `ANALYZE` change? | The newest 7 days: 1 order expected before, 5,594 after, 4,717 in fact. The report of these days reads the same pages with both |

[`db/tests/schema.sql`](../../db/tests/schema.sql) checks both functions on PostgreSQL 18: only finished days, days in UTC whatever the session's time
zone is, changes inside the 35 days, days that were missed, old lists removed, nothing changeable by the app. The server's script runs against
stand-ins like the snapshot's; 24 mistakes planted one at a time in it, the schedule and the morning check were all caught, and
19 more in how the check explains the monitoring's cut-off queries.

In the account:
- The settings applied at a reload, without a restart; the log lists each changed parameter, and the next plan showed no
  changes.
- A login with a wrong password now reads `...:dbadmin@shop:[pid]:1:28P01:...:FATAL:  password authentication failed`
  (`28P01` = invalid password). The login lines show the application as `[unknown]`; the session's later lines carry it
  (`DBeaver 26.3.0 - Main <shop>`).
- Login lines measure the cost of a connection: a client through the tunnel took 370–390 ms to set up, 130 ms of it for
  the password check; the app from its own server 49–60 ms. The app's sessions carry `shop-app`.
- The master password was rotated once with these settings on: around the rotation the log holds no `ALTER ROLE`, no
  password and no verifier; RDS's internal user logged only its logins.
- From 1 to 14 December, with `rds.force_autovacuum_logging_level` at its default, the log held no autovacuum line at all.
- The evening reset: on 14 December `pg_stat_wal.stats_reset` and `pg_stat_statements_info.stats_reset` both read 11 December
  18:00:54 UTC, the second of the crash recovery in that evening's stop; the weekend and Monday's clean start kept them.
- The upgrade from 18.6 to 18.7 (a security release), first on a restored copy, then on the database: each was away for about 47
  seconds. The database shut down cleanly, without a crash recovery. The app answered 64 requests with 503 and reconnected by itself.
  The rows written that morning before the upgrade match the app's log exactly (1,244 events, 263 orders, 263 payments, 212 reviews).
  No alert fired, and the next plan showed no changes.
- The first size snapshot ran on 21 December at 18:30 Berlin time, started by the schedule: 8 seconds, 27 rows (the database, every
  table and every index). The morning check reads its result.
- The first daily upkeep, started by hand on 25 December, took 57 seconds with all steps done: the ratings 3 s, the daily sales 4 s (3,672 rows), the
  lists until yesterday 14 s, those of the load tests' period 28 s (300 rows each). The background traffic paused; no request failed, no alarm fired. For
  two minutes the server swapped, up to 2.2 MB/s. While the lists were calculated the whole database was slow for about 15 seconds: a new connection took
  3.5 s, and one round of the exporter's queries failed at its limit of 5 s, so the dashboards miss one point.

## Outcome and further improvements
The database is private, encrypted and ready for the investigations. Recommended improvements: clients verify the server's certificate
(`sslmode=verify-full`) and longer backup retention on a paid plan.
