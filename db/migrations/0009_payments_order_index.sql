-- no transaction
-- The payments of one order: shown with the order, and changed with its status. Without an index both read the whole
-- table, 47,837 pages (374 MB) for one row. With this one they find it in 4 pages.

-- The database has 1 GB of memory: one process with a small sort buffer; by default several share a larger one
set maintenance_work_mem = '16MB';
set max_parallel_maintenance_workers = 0;

-- The build waits for transactions that are already open. If somebody left one open, it gives up after this time
set lock_timeout = '2min';

-- A build that failed leaves an unusable index behind: removed first, so that this file can run again
drop index concurrently if exists shop.payments_order_id_idx;

create index concurrently payments_order_id_idx on shop.payments (order_id);
