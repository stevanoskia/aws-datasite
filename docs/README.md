# Documentation

Docs are written **while** each part is built, not at the end. Every major decision is an ADR (Architecture Decision Record) that
answers the same questions: what, why, how, alternatives, why this one, drawbacks, how validated, outcome.

| Document | What it covers |
|---|---|
| [requirements.md](requirements.md) | The requirement checklist (IDs R1–R8, OPT) that every other document refers to |
| [deployment.md](deployment.md) | How changes are deployed, and how to go back |
| [schema.md](schema.md) | The database: tables, views, roles, generated data and the size baseline |
| [adr/](adr/) | Decision records, numbered in the order they were made ([template](adr/_template.md)) |
| [investigations/](investigations/) | PostgreSQL query investigations, one per query ([template](investigations/_template.md)) |
| [runbooks/](runbooks/) | What to do when an alert fires or a procedure is needed ([template](runbooks/_template.md)) |

## Decision records

| ADR | Title |
|---|---|
| [0001](adr/0001-ci-access-without-oidc.md) | CI access to AWS without OIDC |
| [0002](adr/0002-terraform-layout-and-state.md) | Terraform layout and state |
| [0003](adr/0003-network-isolation-and-private-access.md) | Network isolation and private access |
| [0004](adr/0004-servers-and-automatic-stop.md) | Servers and automatic stop |
| [0005](adr/0005-database.md) | Database |
| [0006](adr/0006-application-database-login.md) | The application's database login |
| [0007](adr/0007-application.md) | Application |
| [0008](adr/0008-deployment.md) | Deployment of the app |
| [0009](adr/0009-metrics-prometheus-grafana.md) | Metrics with Prometheus and Grafana |
| [0010](adr/0010-traffic-generator.md) | Reproducible traffic and background traffic |
| [0011](adr/0011-load-tests-from-the-pipeline.md) | Load tests from the pipeline |
| [0012](adr/0012-central-logs.md) | Central logs in CloudWatch Logs |
| [0013](adr/0013-database-alerts.md) | Alerts about the database and the app |
| [0014](adr/0014-banner.md) | A banner on the shop's pages while it has a problem |
| [0015](adr/0015-traces.md) | The steps of a request, as traces in Tempo |

## Query investigations

| Investigation | Cause and fix |
|---|---|
| [INV-01](investigations/01-order-history.md) | The order history of one customer read the whole `orders` table: an index on the customer and the time |
| [INV-02](investigations/02-order-payments.md) | Showing an order and changing its status read the whole `payments` table: an index on the order |
| [INV-03](investigations/03-orders-by-status.md) | The list of open orders read the whole `orders` table: an index without the delivered orders, and a statement that is never prepared |
| [INV-04](investigations/04-event-counts.md) | The event counts of a week read the whole `events` table: a BRIN index of 72 kB on the time, which summarizes new rows itself |
| [INV-05](investigations/05-top-products.md) | The top products of a period read all orders and all order lines: a statement that reads only the period's range of order numbers, with a BRIN index of 32 kB on the time |
| [INV-06](investigations/06-index-review.md) | Three large indexes were read by no statement: the key of `events` (323 MB) was removed; what every other index costs and why it stays |
| [INV-07](investigations/07-cleanup.md) | The list of open orders read more pages every day, because nothing cleaned up behind the moved orders: a limit of its own for autovacuum |
| [INV-08](investigations/08-lookups.md) | A product's newest reviews and a customer by email read whole tables: an index in the order of the time, a unique one on the address in small letters, what the read-heavy traffic still failed on, and what ended that |
| [INV-09](investigations/09-column-order.md) | Which column of an index comes first, how a condition must be written, and when a GIN index pays: six rules, and no change, because the shop's indexes and statements already follow them |

## Runbooks

| Alert | What it means |
|---|---|
| [`aws-datasite-db-disk-burst-low`](runbooks/db-disk-burst-low.md) | The database's disk burst credit runs out: the early warning before a crash |
| [`aws-datasite-db-reads-slow`](runbooks/db-reads-slow.md) | The database's disk answers slowly |
| [`aws-datasite-db-cpu-high`](runbooks/db-cpu-high.md) | The database's processors are busy: statements get slower, CPU credits are used up |
| [`aws-datasite-db-storage-low`](runbooks/db-storage-low.md) | The database's disk fills up |
| [`aws-datasite-db-memory-critical`](runbooks/db-memory-critical.md) | The database crashed and ran critically low on memory |
| [`aws-datasite-db-logins-failed`](runbooks/db-logins-failed.md) | Logins to the database are refused: an old password, or somebody guessing |
| [`db-down`](runbooks/db-down.md) | The database doesn't answer, or nothing is known about it |
| [`app-no-connection`](runbooks/app-no-connection.md) | The database is up, but the app gets no connection |
| [`db-statement-timeouts`](runbooks/db-statement-timeouts.md) | Statements reach the app's time limit of 30 seconds |
| [`db-long-transaction`](runbooks/db-long-transaction.md) | A transaction stays open, holds its locks and stops the cleanup |
| [`db-connections-high`](runbooks/db-connections-high.md) | The database's connections are nearly used up |
| [`db-deadlocks`](runbooks/db-deadlocks.md) | Transactions waited for each other, and PostgreSQL ended one of them |
| [`app-slow`](runbooks/app-slow.md) | The app answers, but slowly |
| [`app-errors`](runbooks/app-errors.md) | The app answers with server errors (5xx) |
| [`targets-down`](runbooks/targets-down.md) | No figures from the app, the app server or the database exporter |
| [`aws-datasite-obs-silent`](runbooks/monitoring-silent.md) | Grafana sends no sign of life, so its alerts would not come either |
| [`aws-datasite-obs-storage-low`](runbooks/monitoring-storage-low.md) | The monitoring server's disk fills up |
