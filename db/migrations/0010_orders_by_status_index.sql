-- no transaction
-- The oldest orders of a status: the list of open orders to work on, and those of cancelled and returned ones. Without
-- an index it reads the whole table, 51,796 pages (404 MB), to show 20 orders. With this one it reads 6 to 20 pages.
--
-- Delivered orders, 98 of 100, are left out: the index has 5 MB instead of about 220. The app never prepares this
-- statement (app/shop/sql.py): a plan made for all statuses could not use an index that lacks one of them.

-- The database has 1 GB of memory: one process with a small sort buffer; by default several share a larger one
set maintenance_work_mem = '16MB';
set max_parallel_maintenance_workers = 0;

-- The build waits for transactions that are already open. If somebody left one open, it gives up after this time
set lock_timeout = '2min';

-- A build that failed leaves an unusable index behind: removed first, so that this file can run again
drop index concurrently if exists shop.orders_status_created_at_id_idx;

create index concurrently orders_status_created_at_id_idx on shop.orders (status, created_at, id) where status <> 'delivered';
