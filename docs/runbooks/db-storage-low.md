# Runbook: the database's disk fills up

- **Trigger:** CloudWatch alarm `aws-datasite-db-storage-low`: `FreeStorageSpace` (RDS) below 4 GB for two 5-minute values in a row
- **Severity:** warning: hours to days are left, unless something is running away

## What it detects
Less than 4 of 20 GB are free. With a full disk RDS stops the database, and it accepts no changes until the disk is made larger.

## Why this threshold
20 % of the disk. About 12.7 GB are free in normal use; the lowest value so far was 11.1 GB, while all the data was being generated.
Making the disk larger takes time, and it can't be made larger twice within 6 hours, so the alarm has to come well before it is full.

## Investigation steps
1. Grafana (`.\scripts\tunnel.ps1 grafana`), dashboard *Database*, "Free storage" over 7 days: a slow fall (data grows) or a sudden one
   (a statement, or the write-ahead log)?
2. In the database (`.\scripts\tunnel.ps1 db`):
   ```sql
   -- the largest tables, with their indexes
   select relname, pg_size_pretty(pg_total_relation_size(relid)) as total, pg_size_pretty(pg_indexes_size(relid)) as indexes, n_dead_tup
   from pg_stat_user_tables order by pg_total_relation_size(relid) desc limit 10;

   -- the whole database, temporary files since the statistics were reset
   select pg_size_pretty(pg_database_size('shop')) as database, temp_files, pg_size_pretty(temp_bytes) as temp_written
   from pg_stat_database where datname = 'shop';

   -- what keeps the write-ahead log from being removed
   select slot_name, active, pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) as kept from pg_replication_slots;
   ```
3. Compare with the size baseline in [schema.md](../schema.md).

## Fix / mitigation
- **A statement writes huge temporary files:** cancel it (`select pg_cancel_backend(<pid>);`); its files are removed at once.
- **An unused replication slot keeps the log:** `select pg_drop_replication_slot('<name>');`
- **A trial index or an old copy of a table:** drop it.
- **Dead rows** (`n_dead_tup` high; it counts only since the last evening stop, [ADR-0005](../adr/0005-database.md)): `vacuum <table>` makes the space usable again inside the table, but doesn't give it back to the disk.
- **The data really grew:** a larger `storage_gb` in [`modules/rds-postgres`](../../terraform/modules/rds-postgres/variables.tf), through the
  pipeline. The disk can grow without a stop, but never shrink, and every GB costs about $0.13 a month.

## Recovery check
"Free storage" is above 4 GB, and the OK email has come.

## Tested
| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-11 | The rule replayed over the metric's history | not at all | | Never below 11 GB since 24 November, so no alarm is right |
| 2026-12-11 | Status set to ALARM by hand (`aws cloudwatch set-alarm-state`) | at once | 9 s, on real values | Both emails arrived. Tests the way to the email, not the limit |
