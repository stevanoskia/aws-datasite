# Runbook: the app answers slowly

- **Trigger:** Grafana rule `app-slow`: more than 5 % of the app's answers in the last 5 minutes took longer than 0.5 seconds, for
  2 minutes, while the database has answered for at least 10 minutes
- **Severity:** warning: the requests are answered, but users wait

## What it detects
The app answers, but slowly. The time is the app's own, from a request's arrival to its answer; the way to the user is not in it.
`/health` and `/metrics` don't count. Right after the database was away, [db-down](db-down.md) speaks and this alert stays quiet.

## Why this threshold
- Counted from the app's log from 2 to 14 December 2026, outside the morning starts and the load tests: 533,188 answers in 1,193
  five-minute windows. Only 4 windows had an answer over 0.5 seconds, one each, at most 0.2 % of the window. The 95th percentile was
  at most 23 ms.
- The three heavy load tests (4, 7 and 11 December) had 5 to 92 % of their answers over 0.5 seconds.
- 0.5 seconds is a step of the app's histogram, so the share is counted exactly, not estimated between steps.
- 10 minutes of a database that answers: on 2 to 4 December up to 72 % of the answers were slow while the database was starting. That
  is the start, not a slow app.

## Investigation steps
1. Grafana (`.\scripts\tunnel.ps1 grafana`), dashboard *Service*:
   - "Duration p95, by route": which pages or endpoints are slow?
   - "Wait for a free database connection: p95": high means the requests queue for one of the app's 4 connections.
   - "Statement duration p95, by query": high means the database itself is slow.
   - One slow request in detail: a click on a dot of the two duration charts, or the table on the dashboard *Request*. Its steps say where
     the time went: waiting for a connection, one statement, or the app itself.
2. Is a load test running? Dashboard *Load test*, or the latest runs of the `loadtest` workflow.
3. Slow statements: dashboard *Database log*, "Slow statements, by name" and "Latest slow statements, with their plans" (the database
   logs every statement over 0.5 seconds). Which one takes the most time, and how many pages it reads: dashboard *Queries*.
4. The instance: dashboard *Database*, "CPU busy", "CPU credits", "Disk burst left", "Disk: requests waiting". A disk out of burst
   credit makes every read slow ([db-disk-burst-low](db-disk-burst-low.md)).

## Fix / mitigation
- **Load test:** it ends by itself (at most 50 minutes).
- **One statement that reads a large table in full:** cancel it if it holds others up (`select pg_cancel_backend(<pid>);`). The lasting
  fix is an index or a better query (the query investigations).
- **Since a deploy:** deploy the previous version ([deployment.md](../deployment.md)).
- **The instance is out of disk burst or CPU credits:** reduce the load until the credits come back.

## Recovery check
"Duration of all requests: p95" is back below 0.5 seconds. The OK email comes once the slow answers have left the 5-minute window.

## Tested
The workflow `alerts` makes the app's answers wait for a table lock whenever the rules change, with shorter times, and reads the emails
([ADR-0013](../adr/0013-database-alerts.md)).

| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-14 | The rule replayed over the app's log since 2 December | | | Fires in each of the three heavy load tests, never on a normal day or after a morning start |
| 2026-12-14 | Workflow `alerts`, shortened times (a window of 30 s instead of 5 min): a table lock held the app's reads for 2 s at a time | 35 s after the slow answers began | 55 s | In one email with four other alerts |
