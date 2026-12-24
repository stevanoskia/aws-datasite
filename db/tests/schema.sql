-- Run by db/test.sh on a freshly migrated database. Everything is rolled back at the end.

begin;

create function pg_temp.expect(ok boolean, message text) returns void language plpgsql as $$
begin
  if ok is not true then raise exception 'expected: %', message; end if;
end $$;

-- The statement must fail with the given error class
create function pg_temp.expect_error(statement text, state text, message text) returns void language plpgsql as $$
begin
  begin
    execute statement;
  exception when others then
    if sqlstate = state then return; end if;
    raise exception 'expected: %, got error % (%)', message, sqlstate, sqlerrm;
  end;
  raise exception 'expected: %, but the statement worked', message;
end $$;

insert into shop.categories (name) values ('Books'), ('Games');
insert into shop.customers (email, full_name, country) values ('a@example.com', 'Ann', 'DE');
insert into shop.products (category_id, sku, name, price) values (1, 'B-1', 'Book', 10.00), (2, 'G-1', 'Game', 25.50);
insert into shop.inventory (product_id, quantity) values (1, 5), (2, 0);
insert into shop.orders (customer_id, status, total, created_at) values
  (1, 'delivered', 45.50, '2026-01-01 12:00+00'), (1, 'cancelled', 10.00, '2026-01-01 13:00+00'), (1, 'pending', 0, '2026-01-02 12:00+00');
insert into shop.order_items values (1, 1, 1, 2, 10.00), (1, 2, 2, 1, 25.50), (2, 1, 1, 1, 10.00);
insert into shop.payments (order_id, method, status, amount) values (1, 'card', 'captured', 20.00), (1, 'gift_card', 'captured', 25.50), (1, 'card', 'failed', 45.50);
insert into shop.reviews (product_id, customer_id, rating, title) values (1, 1, 5, 'Good'), (1, 1, 2, 'Hm');

-- wrong data is refused
select pg_temp.expect_error($$insert into shop.orders (customer_id, status, total) values (999, 'paid', 1)$$, '23503', 'no order for an unknown customer');
select pg_temp.expect_error($$insert into shop.orders (customer_id, status, total) values (1, 'lost', 1)$$, '23514', 'no unknown order status');
select pg_temp.expect_error($$insert into shop.order_items values (1, 9, 1, 0, 1)$$, '23514', 'no order line with quantity 0');
select pg_temp.expect_error($$update shop.inventory set quantity = quantity - 1 where product_id = 2$$, '23514', 'stock never below zero');
select pg_temp.expect_error($$insert into shop.reviews (product_id, customer_id, rating, title) values (1, 1, 6, 'x')$$, '23514', 'no rating above 5');
select pg_temp.expect_error($$insert into shop.customers (email, full_name, country) values ('A@Example.com', 'Ann', 'DE')$$, '23505', 'no second account with the same address in other capitals');
-- the longest review the app accepts, with letters that don't compress: no index may refuse it
insert into shop.reviews (product_id, customer_id, rating, title, body)
select 2, 1, 5, repeat('t', 200), left(string_agg(md5(n::text), ''), 5000) from generate_series(1, 200) n;

-- the views: two items and two captured payments must not multiply each other
select pg_temp.expect((select (line_count, item_count, paid) = (2, 3, 45.50) from shop.v_order_summary where order_id = 1), 'order 1: 2 lines, 3 items, 45.50 paid');
select pg_temp.expect((select (line_count, item_count, paid) = (0, 0, 0) from shop.v_order_summary where order_id = 3), 'an order without lines is listed with zeros');

refresh materialized view shop.mv_product_rating;
select pg_temp.expect((select (review_count, average_rating) = (2, 3.50) from shop.mv_product_rating where product_id = 1), 'average rating 3.50 from 2 reviews');

