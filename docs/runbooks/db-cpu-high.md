# Runbook: the database's processors are busy

- **Trigger:** CloudWatch alarm `aws-datasite-db-cpu-high`: `CPUUtilization` (RDS) above 70 % on average for two 5-minute values in a row
- **Severity:** warning: the database answers, but slower

## What it detects
Both virtual processors of the instance are busy most of the time. Statements wait for their turn, and the app's answers get slower. The
instance type (`db.t4g.micro`) may use 10 % of each processor in the long run; what it uses above that comes out of its CPU
credits. With no credits left it goes on at full speed, and the extra time is charged.

## Why this threshold
- The alarm's rule was replayed over the values of 24 November to 24 December 2026 (3,178 values of 5 minutes): the median is 5 %, 99 of
  100 values are below 34 %, and the highest is 55.8 %, while the data was loaded. With every limit from 50 to 80 % it stays quiet in that time,
  with 40 % it fires once.
- 70 % is above everything the project has done so far, load tests included, and still leaves room to look before the processors are full.
- **It does not warn of a crash.** In the 6 crashes between 27 November and 1 December the disk was the limit, not the processors: the
  highest value on those days was 40 %. For that there are [db-disk-burst-low](db-disk-burst-low.md) and [db-reads-slow](db-reads-slow.md).

## Investigation steps
1. Grafana (`.\scripts\tunnel.ps1 grafana`), dashboard *Database*: "What the processors do". Much `wait` means the disk is the limit: go on
   with [db-reads-slow](db-reads-slow.md). Much `user` means that statements calculate. "CPU credits" shows what is left.
2. Dashboard *Load test*: is one running? Then this is expected, and it ends by itself.
3. Dashboard *Queries*: "Time spent, by statement" (which one grew?) and "Calls per second, by statement" (more calls, or each call longer?).
4. In the database (`.\scripts\tunnel.ps1 db`), what runs right now:
   ```sql
   select pid, usename, application_name, now() - query_start as running, wait_event, left(query, 120) as query
   from pg_stat_activity
   where state = 'active' and pid <> pg_backend_pid()
   order by query_start;
   ```
   An empty `wait_event` means that the session is using a processor. Rows without a `usename` belong to PostgreSQL itself, for example
   autovacuum.
5. Tell the causes apart: one statement of a person or a tool (`application_name`), a statement of the app that sorts or adds up many rows, an
   index being built by a migration, or simply more requests.

## Fix / mitigation
- **One statement:** `select pg_cancel_backend(<pid>);`
- **The app after a deploy:** go back to the previous version ([deployment.md](../deployment.md)), then look at the statement's plan.
- **More requests than the instance can serve:** the app holds at most 4 connections ([ADR-0007](../adr/0007-application.md)), so the load has a
  limit. Fewer requests, or a cheaper statement ([investigations](../README.md)).

## Recovery check
"CPU busy" falls below 70 %, and the OK email comes with the first 5-minute value at 70 % or less. The CPU credits rise again.

## Tested
| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-24 | The rule replayed over the metric's history | no alarm | | One month, load tests and the data load included |
| 2026-12-24 | On the database: two sessions in an empty loop for 11 min 43 s, processors 99 % busy | 11 min 27 s after the start | 3 min 44 s after the end | One email when it fired, one when it was over. No request of the shop failed; its median answer took 19 ms instead of 4 |
