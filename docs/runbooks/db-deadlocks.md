# Runbook: a deadlock

- **Trigger:** Grafana rule `db-deadlocks`: PostgreSQL found at least one deadlock within the last 10 minutes (`pg_stat_database_deadlocks`,
  from the exporter)
- **Severity:** warning: PostgreSQL has already resolved it, but one transaction failed

## What it detects
Two or more transactions each wait for a lock that another one holds. None of them could ever go on. After `deadlock_timeout` (1 second)
PostgreSQL ends one of them with `ERROR: deadlock detected` (error code `40P01`) and undoes its changes; the others go on. If the app's
transaction was ended, the request was answered with 503 and the error kind `transaction_conflict`.

## Why this threshold
Each one counts. The app takes its locks in a fixed order (stock in product order, [ADR-0007](../adr/0007-application.md)); 80 parallel orders
with the same products in opposite order ran without one. The database log shows no deadlock since 1 December, and no lock wait longer than
1 second. A deadlock therefore points to new code, a migration, or people working in the database at the same time.

## Investigation steps
1. What was locked, and by which statements? Every line of the error carries its code, the `DETAIL` lines name the processes, their locks and
   their statements (single-line command; it only reads):
   ```powershell
   aws logs tail /aws/rds/instance/aws-datasite-db/postgresql --since 30m --filter-pattern 40P01
   ```
   Or Grafana (`.\scripts\tunnel.ps1 grafana`), dashboard *Database log*, "Warnings and errors by code".
2. Whose transactions: the program's name is in each line (`shop-app`, `obs-exporter`, a tool such as DBeaver).
3. Did the app's users notice? Dashboard *Errors*, "Error answers per minute, by kind": `transaction_conflict`.
4. Lock waits that didn't end in a deadlock are logged too, from 1 second on: the same command with `--filter-pattern "still waiting for"`.

## Fix / mitigation
- **Once:** nothing to undo. The ended transaction changed nothing; whoever ran it can run it again.
- **The app, repeatedly:** take the locks in one order everywhere, as the orders do, and keep transactions short. A deadlock that can't
  be avoided needs a retry in the app.
- **A migration or people's sessions:** run the migration at a quiet time; in a tool, end a transaction (`commit`/`rollback`) before
  starting the next change.

## Recovery check
No new `40P01` lines. The alert is over 10 minutes after the last deadlock, and the OK email comes.

## Tested
The workflow `alerts` makes two transactions wait for each other's advisory lock whenever the rules change, with shortened times, and reads
the emails ([ADR-0013](../adr/0013-database-alerts.md)).

| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-14 | Workflow `alerts`, shortened times (a window of 1 minute instead of 10): two transactions each waiting for the other's advisory lock | 118 s, one email with four other alerts | 57 s | |
| 2026-12-14 | Two sessions on the real database took the advisory locks 101 and 102 in opposite order; PostgreSQL ended one with `40P01` | 46 s after the deadlock | about 11 minutes after it (the rule looks back 10 minutes) | One email when it fired, one when it was over |
