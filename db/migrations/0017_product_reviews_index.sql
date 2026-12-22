-- no transaction
-- The newest reviews of a product, shown with the product. Without an index this reads all reviews, 18,536 pages (145 MB),
-- to show 10. With this one it reads 12 pages on average.
--
-- The time is part of the index because of the popular products: one of them has 21,000 reviews, and an index on the
-- product alone would read all of them to find the newest 10. The texts are not in it: PostgreSQL refuses an index entry
-- of more than 2,704 bytes, and a review may have 5,000 characters.

-- The database has 1 GB of memory: one process with a small sort buffer; by default several share a larger one
set maintenance_work_mem = '16MB';
set max_parallel_maintenance_workers = 0;

-- The build waits for transactions that are already open. If somebody left one open, it gives up after this time
set lock_timeout = '2min';

-- A build that failed leaves an unusable index behind: removed first, so that this file can run again
drop index concurrently if exists shop.reviews_product_id_created_at_idx;

create index concurrently reviews_product_id_created_at_idx on shop.reviews (product_id, created_at);
