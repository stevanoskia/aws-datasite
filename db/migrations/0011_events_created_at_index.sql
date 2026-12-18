-- no transaction
-- The events of a time window: the report of event counts asks for a week. Without an index it reads the whole table,
-- about 188,000 pages (1.5 GB), for about 180,000 rows. With this one it reads about 2,500.
--
-- BRIN keeps the lowest and highest time of each 128 pages: 72 kB instead of 323 MB for a B-tree, which would read more
-- pages from a week up. It works because events are written in time order and never changed.
-- autosummarize: rows added later belong to no summarized range, and every query would read them. Autovacuum, which
-- would summarize them, never gets to this table: too few inserts for its threshold. With autosummarize it summarizes
-- each range as soon as the next one starts.

-- The database has 1 GB of memory: one process with a small buffer; by default several share a larger one
set maintenance_work_mem = '16MB';
set max_parallel_maintenance_workers = 0;

-- The build waits for transactions that are already open. If somebody left one open, it gives up after this time
set lock_timeout = '2min';

-- A build that failed leaves an unusable index behind: removed first, so that this file can run again
drop index concurrently if exists shop.events_created_at_idx;

create index concurrently events_created_at_idx on shop.events using brin (created_at) with (pages_per_range = 128, autosummarize = on);
