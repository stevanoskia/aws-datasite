-- A size snapshot also says since when its scans are counted. The counters start at zero when the statistics are reset: by the crash
-- recovery that is part of every evening's stop of the database, or by hand (pg_stat_reset). With that moment the days can be added up,
-- and two snapshots of the same day are not counted twice.

alter table ops.size_history add column stats_since timestamptz;

create or replace function ops.take_size_snapshot() returns integer
language plpgsql
set search_path = pg_catalog
as $$
declare
  inserted integer;
  since timestamptz;
begin
  -- A crash recovery resets everything, which shows in pg_stat_wal; pg_stat_reset() resets the tables and indexes of this database only
  select greatest(w.stats_reset, d.stats_reset) into since
  from pg_stat_wal w, pg_stat_database d
  where d.datname = current_database();

  insert into ops.size_history (taken_at, kind, relation, table_name, bytes, row_estimate, dead_rows, seq_scans, index_scans, stats_since)
  select now(), 'database', current_database(), '', pg_database_size(current_database()), null, null, null, null, null::timestamptz
  union all
  select now(), 'table', t.relname, t.relname, pg_table_size(t.relid), t.n_live_tup, t.n_dead_tup, t.seq_scan, t.idx_scan, since
  from pg_stat_user_tables t
  where t.schemaname = 'shop'
  union all
  select now(), 'index', i.indexrelname, i.relname, pg_relation_size(i.indexrelid), null, null, null, i.idx_scan, since
  from pg_stat_user_indexes i
  where i.schemaname = 'shop';

  get diagnostics inserted = row_count;
  return inserted;
end
$$;
