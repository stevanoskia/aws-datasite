-- Autovacuum cleans the orders after 2,000 dead rows. Every order that moves on leaves one, with an entry in every index, and the list
-- of the oldest open orders (orders_status_created_at_id_idx) reads past those entries: on a copy it went from 24 to 198 pages in ten days.
-- By the server's setting autovacuum comes when a tenth of the table is dead, 500,000 rows. The traffic leaves 3,000 to 9,000 a day,
-- and the counter starts again every evening, so it never came.
--
-- To go back to the server's setting:
--   alter table shop.orders reset (autovacuum_vacuum_scale_factor, autovacuum_vacuum_threshold);

-- Reads and writes go on; only another change of the table, or a VACUUM that is running, can be in the way
set local lock_timeout = '10s';

alter table shop.orders set (autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 2000);
