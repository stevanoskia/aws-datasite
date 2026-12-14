# Runbook: a transaction stays open

- **Trigger:** Grafana rule `db-long-transaction`: a transaction of a client has been open for more than 5 minutes
- **Severity:** warning: harmless at first, worse the longer it lasts

## What it detects
Somebody began a transaction and didn't end it, or runs one very long statement. Two things follow:
- It keeps its locks. Others wait for them, and then those who wait behind them.
- Dead rows that it could still see can't be cleaned up, in any table of the database. Tables and indexes grow.

## Why this threshold
The app can't cause it: its statements end after 30 seconds, and so does a transaction it leaves idle. The exporter's limit is 5 seconds. What
is open for 5 minutes comes from a person, a tool, a migration or the data generator.

PostgreSQL's own background work (autovacuum) is not counted. A `vacuum` or `create index` started by hand is.

## Investigation steps
1. Grafana (`.\scripts\tunnel.ps1 grafana`), dashboard *Database*, "Longest open transaction by login": whose is it?
2. In the database (`.\scripts\tunnel.ps1 db`):
   ```sql
   -- the open transactions, oldest first
   select pid, usename, application_name, state, now() - xact_start as open_for, now() - state_change as in_this_state, left(query, 120) as query
   from pg_stat_activity
   where xact_start is not null and backend_type = 'client backend' and pid <> pg_backend_pid()
   order by xact_start;

   -- who waits for whom
   select pid, pg_blocking_pids(pid) as blocked_by, now() - query_start as waiting, left(query, 120) as query
   from pg_stat_activity where cardinality(pg_blocking_pids(pid)) > 0;
   ```
3. Tell them apart by `state`: `idle in transaction` is forgotten (often a tool without auto-commit); `active` is still working.

## Fix / mitigation
- **Forgotten:** `commit` or `rollback` in the tool. If it can't be reached: `select pg_terminate_backend(<pid>);` ends the session, and its
  changes are undone. (`pg_cancel_backend` does nothing here: no statement is running.)
- **Working, nobody waits:** let it finish.
- **Working, others wait:** `select pg_cancel_backend(<pid>);` and repeat it at a quiet time; an index with `create index concurrently`.

## Recovery check
"Longest open transaction" is back at seconds, the second query above returns no row, and the OK email comes.

## Tested
The workflow `alerts` leaves a transaction open whenever the rules change, with a limit of seconds, and reads the emails
([ADR-0013](../adr/0013-database-alerts.md)).

| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-11 | Workflow `alerts`, shortened times, limit 10 s instead of 5 min: a transaction left open | 119 s, one email with three other alerts | 57 s | |
| 2026-12-11 | `select pg_sleep(600);` in DBeaver (auto-commit): one transaction of 10 minutes | 5 min 29 s after it began | 29 s after it ended | One email when it fired, one when it ended (59 s after the transaction) |
