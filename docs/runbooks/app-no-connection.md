# Runbook: the app gets no database connection

- **Trigger:** Grafana rule `app-no-connection`: the database answers the monitoring server, but more than 5 requests a minute fail for
  want of a connection, for 3 minutes
- **Severity:** critical: these users get a 503

## What it detects
The database is up, and the app still can't use it: all its connections are busy, its login is refused, or its connections break.
If the database itself is away, [db-down](db-down.md) reports it and this alert stays quiet.

## Why this threshold
- Counted from the app's log from 1 to 11 December 2026: after the morning start, requests failed this way in the two heavy load tests
  (4 and 7 December) and on no other occasion. In those tests it was up to 282 a minute.
- 5 a minute is about 5 % of the background traffic. One broken connection stays below it.
- 3 minutes, because the rule looks at the last 2 minutes: the failures of an outage that is just over must not raise a second alarm.

## Investigation steps
1. Grafana (`.\scripts\tunnel.ps1 grafana`), dashboard *Errors*, "Error answers per minute, by kind". The kind names the cause:

   | Kind | Cause | Look at |
   |---|---|---|
   | `pool_exhausted` | All 4 connections of the app are busy for longer than 5 s | Step 2 |
   | `login_failed` | Wrong password, or the login is locked | Dashboard *Database log*, "Refused logins" |
   | `connection_lost` | Connections break | *Database log*: a restart, or sessions ended by hand |
   | `connection_limit_role`, `connection_limit_server` | No connection left | [db-connections-high](db-connections-high.md) |
   | `database_unreachable`, although the exporter gets in | The network between the app and the database, or the database is too busy to accept | Last runs of the `infra` workflow; "Disk: requests waiting" on *Database* |

2. `pool_exhausted`: what keeps the connections busy? Is a load test running (dashboard *Load test*)? Otherwise, in the database
   (`.\scripts\tunnel.ps1 db`):
   ```sql
   select pid, now() - query_start as running, state, wait_event_type, wait_event, pg_blocking_pids(pid) as blocked_by, left(query, 120) as query
   from pg_stat_activity where usename = 'shop_app' order by query_start;
   ```
   `blocked_by` filled: another session holds a lock, see [db-long-transaction](db-long-transaction.md). `DataFileRead`: slow
   statements, see [db-statement-timeouts](db-statement-timeouts.md).
3. One failed request in detail: dashboard *Errors*, "Latest requests the app could not answer (5xx)", then its request ID in the box at the top.

## Fix / mitigation
- **Load test:** it ends by itself (at most 50 minutes).
- **Slow or blocked statements:** `select pg_cancel_backend(<pid>);`, or end the session that holds the lock.
- **Since a deploy:** deploy the previous version ([deployment.md](../deployment.md)).
- **The password:** set it again ([ADR-0006](../adr/0006-application-database-login.md)).
- Don't make the pool larger: 10 connections instead of 4 brought the database to its knees
  ([ADR-0007](../adr/0007-application.md), "Connection budget").

## Recovery check
The kinds above are gone from "Error answers per minute", and the OK email comes about 2 minutes later.

## Tested
The workflow `alerts` takes the app's connections away whenever the rules change, with shorter times, and reads the emails
([ADR-0013](../adr/0013-database-alerts.md)).

| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-11 | The rule replayed over the app's log since 1 December | about 4 min after the first refusal | 2 min after the last | Once in each of the two heavy load tests, otherwise never |
| 2026-12-11 | Workflow `alerts`, shortened times: the app locked out | 119 s, one email with three other alerts | 57 s | |
| 2026-12-11 | Load test from the button `loadtest`: read-heavy, 5 requests a second for 5 minutes, seed 1 | about 4 min after the first refusal | about 2 min after the load ended | 200 to 270 requests a minute failed for want of a connection. One email when it fired, one when it ended |
