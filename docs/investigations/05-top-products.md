# INV-05: The top products of a period

**Result:** the report read all orders and all order lines, whatever the period. It now reads the period's part only: 180,397 pages per call became
28,904 on average, and those from disk fell to a tenth. A week takes 0.7 s instead of 10 s and a month 4 s instead of 12 s. **A quarter takes 15 s
instead of 27 s and is still slow:** it has to add up 2.3 million order lines, which doesn't fit into the memory of a statement. An index
alone changed little. What helped was a rewritten statement together with a BRIN index of 32 kB.

- **Measured:** 2026-12-18 (before) and 2026-12-21 (after), PostgreSQL 18.7 on `db.t4g.micro` (2 processors, 1 GB memory)
- **Endpoint:** `GET /reports/top-products?start=...&end=...&limit=10`, the ten products with the highest revenue
- **Workload:** load test button ([ADR-0011](../adr/0011-load-tests-from-the-pipeline.md)), profile `read-heavy`, only `top_products`, 0.03 requests
  per second for 10 minutes after 1 minute of warm-up, seed 1. Each request asks for 7, 30 or 90 days up to 2026-11-01
- **Data:** 5 million orders (403 MB), 15 million order lines (977 MB)

| Period | Orders | Order lines | Share of all lines |
|---|---|---|---|
| 7 days | 59,859 | 179,658 | 1.2 % |
| 30 days | 255,516 | 766,538 | 5 % |
| 90 days | 758,285 | 2,275,069 | 15 % |

## 1. The query
```sql
select i.product_id, p.name, sum(i.quantity) as units, sum(i.quantity * i.unit_price) as revenue
from shop.orders o
join shop.order_items i on i.order_id = o.id
join shop.products p on p.id = i.product_id
where o.created_at >= $1 and o.created_at < $2
  and o.status not in ('cancelled', 'returned')
group by i.product_id, p.name
order by revenue desc, i.product_id
limit $3
```
The time stands in `orders`, the amounts in `order_items`. An order line has no time of its own.

## 2. Baseline

**The plan** for a quarter, as the database logged it during the load test (`auto_explain`, without row counts). A week and a month had the same shape:
```text
Limit  (cost=882043.25..882043.27 rows=10 width=66)
  ->  Sort  (cost=882043.25..887649.29 rows=2242417 width=66)
        Sort Key: (sum(((i.quantity)::numeric * i.unit_price))) DESC, i.product_id
        ->  GroupAggregate  (cost=510752.55..833585.42 rows=2242417 width=66)
              Group Key: i.product_id, p.name
              ->  Gather Merge  (cost=510752.55..771918.96 rows=2242417 width=36)
                    Workers Planned: 2
                    ->  Sort  (cost=509752.52..512088.37 rows=934340 width=36)
                          Sort Key: i.product_id, p.name
                          ->  Parallel Hash Join  (cost=97569.61..391545.95 rows=934340 width=36)
                                Hash Cond: (i.product_id = p.id)
                                ->  Parallel Hash Join  (cost=93439.10..384962.70 rows=934340 width=18)
                                      Hash Cond: (i.order_id = o.id)
                                      ->  Parallel Seq Scan on order_items i  (cost=0.00..188116.62 rows=6270462 width=26)
                                      ->  Parallel Hash  (cost=88329.85..88329.85 rows=311380 width=8)
                                            ->  Parallel Seq Scan on orders o  (cost=0.00..88329.85 rows=311380 width=8)
                                                  Filter: ((created_at >= '2026-08-03 ...') AND (created_at < '2026-11-01 ...') AND (status <> ALL ('{cancelled,returned}'::text[])))
                                ->  Parallel Hash  (cost=3609.67..3609.67 rows=41667 width=26)
                                      ->  Parallel Seq Scan on products p  (cost=0.00..3609.67 rows=41667 width=26)
```

**The load test:** 21 requests, none failed, median 11.6 s, 95th percentile 27.1 s, slowest 27.8 s, close to the app's limit of 30 s per statement.
In earlier load tests that mixed all endpoints, 10 calls reached that limit and were stopped. Performance Insights: 180,397 pages per call, 93 %
of them from disk, and 63,187 temporary pages written per call (about 490 MB).