-- The daily upkeep. Days are days in UTC, whatever the time zone of the session: here it is already the next day at noon UTC
set local timezone = 'Pacific/Auckland';
create function pg_temp.days_ago(days integer) returns date language sql as $$ select (now() at time zone 'UTC')::date - days $$;
-- an order of one product, paid, at a time of the caller's choice
create function pg_temp.sell(product bigint, pieces integer, placed_at timestamptz) returns void language sql as $$
  with placed as (insert into shop.orders (customer_id, status, total, created_at) values (1, 'paid', 0, placed_at) returning id)
  insert into shop.order_items select placed.id, 1, product, pieces, p.price from placed, shop.products p where p.id = product $$;
create function pg_temp.sold_on(date) returns numeric language sql as $$ select coalesce(sum(revenue), 0) from shop.daily_sales where day = $1 $$;

-- daily sales: the first run takes everything until yesterday
select pg_temp.sell(1, 1, now());
select pg_temp.expect(ops.refresh_daily_sales() = 2, 'two categories were sold on one finished day');
select pg_temp.expect((
  select array_agg(format('%s %s %s %s %s', day, category_id, orders, units, revenue) order by category_id) = array['2026-01-01 1 1 2 20.00', '2026-01-01 2 1 1 25.50']
  from shop.daily_sales
), 'daily sales ignore cancelled orders and the day that is still running');
-- it did not run for weeks: it goes on with the newest day it has
select pg_temp.sell(2, 1, pg_temp.days_ago(60)::timestamp at time zone 'UTC');
select pg_temp.sell(1, 3, (pg_temp.days_ago(0)::timestamp at time zone 'UTC') - interval '1 second');
select ops.refresh_daily_sales();
select pg_temp.expect((pg_temp.sold_on(pg_temp.days_ago(60)), pg_temp.sold_on(pg_temp.days_ago(1)), pg_temp.sold_on('2026-01-01')) = (25.50, 30.00, 45.50), 'no day is left out after a pause');
-- on a normal day only the last 35 days are calculated again, older ones by hand
select pg_temp.sell(1, 1, pg_temp.days_ago(35)::timestamp at time zone 'UTC');
update shop.orders set status = 'returned' where created_at < now() - interval '50 days' or created_at > now() - interval '2 days';
select ops.refresh_daily_sales();
select pg_temp.expect((pg_temp.sold_on(pg_temp.days_ago(60)), pg_temp.sold_on(pg_temp.days_ago(35)), pg_temp.sold_on(pg_temp.days_ago(1))) = (25.50, 10.00, 0), 'the last 35 days are calculated again, and only they');
select ops.refresh_daily_sales(pg_temp.days_ago(60));
select pg_temp.expect((pg_temp.sold_on(pg_temp.days_ago(60)), pg_temp.sold_on('2026-01-01')) = (0, 45.50), 'an older change is taken over from the day that is given');

-- finished lists of the top products: the first moment of a period belongs to it, the last one does not
update shop.orders set status = 'delivered' where id = 1;
select pg_temp.sell(1, 9, '2026-01-08 00:00+00');
select pg_temp.sell(1, 1, '2025-12-31 23:59:59+00');
select pg_temp.sell(1, 1, '2025-12-09 00:00+00');
create function pg_temp.lists(until date) returns text language sql as $$
  select string_agg(format('%s:%s x%s=%s', rank, product_id, units, revenue), ' ' order by start_day desc, rank) from shop.top_products_lists where end_day = until $$;
select pg_temp.expect(ops.refresh_top_products('2026-01-08') = 6, 'three lists of two products');
select pg_temp.expect(pg_temp.lists('2026-01-08') = '1:2 x1=25.50 2:1 x2=20.00 1:1 x4=40.00 2:2 x1=25.50 1:1 x4=40.00 2:2 x1=25.50', 'the best-selling products of 7, 30 and 90 days, without cancelled orders');
select pg_temp.expect((select array_agg(distinct end_day - start_day order by end_day - start_day) = '{7,30,90}' and bool_and(calculated_at = now()) from shop.top_products_lists), 'a list names its period and its time');
-- the same revenue: the smaller number first, as in the report
update shop.order_items set unit_price = 12.75 where product_id = 1 and order_id = 1;
select ops.refresh_top_products('2026-01-08');
select pg_temp.expect(pg_temp.lists('2026-01-08') like '1:1 x2=25.50 2:2 x1=25.50 %', 'new lists replace the old ones, products with the same revenue are in the order of their numbers');
-- lists that the app does not use any more go, the others stay
update shop.top_products_lists set calculated_at = now() - case start_day when '2026-01-01' then interval '5 days' else interval '3 days' end;
select ops.refresh_top_products('2026-01-05');
select pg_temp.expect((select count(*) from shop.top_products_lists) = 10, 'lists older than 4 days are deleted: two of the first day are left, and three of the new one');
set local timezone = 'UTC';

