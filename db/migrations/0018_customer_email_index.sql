-- no transaction
-- A customer by email address, however it is written. Without an index this reads all customers, 5,561 pages (43 MB).
-- With this one it reads about 4. An index on the address as it is stored would not be used: the app compares lower(email).
--
-- Unique: from now on nobody can have a second account whose address differs only in capitals. If the table already holds
-- such a pair, the build fails with the address, and this file can run again after one of the two is corrected.

-- The database has 1 GB of memory: one process with a small sort buffer; by default several share a larger one
set maintenance_work_mem = '16MB';
set max_parallel_maintenance_workers = 0;

-- The build waits for transactions that are already open. If somebody left one open, it gives up after this time
set lock_timeout = '2min';

-- A build that failed leaves an unusable index behind: removed first, so that this file can run again
drop index concurrently if exists shop.customers_lower_email_idx;

create unique index concurrently customers_lower_email_idx on shop.customers (lower(email));