## 3. Diagnosis

| Finding | Where it shows |
|---|---|
| Every call reads both tables in full, for 1 to 15 % of their rows | `Parallel Seq Scan` on `orders` and on `order_items`; the same 180,000 pages for a week and for a quarter |
| Most of that is `order_items`, and no condition of the query limits it | 977 of 1,380 MB. The only link to the period is the join with `orders` |
| The lines of a period do lie together | Order numbers grow with time, and the primary key of `order_items` starts with the order number. The order of both tables on disk follows it (correlation 1.0) |
| PostgreSQL can't know that | It keeps statistics about each column, not about "a later order has a higher number" |
| The lines are sorted by product and name before they are added up, on disk | `GroupAggregate` over a `Sort`; `work_mem` is 4 MB. PostgreSQL expected 2.2 million groups. There are only 100,000 products |

## 4. Options
Tried on a copy in the `db` workflow, as in [INV-04](04-event-counts.md): the same generator and seed, the same PostgreSQL image and planner settings.
The trial is [`05-top-products.sh`](../../db/investigations/05-top-products.sh). It measures twice: after a `VACUUM`, and after 49,870 status changes of
the kind the background traffic makes ([ADR-0010](../adr/0010-traffic-generator.md)). It also checks that every rewritten statement returns
exactly the same ten products as the original.

**Statements**
| Name | What it does |
|---|---|
| Original | As above |
| Grouped | Adds up per product first and looks up the ten names at the end |
| **Bounded** | Grouped, and reads only the lines between the lowest and the highest order number of the period |

**Pages per call on the copy, after the status changes** (without an index the original reads 180,622, whatever the period):
| Index | Size | Statement | 7 days | 30 days | 90 days |
|---|---|---|---|---|---|
| None | – | Bounded | 341,626 | 116,126 | 139,992 |
| B-tree on `orders (created_at)` | 107 MB | Original | 138,668 | 171,360 | 179,198 |
| | | Bounded | 22,102 | 96,972 | 135,338 |
| The same, `include (status, id)` | 236 MB | Bounded | 22,498 | 99,207 | 129,218 |
| The same, and a covering index on `order_items` | 947 MB | Bounded | 21,395 | 91,789 | 106,926 |
| BRIN on `orders (created_at)` | 32 kB | Original | 129,687 | 131,762 | 136,983 |
| **BRIN on `orders (created_at)`** | **32 kB** | **Bounded** | 240,046 | **18,401** | **52,824** |

- **An index alone doesn't help.** It finds the orders of the period, and then `order_items` is still read in full. This is the case of all
  "Original" rows.
- **The lowest number has to be asked for with care.** Written as a plain `min(id)` with the period as condition, PostgreSQL walks the primary
  key from order 1 until it meets an order of the period: 64,410 pages for a week. `offset 0` in the inner select keeps it apart, and the
  numbers come from the time index.
- **BRIN instead of B-tree:** every status change moves the order's row to the end of the table. Right after the `VACUUM` the B-tree read
  19,369 pages for a month; after the status changes 96,972, because it follows the time and jumps between the old pages and the end. BRIN reads each page
  once, in the order of the disk: 17,549 pages before, 18,401 after.
- **The covering index** makes a quarter cheaper, for 947 MB on a server with 1 GB of memory.
- **240,046 pages for a week:** on the copy PostgreSQL looked up the lines order by order. Only 256 of these visits went to the disk. The server
  chose another plan (section 6).
- **One plan for all periods** (a prepared statement that PostgreSQL stops planning anew) reads about 1 million pages for a month: it looks up the
  lines order by order for every period. As in [INV-03](03-orders-by-status.md), the application never prepares this statement.

## 5. Change applied
The index, as migration [`0012`](../../db/migrations/0012_orders_created_at_index.sql):
```sql
create index concurrently orders_created_at_idx on shop.orders using brin (created_at) with (pages_per_range = 128, autosummarize = on);
```
The migration built it in 5.5 s, with the background traffic paused; no request failed.

