-- no transaction
-- The orders of a time window: the top products of a period ask for a week, a month or a quarter. Without an index that
-- report reads all orders and all order lines, about 180,000 pages (1.4 GB), whatever the period. With this one, and a
-- statement that reads only the order lines between the period's lowest and highest order number, a month reads about
-- 18,000 pages and a quarter about 52,000. A week visits about 240,000, because it looks up the lines order by order, but
-- nearly all of them again and again the same ones, already in memory.
--
-- BRIN keeps the lowest and highest time of each 128 pages: 32 kB instead of 107 MB for a B-tree. Orders are written in
-- time order, but every change of an order's status moves its row to the end of the table. A B-tree then jumps between
-- the old pages and the end (a month: 19,000 pages, after the status changes 97,000), BRIN still reads each page once.
-- autosummarize: as for the events (0011), autovacuum never gets to this table by itself to summarize new pages.

-- The database has 1 GB of memory: one process with a small buffer; by default several share a larger one
set maintenance_work_mem = '16MB';
set max_parallel_maintenance_workers = 0;

-- The build waits for transactions that are already open. If somebody left one open, it gives up after this time
set lock_timeout = '2min';

-- A build that failed leaves an unusable index behind: removed first, so that this file can run again
drop index concurrently if exists shop.orders_created_at_idx;

create index concurrently orders_created_at_idx on shop.orders using brin (created_at) with (pages_per_range = 128, autosummarize = on);
