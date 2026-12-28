# ADR-0009: Metrics with Prometheus and Grafana on a monitoring server, fed by Alloy

## Context
Load tests (k6) and the app produce numbers that must be seen over time and compared between runs: request rate, errors and
duration per endpoint, statement duration as the app sees it, and the servers' CPU, memory, disk and network. The goal asks
for central metrics with low overhead, inside the private network, reachable only from the company network.

The app listens on the app server's localhost only (ADR-0008), and nothing in the VPC accepts connections it doesn't need.

## Decision
A second private server, the **monitoring server** (`t4g.small`, 20 GB, same schedule as the app server), runs Prometheus and
Grafana in Docker Compose. On the app server, **Grafana Alloy** collects and **pushes**:

```
app server:  Alloy ── scrapes ──> app /metrics (localhost:8000) and the server itself (node metrics)
             Alloy ── remote write, port 9090 ──> monitoring server: Prometheus <── Grafana (localhost:3000)
             k6 ── OpenTelemetry (OTLP over HTTP), port 9090 ──┘
monitoring:  Prometheus ── scrapes ──> postgres_exporter (same server) ── port 5432, TLS ──> database (login shop_monitor)
             Grafana ── HTTPS, the server's role ──> CloudWatch: the database instance's metrics, the app's and the database's log
             Grafana ── port 5432, TLS ──> database: its statement statistics and the size history (login shop_monitor)
monitoring and NAT server: CloudWatch agent ── HTTPS ──> CloudWatch: the server's own figures
laptop:      tunnel.ps1 grafana ── SSM port forwarding ──> Grafana
```

- **Network:** the monitoring server's security group accepts port 9090 from the app server's group only; the app server's group
  gets one outbound rule to it. (A second pair of rules, port 4318, is for the traces: [ADR-0015](0015-traces.md).) Grafana listens on the monitoring server's localhost, so the only way to it is an SSM
  session (operator role, company address). Alloy's status page also stays on localhost.
- **Push, not scrape:** Prometheus runs with `--web.enable-remote-write-receiver` (Alloy) and `--web.enable-otlp-receiver`
  (k6, [ADR-0010](0010-traffic-generator.md)) and scrapes only itself. OpenTelemetry metrics may arrive up to 30 minutes
  out of order (`out_of_order_time_window`, as the Prometheus guide recommends). The app keeps
  listening on localhost, and the monitoring server needs no route to the app server. When the monitoring server is down,
  Alloy keeps the samples in its write-ahead log and sends them later.