The statement ([`sql.py`](../../app/shop/sql.py)):
```sql
with bounds as materialized (
  select min(id) as low, max(id) as high
  from (select id from shop.orders where created_at >= $1 and created_at < $2 offset 0) placed
)
select t.product_id, p.name, t.units, t.revenue
from (
  select i.product_id, sum(i.quantity) as units, sum(i.quantity * i.unit_price) as revenue
  from shop.orders o
  join shop.order_items i on i.order_id = o.id
  where o.created_at >= $1 and o.created_at < $2
    and o.status not in ('cancelled', 'returned')
    and i.order_id between (select low from bounds) and (select high from bounds)
  group by i.product_id
  order by revenue desc, i.product_id
  limit $3
) t
join shop.products p on p.id = t.product_id
order by t.revenue desc, t.product_id
```
**The result can't depend on the order of the numbers.** The range runs from the lowest to the highest number that the period really has, and the
join still checks the time of each order. An order with an unusual number only makes the range wider.

## 6. After
Same requests, same seed, in the same order.

| Period | Calls | Before, median | After, median |
|---|---|---|---|
| 7 days | 11 | 10.1 s | **0.7 s** |
| 30 days | 1 | 11.6 s | **4.1 s** |
| 90 days | 12 | 26.8 s | **14.8 s** |

Time in the database as the app's log shows it, warm-up included.

| Metric, all periods together | Before | After |
|---|---|---|
| Requests, failed | 21, 0 % | 21, 0 % |
| **Pages per call** | **180,397** | **28,904** |
| Of these from disk | 168,095 (1.3 GB) | 17,105 (134 MB) |
| Temporary pages written per call | 63,187 | 24,284 |
| Mean time of the statement | 18.9 s | 7.7 s |
| 95th percentile of the request | 27.1 s | 15.5 s |
| Median of the request | 11.6 s | 4.1 s (half of the calls are far below it, half far above) |
| Processors waiting for disk | 39 to 43 % | 13 to 19 % |
| Highest disk read rate | 93 MB/s | 32 MB/s |
| Disk burst credit | 99 → 84 % | 99 → 92 % |
| Swapping, in and out | At most 0.8 MB/s each | Up to 3.9 MB/s each |
| Alerts | `app-slow` | `app-slow` |

**The plan** for a quarter, logged by the database:
```text
Nested Loop  (cost=244347.20..244430.03 rows=10 width=66)
  CTE bounds
    ->  Aggregate  (cost=67299.89..67299.90 rows=1 width=16)
          ->  Bitmap Heap Scan on orders  (cost=207.55..63508.51 rows=758276 width=8)
                ->  Bitmap Index Scan on orders_created_at_idx  (cost=0.00..17.98 rows=767664 width=0)
  ->  Limit  (cost=177047.00..177047.03 rows=10 width=48)
        ->  Sort  (cost=177046.96..177075.00 rows=11214 width=48)
              ->  GroupAggregate  (cost=175218.23..176804.63 rows=11214 width=48)
                    Group Key: i.product_id
                    ->  Gather Merge  (cost=175218.23..176524.28 rows=11214 width=18)
                          Workers Planned: 2
                          ->  Sort  (cost=174218.20..174229.88 rows=4672 width=18)
                                Sort Key: i.product_id
                                ->  Parallel Hash Join  (cost=113806.25..173933.45 rows=4672 width=18)
                                      Hash Cond: (o.id = i.order_id)
                                      ->  Parallel Bitmap Heap Scan on orders o  (cost=204.79..57588.34 rows=311335 width=8)
                                            Filter: (status <> ALL ('{cancelled,returned}'::text[]))
                                            ->  Bitmap Index Scan on orders_created_at_idx  (cost=0.00..17.98 rows=767664 width=0)
                                      ->  Parallel Hash  (cost=113209.50..113209.50 rows=31357 width=26)
                                            ->  Parallel Index Scan using order_items_pkey on order_items i  (cost=0.43..113209.50 rows=31357 width=26)
                                                  Index Cond: ((order_id >= (InitPlan 2).col1) AND (order_id <= (InitPlan 3).col1))
  ->  Index Scan using products_pkey on products p  (cost=0.29..8.31 rows=1 width=26)
        Index Cond: (id = i.product_id)
```
(The conditions on the time and the parts that read `bounds` are left out.) A week and a month use the same joins. On the copy, the week
was planned order by order instead: the copy's statistics expected 30,912 orders in it, the server's 58,924, which is nearly right.