-- besides the keys, exactly the indexes that a measurement justified, each of them complete (a failed build is "invalid")
select pg_temp.expect((
  select array_agg(pg_get_indexdef(i.indexrelid) order by i.indexrelid::regclass::text) = array[
    'CREATE UNIQUE INDEX customers_lower_email_idx ON shop.customers USING btree (lower(email))',
    'CREATE INDEX events_created_at_idx ON shop.events USING brin (created_at) WITH (pages_per_range=''128'', autosummarize=''on'')',
    'CREATE INDEX orders_created_at_idx ON shop.orders USING brin (created_at) WITH (pages_per_range=''128'', autosummarize=''on'')',
    'CREATE INDEX orders_customer_id_created_at_idx ON shop.orders USING btree (customer_id, created_at)',
    'CREATE INDEX orders_status_created_at_id_idx ON shop.orders USING btree (status, created_at, id) WHERE (status <> ''delivered''::text)',
    'CREATE INDEX payments_order_id_idx ON shop.payments USING btree (order_id)',
    'CREATE INDEX reviews_product_id_created_at_idx ON shop.reviews USING btree (product_id, created_at)'
  ] and bool_and(i.indisvalid)
  from pg_index i
  join pg_class t on t.oid = i.indrelid
  join pg_namespace n on n.oid = t.relnamespace
  where n.nspname = 'shop' and t.relkind = 'r' and not i.indisprimary
), 'the tables have the listed indexes besides their keys, no others');
select pg_temp.expect((
  select array_agg(t.relname::text) = array['events'] from pg_class t
  where t.relnamespace = 'shop'::regnamespace and t.relkind = 'r' and not exists (select from pg_index i where i.indrelid = t.oid and i.indisprimary)
), 'every table has a primary key, except the events');
select pg_temp.expect((
  select attidentity = 'a' and attnotnull from pg_attribute where attrelid = 'shop.events'::regclass and attname = 'id'
), 'the database still gives every event its number');
-- the counter of dead rows starts again every evening: a share of a large table is never reached
select pg_temp.expect((
  select array_agg(o.option_name || '=' || o.option_value order by o.option_name) = array['autovacuum_vacuum_scale_factor=0', 'autovacuum_vacuum_threshold=2000']
  from pg_options_to_table((select reloptions from pg_class where oid = 'shop.orders'::regclass)) o
), 'autovacuum cleans the orders after 2,000 dead rows, however large the table is');

-- size history: one database row, every table and every index of the shop
select pg_temp.expect(ops.take_size_snapshot() = (
  select 1 + (select count(*) from pg_stat_user_tables where schemaname = 'shop') + (select count(*) from pg_stat_user_indexes where schemaname = 'shop')
), 'a snapshot holds the database, all tables and all indexes');
select pg_temp.expect((select count(*) = 1 and min(bytes) > 0 from ops.size_history where kind = 'table' and relation = 'orders'), 'the orders table is in the snapshot');
select pg_temp.expect((select count(*) = 1 from ops.size_history where kind = 'index' and relation = 'orders_pkey' and table_name = 'orders'), 'the index is linked to its table');
select pg_temp.expect((
  select bool_and((stats_since is not null) = (kind <> 'database')) and count(distinct stats_since) = 1 from ops.size_history
), 'tables and indexes say since when their scans are counted, also when nobody ever reset the counters by hand');

-- counters that were reset by hand count from that moment
delete from ops.size_history;
do $$ begin perform pg_stat_reset(); perform pg_stat_clear_snapshot(); perform ops.take_size_snapshot(); end $$;
select pg_temp.expect((
  select bool_and(stats_since between now() and clock_timestamp()) and count(stats_since) > 20 from ops.size_history where kind <> 'database'
), 'after a reset the scans are counted from the reset');