- **Configuration from Git:** the compose files, `prometheus.yml`, Grafana's data sources and the dashboards are in
  [`modules/observability/files`](../../terraform/modules/observability/files). Terraform writes them into two SSM documents
  (`datasite-obs-stack`, `datasite-app-stack`); an SSM association runs each document on its server, and again on a new
  server. The script ([`install.sh`](../../terraform/modules/observability/scripts/install.sh)) replaces the files as a whole,
  recreates the containers and fails unless all of them run after 60 seconds. Terraform waits for an association's success
  (up to 15 minutes) only when it creates the association, so a changed document replaces its association: every change
  waits for the server, and a broken configuration fails the apply. Each file's folder is computed with `/` as separator,
  not with `dirname()`, which returns `\` on Windows.
- **Limits:** memory per container (Prometheus 700 MB, Grafana 350 MB, Alloy 200 MB), Prometheus keeps 30 days and at most
  12 GB. An alarm mails when the server's disk is more than 80 % full ([ADR-0013](0013-database-alerts.md)). Images are pinned by digest. Grafana's own update of its plugins at every start is switched off
  (`GF_PLUGINS_PREINSTALL_AUTO_UPDATE`): it replaced plugins of the pinned image with newer ones from the internet.
- **The containers' own output:** CloudWatch Logs, 14 days: `/datasite/obs` for Prometheus and Grafana, `/datasite/agents`
  for Alloy and the background traffic ([ADR-0012](0012-central-logs.md)).
- **Grafana without its own login:** anonymous access with the Admin role, login form off. The tunnel is the authentication.
  Dashboards are provisioned from Git and can't be changed in the browser.
- **Dashboards:** *Service* (requests per route and status, 5xx share, duration p50/p95/p99, statement duration per query,
  pool wait, failed statements), *Servers* (CPU, memory, disk and network of all three servers; Prometheus' own memory and intake) and *Load test*
  (k6: requests, unexpected answers, duration and time to first byte per endpoint, virtual users; selectable by profile,
  [ADR-0010](0010-traffic-generator.md)), *Request* (the steps of one request, and which steps take the time,
  [ADR-0015](0015-traces.md)), and *Database*, *Errors*, *Database log*, *Queries* and *Storage and indexes* (below).
  The `loadgen` workflow checks that every k6 and database metric and label a dashboard uses arrives in Prometheus, that Grafana
  loads every file, and that every panel that asks the database itself gets the right answer.

**The database exporter.** The app's metrics show its own side of the connections (pool wait, failed statements); who holds the
database's connections, in which state, and how close that is to the limits ([ADR-0007](0007-application.md), connection budget)
can only be read inside PostgreSQL:

- **Exporter:** `postgres_exporter` 0.21.1 on the monitoring server, scraped by Prometheus every 30 s inside the compose project's
  network (no published port). Default collectors only; the figures of single statements and indexes come from the database
  itself (below).
- **Login:** `shop_monitor` ([migration 0007](../../db/migrations/0007_monitor_login.sql)), member of `obs_monitor` and so of
  `pg_monitor`: the statistics of every session and statement, no table data. Limit 4 connections, 2 of them for the exporter: it
  keeps one and opens one more for every scrape (its source, 0.21.1: the collectors connect and disconnect per scrape, the older
  code path keeps a connection). The other 2 are Grafana's. Its statements stop after 5 s, a scrape after 10 s. The migration, and
  the later one for the limit ([0014](../../db/migrations/0014_monitor_connection_limit.sql)), need the administrator, because
  creating or changing a login needs a right the migration login does not have.
- **Network:** the database's security group accepts 5432 from the monitoring server's group, and that group may send 5432 to it.
  Both rules are made in `40-observability`, the stack after the database's; it finds the database's group by its name, so
  `20-data` needs no new output.
- **TLS:** `sslmode=verify-full` against the region's RDS certificate authorities. The bundle is downloaded at install and checked
  by its SHA-256 checksum (the same file as in the app's image).
- **Password:** `db/set_app_password.py --role shop_monitor` stores it in the secret `aws-datasite/monitor-db`, which only the
  monitoring server's role may read (an explicit deny for everybody else, as for the app's secret, [ADR-0006](0006-application-database-login.md)).
  Before `install.sh`, the monitoring server's document runs [`database_login.sh`](../../terraform/modules/observability/scripts/database_login.sh):
  it reads the secret and the database's address (the parameter of `20-data`), writes the password, the address and the
  certificate file to `/etc/datasite/postgres-exporter` (password and address readable by root and the exporter's user only, not
  in the folder `install.sh` replaces), and switches on the exporter's compose profile. While the secret has no value, the exporter
  is not started, Grafana finds empty files, and the apply goes on; any other problem (no right to read, no address, another
  checksum) fails the apply. A refused read of the secret or the address is first asked again, every 5 s, 12 times in all (about a minute): the apply that
  makes the read rights starts the script a second later, and a new IAM right can take seconds to reach every AWS server. The
  exporter and Grafana read the password when they start: after a new password the association runs once more.
- **Dashboard *Database*:** reachable or not; client connections in use against those usable by logins (`max_connections` minus
  `superuser_reserved_connections` and `reserved_connections`); connections by login and by state; each login's limit; the longest
  open transaction. Only client connections count (parallel workers and background processes take no connection slot). The
  exporter's connection for the running scrape is not in its own count (the query leaves out its own session).

**CloudWatch in Grafana.** Prometheus doesn't know the instance's memory, disk burst and CPU credits (only AWS measures them),
and the logs are in CloudWatch ([ADR-0012](0012-central-logs.md)). Grafana reads both from there, so that an error and its
possible causes are on one page, on one time axis:

- **Credentials:** no key. Grafana takes the monitoring server's role. The server gives its credentials only to the host's own
  network (hop limit 1, [ADR-0004](0004-servers-and-automatic-stop.md)), so Grafana runs in that network, listens on
  `127.0.0.1` only and reaches Prometheus by its localhost port. Prometheus and the exporter stay in the compose project's network.
- **Rights** (policy `grafana-read-cloudwatch`): read metrics; ask Performance Insights about this database, and no other; search
  the app's log group and the PostgreSQL log group, and no other. A pattern as group name or as database is refused by the module.
- ***Errors***, from the effect to the cause: the app's error answers by kind and route; on the same time axis the database's
  reachability, the app's failed connection attempts and its pool, the instance's free memory, swap, disk burst and reads, and the
  statements the database stopped and the logins it refused; then the failed requests, and everything the app wrote about the
  one request whose ID is typed in.
- ***Database log***: warnings and errors by code, slow statements by name (count, duration) and with their plans, stopped
  statements, logins by program, refused logins. The searches take the lines apart by the database's `log_line_prefix`
  ([ADR-0005](0005-database.md)).
- ***Database*** also shows the instance: CPU, credits, memory and swap, swap traffic, what the processors do, disk burst, reads
  and writes, queue, free storage.
- **Swap traffic and processor time** come from Performance Insights, which measures inside the instance's operating system.
  CloudWatch's own metrics show how much memory is swapped out, not how much moves, and its CPU figure leaves out the time spent
  waiting for the disk: in one minute of a load test it was 31 %, while the processors waited 73 % of the time. CloudWatch
  passes the question on (metric math function `DB_PERF_INSIGHTS`), with the rights of the one who asks, so Grafana needs no
  further data source. The function wants the database's resource ID: Terraform finds the database by its name and fills the ID into the dashboard
  and into the right.
- **Every search names one log group.** Grafana tells groups apart by their ARN, the files contain only names (an ARN holds the
  account's number), and of several groups without an ARN it keeps one.
- **Read only when somebody looks:** *Errors* and *Database log* open with 3 hours and don't refresh by themselves; *Database*
  refreshes every 5 minutes.

**The monitoring and the NAT server's own figures.** Alloy measures the app server only. When the monitoring server runs out of memory or
the NAT server out of processor time, every other figure and every download suffers, and nothing would show it:

- **Amazon's CloudWatch agent** runs on both, installed from the servers' own Amazon Linux repository, as the user `cwagent`. Once a
  minute it sends five figures: processor busy, memory available, disk `/` in use, bytes received and sent. It only sends, so neither
  server gets a new port or a new inbound rule.
- **Installed like everything else on the servers:** one SSM document and one association per server (`datasite-obs-metrics`,
  `datasite-nat-metrics`), with the settings from [`files/server`](../../terraform/modules/observability/files/server/cloudwatch-agent.json). The apply waits, and
  fails unless the agent runs 20 seconds after its start and starts again at the next boot. The NAT server's startup script stays
  as it is: a changed one replaces the server.
- **Right:** `cloudwatch:PutMetricData`, limited to the namespace `aws-datasite/servers` by a condition. `10-network` gives it to the NAT server's
  role, this stack to the monitoring server's.
- **One name per server:** the only dimension of ours is `Server` (`obs`, `nat`), not the host name or the instance. A recreated server goes on in
  the same line, and makes no new set of paid metrics.
- ***Servers* mixes two sources in one panel:** the app server's line comes from Prometheus, the other two from CloudWatch with a search
  expression. The agent sends network bytes since its last report, so the panels add them up and divide by the period.
- **The agent leaves out a misspelt setting without a word.** So a test compares every key, and another one compares the names and dimensions
  the agent sends with those the dashboard asks for.

**The database itself in Grafana.** Two questions have no metric: how many pages a statement reads, and how big each index is and
whether it is used. PostgreSQL answers both, the first in `pg_stat_statements`, the second in its counters and in the daily
snapshots of `ops.size_history` ([ADR-0005](0005-database.md#size-history)). Grafana asks it directly, when somebody looks:

- **Data source *Database*:** Grafana's own PostgreSQL plugin, part of its image, with the exporter's login `shop_monitor`. It can read
  statistics and `ops`, no table of the shop, and a statement stops after 5 s. At most 2 connections, none older than
  10 minutes; [the connection budget's test](../../app/tests/unit/test_connection_budget.py) compares that number
  with the login's limit and the exporter's need.
- **Password and address** come from files, which the provisioning file only names (`$__file{…}`). `database_login.sh` writes a copy of
  both for Grafana's user, next to the exporter's. Grafana refuses to start when a named file is missing. So while the login has
  no password the script leaves empty files: only the panels that ask the database show an error, every other panel and every alert works.
- **TLS:** `verify-full` with the same certificate file as the exporter.
- ***Queries***, from the time to its cause: time spent, calls, average and p95 of each of the app's statements over time (the
  app's metrics); then everything the database ran since its counters were reset: the work of each login, and the 40 statements with
  the most time, with pages per call, pages from disk, temporary pages and rows. The app's statements appear by their name
  ([ADR-0007](0007-application.md)). The database's counters start again every evening, so these tables show the work since the
  morning, and one panel says since when.
- ***Storage and indexes***: size of the database, of every table and index, now and day by day; growth in the chosen time; each index with its
  size and its scans, added up over all days of the chosen time; and the upkeep of each table: new, changed and dead rows, at how many dead rows
  VACUUM starts, and when it last ran.

Code: [`modules/observability`](../../terraform/modules/observability/main.tf), [`live/40-observability`](../../terraform/live/40-observability/main.tf),
[`scripts/tunnel.ps1`](../../scripts/tunnel.ps1), [`db/migrations/0007_monitor_login.sql`](../../db/migrations/0007_monitor_login.sql),
[`0014_monitor_connection_limit.sql`](../../db/migrations/0014_monitor_connection_limit.sql).

## Alternatives considered
| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Prometheus on the app server | No second server | 2 GB shared by the app, k6 and Prometheus: a load test would disturb its own measurement; monitoring fails with the app | Measurements must not compete with what they measure |
| Prometheus scrapes the app across the network | The common pattern | The app would have to listen beyond localhost, and the app server would accept connections | Push keeps the app server without any inbound rule |
| Amazon Managed Prometheus + Managed Grafana | No server to run | Managed Grafana needs IAM Identity Center or SAML (not available here); per-sample and per-user prices; endpoints outside the VPC need interface endpoints (≈ $8/month each) | Cost, and the access model |
| CloudWatch metrics and dashboards | Already there | Custom metrics cost per metric; no PromQL; k6 and the app speak Prometheus | Less suited, and more expensive per metric |
| Configuration copied by hand or in user data | Simple | By hand: not reproducible. User data: runs once at the first boot, and a change replaces the server and its data | SSM association applies every change, through the approved pipeline |
| Grafana with its own admin password | A second factor | The password would live in Secrets Manager or the Terraform state, for a page only the tunnel reaches | The tunnel already limits who and from where |
| Database exporter in Alloy on the app server (`prometheus.exporter.postgres`) | No new network path: the app server already reaches the database | Database metrics stop when the app server stops or breaks; the app server holds a second database password | Monitoring stays off the server it watches |
| CloudWatch `DatabaseConnections` only | No login, no new rule | One number: no split by login or state | Does not show who holds the connections |
| IAM authentication for the exporter's login | No password to keep | A token lasts 15 minutes; the exporter reads its password once, at start | Not usable with this exporter |
| Exporter started without its password, retrying | One step less | Without its password file the exporter stops at once; `install.sh` then fails the apply | A compose profile waits for the login instead |
| A fixed pause in Terraform after the read rights are made (`time_sleep`) | Nothing changes on the server | A guess: too short and the apply still fails, too long and every apply waits; another provider | The script asks again only when it is refused, and stops as soon as the right works |
| YACE, a container that copies CloudWatch metrics into Prometheus | One query language and one store for all metrics; kept 30 days with the rest | One more container with the role's credentials; it reads every metric every few minutes, watched or not; metrics only, the logs would still need Grafana's CloudWatch source | One source covers metrics and logs, and is asked only when a dashboard is open |
| Alloy or a node exporter on the NAT server, too | One source for all servers | Prometheus would need a way into the NAT server, or the NAT server one to Prometheus; Docker on a 1 GB router; and the monitoring server's own figures would end with Prometheus | The agent only sends, to a place that doesn't run on the servers |
| EC2's built-in metrics for the two servers | Nothing to install | No memory and no disk usage, which are the figures that matter on small servers; processor and network every 5 minutes | Half the question |
| The CloudWatch agent on the app server as well | One source for all servers | Paid metrics for figures that Prometheus has every 15 seconds; the load tests need those | Alloy stays |
| RDS Enhanced Monitoring for swap traffic and processor time | Every value of the operating system, also per process | Arrives as log lines: every panel a paid search instead of a metric; one more role, and a change of the database instance | Performance Insights already has these values, at no extra setup |
| Database Insights, advanced mode | Publishes the same values as CloudWatch metrics, kept for months | A paid mode | The free mode answers the same question for 7 days |
| Hop limit 2 for the monitoring server | Grafana could stay in the compose network | The role's credentials become readable for every container, also Prometheus and the exporter | Only the container that needs the role gets it |
| An access key for Grafana's CloudWatch source | Works from any network | A static key to store and rotate | The server already has a role |
| The exporter's `pg_stat_statements` collector for the statements | Kept 30 days in Prometheus; alerts could use it | A series per statement and login every 30 s, watched or not; it has no page counts, which are the figure to compare before and after a change | The app's metrics already show each statement's time and calls over days |
| The exporter's own queries (`--extend.query-path`) for sizes and pages | Everything in Prometheus | Marked as deprecated by the exporter; sizes kept 30 days only | The size history is already in the database, without an end |
| A login of its own for Grafana | Its own limit and password | One more secret (about $0.40 a month) and password to rotate, for the same rights on the same server | The same login, with room for both |
| Performance Insights for the statements | No connection to the database | Lists only the statements caught in its load samples, so none that became fast; 7 days | The question is asked before and after a change, and after it the statement is fast |
| Every failed read asked again | Covers short outages too | A missing secret value or a key that can't decrypt would wait a minute before it is reported; the AWS CLI already retries throttling and server errors | Only a refusal can be a right on its way |

## Consequences
- **Cost:** about $8 a month on the working-hours schedule (server and its 20 GB disk); the disk is charged while it is stopped.
- **Security:** a new listening port (9090) inside the VPC, reachable from the app server only. Anyone who can open an SSM session
  on the monitoring server is Grafana admin. Remote write and the OpenTelemetry receiver accept any series from the app server.
- **Availability:** while the monitoring server is stopped or being recreated, nothing is shown; Alloy sends what it kept
  (its write-ahead log holds about two hours). An apply that changes a file restarts the containers (a few seconds without data).
  When Grafana or Prometheus stops in working hours, an alarm in CloudWatch mails it ([ADR-0013](0013-database-alerts.md)).
- **Alloy reads the app server's `/proc`, `/sys` and file system** (read-only) for the node metrics, and runs in the host's network.
- **Apply depends on the servers:** an apply that changes a document waits for the server; outside the schedule it times out.
- **Grafana can use everything the monitoring server's role may do:** besides the CloudWatch rights, that is reading the exporter's
  database password (statistics only, no table data; Grafana logs in with it itself) and the SSM agent's rights. Whoever opens
  the tunnel may open a session on that server anyway; new is that a flaw in Grafana or in one of its plugins would reach this far too.
- **CloudWatch's prices:** the two servers' 10 metrics cost $0.30 each for a full month, counted by the hour; in the working hours that is about
  4 of the 10 free ones. Reading metrics costs $0.01 per 1,000 (*Database* asks for 18 at every refresh, *Servers* for 10, *Errors* for 5); log
  searches cost by the data they read, which at 3 hours is a few MB. No metric is copied, so CloudWatch's own retention
  applies, and Prometheus rules can't use these metrics.
- **Performance Insights' limits:** 7 days back, and at most 1,440 values per question: one a minute, so these two panels show the
  newest 24 hours of a longer range. Prometheus rules can't use the values. The right also returns the database's load by
  statement, with the statement's text, which the exporter's login sees too.
- **A recreated database has a new resource ID:** the two panels say "not authorized" until this stack is applied once more.
- **Whoever opens Grafana can send the database any statement** as `shop_monitor`: reading only what this login may read (statistics,
  the size history and the texts of statements, in which the app's values appear as `$1`), 5 s each, two at a time.
- **Grafana keeps the database password** in its own volume too, encrypted with a key that is on the same disk: as well protected
  as the files next to it, not better.
- **The statement names need the new text:** `pg_stat_statements` keeps the text a statement had when it was first counted, so after a
  change of a name the old text stays until the counters are reset, usually until the next morning.
- **The exporter:** the monitoring server is a second client of the database on 5432. Its login sees every session's statement
  text (`pg_monitor`), but no table data; root on the monitoring server can read its password. Every scrape is a login (TLS,
  SCRAM) and a few catalogue queries: 120 logins an hour, each logged by the database (log lines: [ADR-0005](0005-database.md)).
  The secret costs about $0.40 a month. A right that is really missing fails the apply only after about a minute of asking.

## Validation
- Module tests ([`observability.tftest.hcl`](../../terraform/modules/observability/tests/observability.tftest.hcl), mocked AWS):
  only the app server's group reaches port 9090; the app server may send there; Alloy sends to the monitoring server's address;
  each association targets its server, follows the newest document version and is waited for; no document contains `{{`
  (SSM would read it as a parameter; the test found such a comment in the first draft); reserved prefixes and images without
  digest are refused.
- File tests ([`test_observability_files.py`](../../scripts/tests/test_observability_files.py)): every container has a memory limit
  and restarts; every image comes from the pinned list; only Prometheus publishes a port beyond localhost; Grafana listens on
  localhost; Alloy opens no port; dashboards use the provisioned data source and only metrics the app defines.
- Read-only plan against the real account: 17 to add, 0 to change, 0 to destroy; the monitoring document is 7.5 KB of SSM's 64 KB.
- The database exporter, offline: module tests (the database lets in only the monitoring server's group, on 5432 only, and that
  group sends 5432 only to the database's group; the login is prepared on the monitoring server only, before the containers
  start, from its own secret and `20-data`'s parameter; the server's role may read that one parameter); file tests (no port, the
  password from a file and not from a setting, a read-only container without capabilities, started through its profile only,
  scraped by name not more often than every 30 s); [`test_database_login.py`](../../scripts/tests/test_database_login.py) runs
  `database_login.sh` with stand-ins for the AWS CLI and `sleep` (with a password: login written, profile on; without: profile
  off, apply goes on, nothing asked twice; a certificate file with another checksum, or a secret that can't be decrypted: apply
  fails at once; a read of the secret or of the address refused twice and then allowed: asked three times with two pauses of
  5 s, login written; refused for good: apply fails after 12 attempts and 11 pauses; the password never printed nor an
  argument; files 0400; the umask restored for `install.sh`). The `loadgen` workflow runs the same image with the same flags
  against PostgreSQL 18 with the migrations' `shop_monitor`: every database metric and label of the *Database* dashboard must
  arrive in Prometheus, and every collector must succeed. 21 planted mistakes (module, files, script, the workflow's flags, names,
  connection budget): 20 caught on the laptop; the 21st (password file readable by everybody) by a test that runs on Linux only.
  The four tests of a refused read failed on the script without the second attempt; 8 planted mistakes in it (no second attempt,
  every error asked again, no end to the attempts, 20 attempts, no pause, the address read without it, a failure that doesn't
  stop the script, a missing password that fails the apply) were all caught.
- Read-only plan with the exporter: 7 to add (2 security group rules, the secret, its policy and read right, the parameter read
  right), 1 to change (the monitoring document), 1 to destroy (its association, replaced).
- First apply with the exporter: everything was made except the association. On the monitoring server, `GetSecretValue` was
  refused ("no identity-based policy allows"); its read right had been created one to two seconds before. The IAM simulator
  allows that read with the right as it was created, and Terraform marked the association as tainted. After the password was
  set, the next plan replaced only that association (1 to add, 1 to destroy), so the right stayed as it was; seven minutes
  after the refusal, the new association read the secret and succeeded with `login ready`, and Grafana, Prometheus and the
  exporter running. The new right had not yet reached every AWS server at the first read. Hence the second attempt above.
- Running: the database log shows the exporter (`application_name=obs-exporter`, SSL) logging in every 30 s, one connection kept
  and one per scrape (36 logins and 35 disconnections in 18 minutes), 37 to 81 ms to set up a login (median 38 ms over 66), no
  errors and no statement timeouts: about 360 log lines an hour. In Prometheus `pg_up` is 1, all 15 collectors succeed,
  `max_connections` is 78, and the sessions by login are the app 2, the exporter 1 (its scrape not counted) and `rdsadmin` 2.
  The *Database* dashboard is provisioned. The plan of `20-data` after the apply shows no changes: the database's stack does not
  take the new rule in its security group for a difference.
- CloudWatch in Grafana, offline: module tests (the role searches only the groups it is given, writes nothing, a name with a pattern
  is refused; both data sources get their values); file tests (only Grafana uses the host's network and it listens on localhost;
  no key in the data source; no account number in a dashboard; no automatic plugin update; the log dashboards don't refresh by
  themselves); [`test_log_dashboards.py`](../../scripts/tests/test_log_dashboards.py) takes the searches' patterns and applies
  them to lines built from the database's own `log_line_prefix`, checks that the app writes the fields the searches use and that
  every search names one group; [`test_names_match.py`](../../scripts/tests/test_names_match.py) checks that the stacks make these
  groups. 27 planted mistakes, all caught.
- The `loadgen` workflow starts the pinned Grafana with these files and settings: all 6 dashboards and both data sources are
  loaded, Grafana reaches Prometheus, the CloudWatch plugin is there, and the only port opened is `127.0.0.1:3000`.
- Every search and every CloudWatch metric of the dashboards was run against the account with a read-only login: all returned
  rows. Two searches were refused first (a field made by `parse` can't be named again by `fields`); they use `display` now,
  and a test checks it.
- The IAM simulator with the role's permissions boundary answered 20 of 20 questions as intended: metrics and the two groups
  allowed, other groups and every change denied.
- In the account: the plan showed 2 to add, 1 to change, 1 to destroy, and nothing in the other stacks. The server's hop limit is
  still 1 and its security group has no new rule. Grafana's log shows `address=127.0.0.1:3000`, the CloudWatch source, and no
  plugin installed or updated after the start. Through the tunnel it answered the *Database* dashboard's 7 CloudWatch and 8
  Prometheus panels without an error, with the role's credentials.
- Found there: the server runs version 12.11.5 of the CloudWatch plugin, the image holds 12.11.3. An earlier automatic update had
  put the newer copy into Grafana's volume, where it stays; a new server starts with the image's version.
- Swap traffic and processor time, with a read-only login: `DB_PERF_INSIGHTS` gave the same values as Performance Insights itself,
  minute by minute, for a load test. CloudTrail shows CloudWatch asking Performance Insights as the caller's role, one call per value
  asked for. All 18 questions of the *Database* dashboard, built from the file as the plugin builds them, returned data. Over a week
  the function answered with the newest 24 hours at 60 s; it refuses 900 s, which Grafana's automatic period would choose.
- The unit of the swap traffic (AWS writes only "KB"), from the instance's `SwapUsage`: in three minutes in which memory almost only
  moved out, the swap in use grew by 56 times the net figure, close to the 60 seconds of a minute. So it is KB per second.
- The normal and bad values in the two panels' descriptions are measured: 4 hours of one day, with load tests in it.
- The plugin's source, in both versions (12.11.3, 12.11.5): it passes such an expression, its period and its label on unchanged.
- The right, in the IAM simulator with the permissions boundary: this database allowed; another database, and another action of
  Performance Insights, denied.
- On the server: both panels show their lines, with a load test in them. CloudTrail shows six requests by the monitoring server's role for
  one look at the dashboard, one per value, all allowed.
- Offline: module tests (the right names the given database only, the dashboard gets its ID, a pattern or the database's name is
  refused) and file tests (only metrics that exist, no ID in the file, only periods the function takes, no panel over another
  one). 25 planted mistakes, all caught.
- The database in Grafana, offline: [`test_database_login.py`](../../scripts/tests/test_database_login.py) (Grafana's own copy of the login, for
  its user only; empty files without a password), file tests (the password and the address come from files that are mounted, the
  server's certificate and name are checked, every column with a unit is one its statement returns, no panel over another one), the
  connection budget (Grafana's 2 and the exporter's 2 fit into the login's limit) and
  [`test_database_panels.py`](../../scripts/tests/test_database_panels.py) (the check below names each of 13 wrong figures and a panel without an answer).
  26 planted mistakes, all caught.
- The `loadgen` workflow starts the pinned Grafana next to PostgreSQL 18 with TLS and the migrations' `shop_monitor`, and asks it for
  every panel of the two dashboards that asks the database ([`ci_check_database_panels.py`](../../scripts/ci_check_database_panels.py)). It first adds a made-up earlier day to the
  size history and an index nobody uses, and then checks the figures against the database: growth, scans added up over two days,
  the unused index, the app's statements by name, one or two encrypted connections. The live test of the alerts starts the same
  Grafana with empty login files, as on a server whose login has no password yet: every alert must still fire and recover.
- The database in Grafana, on the server: the installation reported the login ready for the exporter and for Grafana, and the data
  source's own test answered "Database Connection OK". The first look at the two dashboards asked the database 13 times, once for each
  panel that needs it (3 in *Queries*, 10 in *Storage and indexes*); all were answered, in 1 to 63 ms, and the database logged no error.
- The two servers' own figures, offline: module tests (each server reports under its own name, the right names one namespace and one action,
  the apply runs the newest document and waits), [`test_server_metrics.py`](../../scripts/tests/test_server_metrics.py) (every setting; what the agent sends is
  what the dashboard asks for; the install script with stand-ins: installed once, settings kept, failure when the agent doesn't
  run or wouldn't start at the next boot), file tests (three servers in each panel, no refresh more often than every 5 minutes).
  41 deliberate mistakes, each planted alone in a copy, all caught.
- The settings against the agent's own schema and source (version of the main branch), the search expressions against CloudWatch with a
  read-only login on RDS metrics of the same form: calculated and labelled as intended.
- The right in the IAM simulator with the permissions boundary, for both roles: this namespace allowed, another one denied.
- On the servers, after the apply: both installations succeeded within the apply, with the agent running 20 seconds after its start. All 10
  metrics arrived under the names and dimensions the dashboard asks for, and its search expressions returned a value for every one of the
  first 27 minutes. Monitoring server: processor 1 to 2 % busy after the containers' start, 41 % of the memory and 25 % of the disk in
  use. NAT server: below 1 %, 27 % and 27 %. The heartbeat went on every minute, the app answered without an error, the NAT server was
  not replaced, and the next plan showed no changes.
- First apply: 16 of 17 created. The monitoring server's association succeeded after 2.5 minutes. The app server's association
  failed within a second with AccessDenied, before anything reached the server (the agent log has no trace of it, and the
  command was sent by the SSM service like the successful one). Started once more by hand with `start-associations-once`,
  it succeeded; the cause was not found. Terraform then replaced the association in the next apply.
- In Grafana through the tunnel: the *Service* dashboard showed the app's requests. *Servers* showed nothing: the unix exporter
  labels its series `job="integrations/unix"`, and `job_name` does not replace it. A relabel rule now sets `job="node"`, and a
  file test checks that every job a dashboard filters on is one that arrives (it failed on the old configuration). After that
  apply, *Servers* shows CPU, memory, disk and network.
- An apply that changed both documents ended at 14:44:09 UTC, while both servers finished their install at 14:45:09 (SSM
  association history): an updated association does not make Terraform wait. Hence the replacement on every change; a file
  test checks that rule. The next change (the *Load test* dashboard) replaced the monitoring server's association: the apply
  step took 97 seconds and ended at 15:23:29 UTC, after the server's install had finished at 15:23:16.
- A read-only plan from Windows showed both documents changing, although nothing had changed: `dirname()` had written
  `grafana\dashboards`, and three files had Windows line endings in the working copy (stored with LF in Git). After the fix,
  the plan from Windows shows no changes; a module test fails with `dirname()` on Windows.

## Outcome and further improvements
Prometheus and Grafana run on their own server and receive the app's and the app server's metrics; k6 sends its results to the
same Prometheus; the database exporter adds the database's connections; Grafana shows them next to the instance's CloudWatch
metrics and both logs, asks the database itself for its statements, sizes and index use, and sends alerts
([ADR-0013](0013-database-alerts.md)). Amazon's agent adds the monitoring and the NAT server's own
figures. Recommended next: alerts on their memory and disk.
