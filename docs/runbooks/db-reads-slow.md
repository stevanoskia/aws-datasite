# Runbook: the database's disk answers slowly

- **Trigger:** CloudWatch alarm `aws-datasite-db-reads-slow`: `ReadLatency` (RDS) above 10 ms on average for two 5-minute values in a row
- **Severity:** critical: a crash can follow within minutes

## What it detects
A read from disk normally takes about 1 ms. Above 10 ms the disk is held back, or more is asked of it than it can do. Statements
that need the disk take many times longer, hold their connections, and use memory together.

## Why this threshold
- Normal: 0.65 ms (median), at most 4 ms in background traffic, at most 5.9 ms in load tests.
- Before the 6 crashes between 27 November and 1 December 2026 reads took 12 to 63 ms. Replayed over those days, the alarm fires
  2 to 39 minutes before each of them, and once more on an evening when the night stop came first. It never fires on a healthy day.
- It comes later than [the burst credit](db-disk-burst-low.md), but it also sees causes that the credit doesn't show.

Free memory and swap are no use as a warning: before the two crashes of 1 December at least 93 MB were free, more than in a healthy load
test (87 MB), and swap stays above 150 MB for hours on healthy days.

## Investigation steps
1. Grafana (`.\scripts\tunnel.ps1 grafana`), dashboard *Database*: "Disk burst left". At 0 %: this is the second step of
   [db-disk-burst-low](db-disk-burst-low.md), go on there.
2. Credit left, but "Disk: requests waiting" above about 5: too many reads at once. Dashboard *Load test*: is one running? Otherwise see
   the running statements:
   ```sql
   select pid, usename, application_name, now() - query_start as running, wait_event, left(query, 120) as query
   from pg_stat_activity
   where state <> 'idle' and backend_type = 'client backend' and pid <> pg_backend_pid()
   order by query_start;
   ```
   `wait_event` = `DataFileRead` in many rows: they all wait for the disk.
3. Credit left and few requests: the disk itself is slow. AWS Health Dashboard, and the events of the instance in the RDS console
   (a backup or maintenance running).

## Fix / mitigation
- Cancel the heaviest statements: `select pg_cancel_backend(<pid>);`
- The app keeps at most 4 connections ([ADR-0007](../adr/0007-application.md)) and ends a statement after 30 seconds, so the pile shrinks
  by itself once the cause is gone.

## Recovery check
Reads are back at about 1 ms, and the OK email comes with the first value at 10 ms or less. It also comes after a crash, because the
restarted database reads fast again: check "Database reachable" on the dashboard *Errors*.

## Tested
| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-11 | The rule replayed over the metric's history | 10 min above 10 ms | first value below | 7 alarms and 7 recoveries between 27 November and 1 December, none on a healthy day |
| 2026-12-11 | Status set to ALARM by hand (`aws cloudwatch set-alarm-state`) | at once | 67 s, on real values | Both emails arrived. Tests the way to the email, not the limit |