-- the app's login is an ordinary member of app_rw, and nothing more
select pg_temp.expect((
  select rolcanlogin and not (rolsuper or rolcreaterole or rolcreatedb or rolreplication or rolbypassrls) and rolconnlimit between 1 and 70
  from pg_roles where rolname = 'shop_app'
), 'shop_app may log in, has no special rights and cannot take all connections');
select pg_temp.expect((
  select array_agg(roleid::regrole::text) = '{app_rw}' and not bool_or(admin_option)
  from pg_auth_members where member = 'shop_app'::regrole
), 'shop_app is a member of app_rw only');

-- the migration login works as shop_owner, which owns everything and can't log in itself
select pg_temp.expect((select not rolcanlogin from pg_roles where rolname = 'shop_owner'), 'shop_owner cannot log in');
select pg_temp.expect((
  select rolcanlogin and not (rolsuper or rolcreaterole or rolcreatedb or rolreplication or rolbypassrls) and rolconnlimit between 1 and 5
  from pg_roles where rolname = 'shop_migrate'
), 'shop_migrate may log in, has no special rights and few connections');
select pg_temp.expect((
  select array_agg(roleid::regrole::text) = '{shop_owner}' and not bool_or(admin_option)
  from pg_auth_members where member = 'shop_migrate'::regrole
), 'shop_migrate is a member of shop_owner only');
select pg_temp.expect(not exists (
  select from pg_class c join pg_namespace n on n.oid = c.relnamespace
  where n.nspname in ('shop', 'ops') and c.relkind in ('r', 'p', 'v', 'm', 'S', 'i') and pg_get_userbyid(c.relowner) <> 'shop_owner'
), 'shop_owner owns every table, view, sequence and index');
select pg_temp.expect(
  pg_get_userbyid((select relowner from pg_class where oid = 'public.schema_migrations'::regclass)) = 'shop_owner'
  and (select nspowner::regrole::text from pg_namespace where nspname = 'shop') = 'shop_owner',
  'shop_owner owns the schemas and the list of migrations');

-- rights: app_ro only reads, app_rw changes data but not tables, obs_monitor sees no shop data
set local role app_ro;
select pg_temp.expect((select count(*) = 1 from shop.customers), 'app_ro can read');
select pg_temp.expect_error('delete from shop.reviews', '42501', 'app_ro cannot change data');
reset role;
set local role app_rw;
insert into shop.events (event_type, session_id) values ('view', gen_random_uuid());
select pg_temp.expect_error('drop table shop.events', '42501', 'app_rw cannot drop tables');
select pg_temp.expect_error('create table shop.x (id int)', '42501', 'app_rw cannot create tables');
select pg_temp.expect_error('select ops.take_size_snapshot()', '42501', 'app_rw cannot take snapshots');
select pg_temp.expect((select count(*) > 0 from shop.daily_sales) and (select count(*) > 0 from shop.top_products_lists), 'app_rw can read what the upkeep calculated');
select pg_temp.expect((select sum(revenue) from shop.mv_daily_sales) = (select sum(revenue) from shop.daily_sales), 'the app''s versions before the table can still read the daily sales');
select pg_temp.expect_error('update shop.daily_sales set revenue = 0', '42501', 'app_rw cannot change the daily sales');
select pg_temp.expect_error('delete from shop.mv_daily_sales', '42501', 'app_rw cannot change the daily sales through their old name');
select pg_temp.expect_error('delete from shop.top_products_lists', '42501', 'app_rw cannot change the finished lists');
select pg_temp.expect_error('select ops.refresh_daily_sales()', '42501', 'app_rw cannot run the upkeep');
reset role;
set local role obs_monitor;
select pg_temp.expect((select count(*) > 0 from ops.size_history), 'obs_monitor can read the size history');
select pg_temp.expect_error('select * from shop.customers', '42501', 'obs_monitor cannot read customers');
reset role;

rollback;