**Where a quarter's time goes.** The 12 quarters take over 90 % of the run's database time. Performance Insights divides that time:

| Share | Waiting for |
|---|---|
| 38 % | Order lines and orders from the disk (another 6 % is reading in the background) |
| 20 % | Nothing: computing |
| 18 % | Temporary files, written and read again: the lines don't fit into `work_mem` |
| 16 % | The parallel processes for each other |

On the copy a quarter took 1.8 s with the same joins: the pipeline's machine has more memory and reads faster.

## 7. Trade-offs and conclusion
- **Storage and writing:** 32 kB. Placing an order or changing its status adds no entry of its own to a BRIN index.
- **More swapping.** Up to 3.9 MB/s in and out, against 0.8 before. A likely reason: a full read of a large table uses a small part of
  the database's cache, while a read through an index fills all of it. The two runs also began differently: the second one less than 4 hours
  after the morning start, with 41 MB swapped out, the first with 124 MB. This is not proven.
- **It depends on order numbers that grow with time.** If old orders were imported with new numbers, the result would stay right, but the
  range could grow to the whole table.
- **The ranges get wider with time.** Orders that changed their status lie at the end of the table, next to new ones. If a `VACUUM` frees space in the
  old pages, changed orders are written there as well, and a range of pages then covers a longer time. Autovacuum does that since
  [INV-07](07-cleanup.md), which measured what it costs this report.
- **PostgreSQL still guesses the lines wrong.** For a range between two results it assumes 0.5 % of the table, 75,000 lines. A quarter has 2.3 million. It
  therefore chooses to sort them, on disk.
- **For a fast quarter,** two ways are open. Neither was measured on the server:
  - Ask for the two order numbers first, send them as values, and give this one statement more memory. PostgreSQL then estimates the lines
    correctly. On the copy, with `work_mem` 32 MB and the 236 MB index, a quarter read 32,305 pages and wrote no temporary files. On a server
    with 1 GB that memory is a risk: every parallel process may use it, several times.
  - Store the sums per day and product, like `mv_daily_sales` does per day and category. The report then shows the state of the last refresh.
- **Tests keep it together** ([`test_api.py`](../../app/tests/integration/test_api.py), [`test_indexes.py`](../../app/tests/integration/test_indexes.py)): the
  same products as a separate query for a day, two months, a year and an empty period; an order whose number doesn't fit its time; the two numbers
  come from the time index; the lines are limited to the range; the statement is never prepared.
- **When this choice would no longer be right:** if quarters or years were asked for often. Then stored sums are the better way.

## 8. SQL used

**The lines of a period lie together:**
```sql
select tablename, attname, correlation from pg_stats
where schemaname = 'shop' and (tablename, attname) in (('orders', 'created_at'), ('order_items', 'order_id'));
```

**How many orders and lines a period has, and its range of numbers:**
```sql
select count(*), min(id), max(id),
  (select count(*) from shop.order_items i where i.order_id between min(o.id) and max(o.id)) as lines
from shop.orders o where created_at >= '2026-08-03' and created_at < '2026-11-01';
```

**Two statements return the same rows:** no row may be left in either direction (`top_original` and `top_bounded` are the two statements as functions):
```sql
(select * from top_original('2026-08-03', '2026-11-01', 10) except all select * from top_bounded('2026-08-03', '2026-11-01', 10))
union all
(select * from top_bounded('2026-08-03', '2026-11-01', 10) except all select * from top_original('2026-08-03', '2026-11-01', 10));
```

**One plan for all values**, to see what a prepared statement may end up with:
```sql
set plan_cache_mode = force_generic_plan;
explain (analyze, buffers) execute top('2026-10-02', '2026-11-01', 10);
```

**Pages per call and what the statement waits for, without a connection to the database:** Performance Insights, as in [INV-04](04-event-counts.md), grouped
by `db.sql_tokenized` for the pages and by `db.wait_event` for the waits.
