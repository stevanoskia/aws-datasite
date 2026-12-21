# Runbook: statements reach the time limit

- **Trigger:** Grafana rule `db-statement-timeouts`: more than 5 requests failed in 10 minutes because their statement ran into the app's
  limit of 30 seconds (`statement_timeout`, answer 504)
- **Severity:** warning: single users are affected; but it came before the crashes too

## What it detects
Statements that normally take milliseconds take more than 30 seconds. PostgreSQL stops them, the user gets a 504, and the work was for nothing.

## Why this threshold
- From 2 to 11 December 2026 there was not one outside the load tests; the two heavy load tests had 19 and 10 within 5 minutes.
- On 1 December, between 06:00 and 07:00 UTC, there were 85 in an hour, about 14 in 10 minutes. The database crashed at 07:07.
- A single one can be bad luck with a lock, so one alone raises no alarm.

## Investigation steps
1. Grafana (`.\scripts\tunnel.ps1 grafana`), dashboard *Errors*, "Error answers per minute, by route": one route (its query) or all of them
   (the database as a whole)?
2. Dashboard *Database log*: "Statements stopped before they finished" shows which, "Latest slow statements, with their plans" why.
   `Seq Scan` on a large table: no index fits. Dashboard *Queries* shows whether that statement was slow before, too.
3. Dashboard *Database*: "Disk burst left" near 0 %? Then everything is slow: [db-disk-burst-low](db-disk-burst-low.md). "Longest open
   transaction" high? Then it may be a lock: [db-long-transaction](db-long-transaction.md).
4. Is a load test running (dashboard *Load test*)? The profiles contain heavy queries on purpose.

## Fix / mitigation
- **One query since a deploy:** deploy the previous version ([deployment.md](../deployment.md)).
- **One query that was always slow:** an index. Until then, take it out of the background traffic
  ([ADR-0010](../adr/0010-traffic-generator.md)).
- **Out-of-date statistics after a large change of the data** (the plan expects a few rows and gets many): `analyze <table>;`
- Don't raise the time limit: a longer statement holds one of the 4 connections longer.

## Recovery check
No new 504 for 10 minutes, then the OK email comes.

## Tested
The workflow `alerts` has statements stopped by a time limit whenever the rules change, and reads the emails
([ADR-0013](../adr/0013-database-alerts.md)).

| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-11 | The rule replayed over the app's log since 1 December | 2 and 4 min after the first 504 | about 10 min after the last ones | Once in each of the two heavy load tests, otherwise never |
| 2026-12-11 | Workflow `alerts`, shortened times: statements stopped by the limit | 119 s, one email with three other alerts | 57 s | |
| 2026-12-11 | The same load test as for [app-no-connection](app-no-connection.md) | not at all, rightly | | 5 statements stopped, and the rule wants more than 5 (the load tests of 4 and 7 December stopped 19 and 10) |
