-- no transaction
-- The order history of one customer, newest first. Without an index every page of it reads the whole table: 51,810
-- pages (about 400 MB) for 20 orders. With this one it reads 14 to 47 pages, for small customers and the largest alike.
-- No "desc": both sort columns go the same way, and PostgreSQL reads an index backwards as well as forwards.

-- The database has 1 GB of memory: one process with a small sort buffer; by default several share a larger one
set maintenance_work_mem = '16MB';
set max_parallel_maintenance_workers = 0;

-- The build waits for transactions that are already open. If somebody left one open, it gives up after this time
set lock_timeout = '2min';

-- A build that failed leaves an unusable index behind: removed first, so that this file can run again
drop index concurrently if exists shop.orders_customer_id_created_at_idx;

create index concurrently orders_customer_id_created_at_idx on shop.orders (customer_id, created_at);
