-- What the daily upkeep fills (terraform/modules/app-deploy/scripts/upkeep.sh runs it every weekday morning):
--
--   shop.daily_sales          the sales per day and category, a table instead of the materialized view mv_daily_sales. A materialized
--                             view is always calculated in full: 1.4 GB read and as much again in temporary files on a copy. Of the
--                             table only the last 35 days are calculated again: 85 MB read, the same rows
--   shop.top_products_lists   the 100 best-selling products of the usual periods, as the report calculates them. The report reads up
--                             to 0.4 GB, a finished list 36 pages
--
-- Both hold finished days only (UTC), so a day that is still running never looks like a weak one.

set local lock_timeout = '10s';
set local role shop_owner; -- owns everything here, also when the administrator runs the file

create table shop.daily_sales (
  day         date    not null,
  category_id integer not null,
  orders      bigint  not null,
  units       bigint  not null,
  revenue     numeric not null,
  primary key (day, category_id)
);

create table shop.top_products_lists (
  start_day     date        not null,
  end_day       date        not null, -- not included, as in the report
  rank          integer     not null,
  product_id    bigint      not null,
  units         bigint      not null,
  revenue       numeric     not null,
  calculated_at timestamptz not null,
  primary key (start_day, end_day, rank)
);

insert into shop.daily_sales (day, category_id, orders, units, revenue)
select day, category_id, orders, units, revenue from shop.mv_daily_sales;
analyze shop.daily_sales;

-- The version of the app that runs now, and one to roll back to, still ask for the old name
drop materialized view shop.mv_daily_sales;
create view shop.mv_daily_sales as select day, category_id, orders, units, revenue from shop.daily_sales;

-- The app reads what the upkeep has calculated, and changes nothing (through the view it could change the table)
revoke insert, update, delete on shop.daily_sales, shop.mv_daily_sales, shop.top_products_lists from app_rw;

-- Calculates the days from from_day until yesterday again. Without a value: the last 35 days, and more if the newest stored day is older
-- (the upkeep didn't run for weeks, or the table is empty). Later changes of older orders need a from_day given by hand.
create function ops.refresh_daily_sales(from_day date default null) returns integer
language plpgsql
set search_path = pg_catalog
as $$
declare
  today   date := (now() at time zone 'UTC')::date;
  newest  date := (select max(s.day) from shop.daily_sales s);
  since   timestamptz;
  until   timestamptz := today::timestamp at time zone 'UTC';
  written integer;
begin
  if from_day is null then
    from_day := case when newest is null then '-infinity' else least(newest, today - 35) end;
  end if;
  since := from_day::timestamp at time zone 'UTC';

  delete from shop.daily_sales s where s.day >= from_day;

  -- The order lines have no time, but their numbers grow with it: only the lines between the lowest and the highest order of these days
  -- are read. "offset 0" keeps the inner select apart, as in the app's report
  with bounds as materialized (
    select min(id) as low, max(id) as high
    from (select id from shop.orders where created_at >= since and created_at < until offset 0) placed
  )
  insert into shop.daily_sales (day, category_id, orders, units, revenue)
  select (o.created_at at time zone 'UTC')::date, p.category_id, count(distinct o.id), sum(i.quantity), sum(i.quantity * i.unit_price)
  from shop.orders o
  join shop.order_items i on i.order_id = o.id
  join shop.products p on p.id = i.product_id
  where o.status not in ('cancelled', 'returned')
    and o.created_at >= since and o.created_at < until
    and i.order_id between (select low from bounds) and (select high from bounds)
  group by 1, 2;

  get diagnostics written = row_count;
  return written;
end
$$;

-- Calculates the lists of the 7, 30 and 90 days before end_day (not included). They replace the old ones at once, when all three are done
create function ops.refresh_top_products(end_day date) returns integer
language plpgsql
set search_path = pg_catalog
as $$
declare
  since   timestamptz;
  until   timestamptz := end_day::timestamp at time zone 'UTC';
  written integer := 0;
  added   integer;
  days    integer;
begin
  -- The app ignores lists that are older than 4 days: nobody misses them
  delete from shop.top_products_lists l where l.end_day = refresh_top_products.end_day or l.calculated_at < now() - interval '4 days';

  foreach days in array array[7, 30, 90] loop
    since := (end_day - days)::timestamp at time zone 'UTC';
    -- The app's statement (top_products in app/shop/sql.py), with 100 products: the most that the report gives
    with bounds as materialized (
      select min(id) as low, max(id) as high
      from (select id from shop.orders where created_at >= since and created_at < until offset 0) placed
    )
    insert into shop.top_products_lists (start_day, end_day, rank, product_id, units, revenue, calculated_at)
    select end_day - days, end_day, row_number() over (order by t.revenue desc, t.product_id), t.product_id, t.units, t.revenue, now()
    from (
      select i.product_id, sum(i.quantity) as units, sum(i.quantity * i.unit_price) as revenue
      from shop.orders o
      join shop.order_items i on i.order_id = o.id
      where o.created_at >= since and o.created_at < until
        and o.status not in ('cancelled', 'returned')
        and i.order_id between (select low from bounds) and (select high from bounds)
      group by i.product_id
      order by revenue desc, i.product_id
      limit 100
    ) t;
    get diagnostics added = row_count;
    written := written + added;
  end loop;
  return written;
end
$$;

revoke all on function ops.refresh_daily_sales(date), ops.refresh_top_products(date) from public;
