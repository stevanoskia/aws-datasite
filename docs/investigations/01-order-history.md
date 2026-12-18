# INV-01: The order history of one customer

**Result:** one index, `orders (customer_id, created_at)`, takes the statement from 51,810 pages to 14.5 per call, and the endpoint
from a median of 1.67 s to 12.6 ms. The same server now answers 20 requests per second without a failure; before, 0.2 per second was
already its limit.

- **Measured:** 2026-12-16, PostgreSQL 18.7 on `db.t4g.micro` (2 processors, 1 GB memory); the cost of writing from the app log
  of 2026-12-08 to 2026-12-18
- **Endpoint:** `GET /customers/{id}/orders`, also used by the page with the customer's orders
- **Workload:** load test button ([ADR-0011](../adr/0011-load-tests-from-the-pipeline.md)), profile `read-heavy`, only `order_history`,
  0.2 requests per second for 10 minutes after 1 minute of warm-up, seed 1
- **Data:** 5,012,095 orders of 499,616 customers; table 404 MB, its primary key 107 MB

## 1. The query
```sql
select id, status, total, created_at
from shop.orders
where customer_id = $1
order by created_at desc, id desc
limit $2 offset $3
```
It returns one page (20 orders) of a customer's orders, newest first. `id` makes the order unambiguous when two orders have the same
time. Before it, the app looks the customer up by primary key.

## 2. Baseline

**How many orders a customer has** decides how much a statement like this has to read:

| Customers | Orders each |
|---|---|
| Half of them | At most 8 |
| 99 % | At most 30 |
| The five largest | About 100,000, together 10 % of all orders |
| The next one after them | 688 |

**The plan** for one of the five largest customers. It is the same for customer 6 (688 orders) and customer 250000 (11 orders):
```text
Limit (actual time=1923.586..3882.029 rows=20.00 loops=1)
  Buffers: shared hit=21332 read=30478
  ->  Gather Merge (actual time=1920.709..3879.134 rows=20.00 loops=1)
        Workers Launched: 2
        ->  Sort (actual time=1869.552..1870.365 rows=20.00 loops=3)
              Sort Key: created_at DESC, id DESC
              Sort Method: top-N heapsort  Memory: 27kB
              ->  Parallel Seq Scan on orders (cost=0.00..77862.79 rows=41898 width=31) (actual time=1.865..1843.903 rows=33232.00 loops=3)
                    Filter: (customer_id = 1)
                    Rows Removed by Filter: 1637466
                    Buffers: shared hit=21242 read=30478
Execution Time: 4261.565 ms
```

**The load test, twice:**

| | Run 1 | Run 2 |
|---|---|---|
| Requests, failed | 120, 0 % | 117, 13 % |
| Median | 1,667 ms | 3,216 ms |
| 95th percentile | 6.3 s | 37.7 s |
| Slowest | 11.3 s | 45.1 s |
| Pages per call (`pg_stat_statements`) | 51,810, 66 % of them from disk | 51,809, 55 % from disk |
| Mean time in the database | 2.09 s | 5.17 s |

The pages are the same in both runs, the times are not. **Times on this server depend on the state of its memory; pages only depend on
the plan and the data.** So the comparison below uses pages first.

**What happened in run 2:** the first six minutes were like run 1. Then the server ran short of memory and moved it to the disk and back
(swapping). Performance Insights showed it inside the instance's operating system: swap traffic rose from about 1 to more than 2,000 KB
per second, the processors waited for the disk up to 73 % of the time (normally below 2 %), and the load average went from 0.5 to 14 on two
processors. Even `select version()` took 2 to 3 seconds. AWS did not slow the processors down (steal below 3 %).

## 3. Diagnosis

| Finding | Where it shows |
|---|---|
| Every call reads the whole table, for 11 orders as for 100,000 | `Parallel Seq Scan`; 51,810 pages are the table |
| Nearly everything that is read is thrown away | `Rows Removed by Filter`: 1.64 million per process, three processes |
| The sort is not the problem | `top-N heapsort`, 27 kB of memory |
| The table doesn't fit into the cache (179 MB), so each call also evicts what others need | More than half of the pages come from disk |
| A wrong estimate is not the cause either | The planner expects 26 orders for a small customer and finds 11, because it counts 165,715 different customers instead of 499,616. It has no other way to read the rows |

The only index, the primary key on `id`, doesn't help to find a customer's orders.

## 4. Options
All four were built on the real data with `create index concurrently`, measured with the same calls, and dropped again. Pages per call:

| Index on `orders` | Size | Large customer, page 1 / page 4 | 688 orders | 11 orders | Plan |
|---|---|---|---|---|---|
| None | – | 51,810 | 51,810 | 51,810 | Seq scan, sort |
| a: `(customer_id)` | 44 MB | 44,993 / 44,990 | 687 | 14 | Bitmap scan, sort |
| **b: `(customer_id, created_at)`** | **151 MB** | **14 to 17 / 47** | **24** | **15** | Index scan backward, incremental sort |
| c: `(customer_id, created_at, id)` | 194 MB | 14 / 48 | 23 | 14 | Index scan backward |
| d: c `include (status, total)` | 322 MB | 15 / 49 | 4 | 6 | Index only scan backward |

- **a** is the obvious index and good for 99.999 % of the customers. For the five largest it still reads 44,990 pages: their orders are
  spread over the whole table, and all 100,000 must be fetched before they can be sorted. It took 7.5 to 17.5 s.
- **b** adds the order. PostgreSQL goes to the customer's newest entry, reads backwards and stops after 20. How many orders the customer
  has doesn't matter any more.
- **c** saves the small sort of orders with the same time, at most 3 pages, for 43 MB more.
- **d** answers small customers without the table. For the largest ones it still has to look into the table for rows changed since the
  last `VACUUM`. It is twice the size, and a change of an order's status has to be written into the index as well.

Not needed: `desc` in the index. Both sort columns go the same way, and an index is read backwards as fast as forwards.

**Parameters:** psycopg sends small customer numbers as `smallint`, and PostgreSQL may switch a prepared statement to one plan for all
values. Both were tried (`customer_id = 1::smallint`; `plan_cache_mode = force_generic_plan` with customers 1 and 250000): the same index is used.

## 5. Change applied
Option b, as migration [`0008`](../../db/migrations/0008_order_history_index.sql):
```sql
create index concurrently orders_customer_id_created_at_idx on shop.orders (customer_id, created_at);
```
It is the smallest index that makes the cost independent of the customer's size.

**Building it without disturbing the shop:** `concurrently` doesn't block writes, but a build needs memory and disk. During the trial, next to
the background traffic, 38 of about 450 requests failed. The migration therefore pauses that traffic, uses one process and 16 MB of sort
memory ([ADR-0008](../adr/0008-deployment.md)):

| | Trial | Migration |
|---|---|---|
| Time | 44.7 s | 22 s |
| Failed requests | 38 (all four builds and their test queries) | 0 |

How much the pause and the smaller memory each contributed was not measured here. [INV-02](02-order-payments.md) shows that the smaller
memory alone is not enough.

## 6. After
Same workload, same seed. The background traffic had added about 200 orders in between.

| Metric | Before, run 1 | Before, run 2 | After |
|---|---|---|---|
| Requests, failed | 120, 0 % | 117, 13 % | 120, 0 % |
| **Pages per call** | **51,810** | **51,809** | **14.5** |
| Median | 1,667 ms | 3,216 ms | 12.6 ms |
| 95th percentile | 6.3 s | 37.7 s | 26 ms |
| Slowest | 11.3 s | 45.1 s | 52 ms |
| Read from disk | 86 MB/s | 50, later 22 MB/s | 0.25 MB/s |
| Processors waiting for disk | – | Up to 73 % | Below 3 % |
| Alerts | `app-slow`, `app-errors` fired during the two runs | | None |

**The plan** for the same large customer (from the trial, where the index had another name):
```text
Limit (actual time=3.565..3.568 rows=20.00 loops=1)
  Buffers: shared hit=17
  ->  Incremental Sort (actual time=3.563..3.565 rows=20.00 loops=1)
        Sort Key: created_at DESC, id DESC
        Presorted Key: created_at
        ->  Index Scan Backward using trial_orders_b on orders (cost=0.43..209245.86 rows=100409 width=31) (actual time=0.589..0.605 rows=21.00 loops=1)
              Index Cond: (customer_id = 1)
              Buffers: shared hit=14
Execution Time: 4.259 ms
```
How to read it: `Presorted Key: created_at` means that the index already delivers the rows in order of time, and only rows with the same
time are sorted. The scan stops after 21 of the customer's 99,696 rows.

**A hundred times the rate** (20 requests per second for 5 minutes):

| Requests | Failed | Median | 95th percentile | 99th percentile | Slowest |
|---|---|---|---|---|---|
| 5,981 | 0 % | 9.3 ms | 72 ms | 1.2 s | 4.0 s |

The processors were at 5 to 10 %. Every answer above one second, 63 of them, falls into the same 10 seconds. In that time the whole server was slow:
the monitoring's small queries took 0.7 to 1.6 s as well, and it was the minute with the most memory moved out to the disk. The likely cause is the
server's 1 GB of memory; that is not proven. In the whole run the load generator skipped 20 requests.

**What placing an order costs now.** `POST /orders` writes a row into `orders` and one into `payments`, so it also writes into this
index and into those of [INV-02](02-order-payments.md) and [INV-03](03-orders-by-status.md). Measured: the time each request spent in the
database (`db_ms` in the app log) for every order the background traffic placed, about 1,000 a day. Left out: the first 10 minutes after
the server starts, the load tests and the work on the indexes, each with 5 minutes before and 15 after. Control: inserting an event, which
writes into none of these tables.

| Database time per request, median | Before, 7 days (range of the daily medians) | `orders` + `payments` indexes, 1 day | All three, 1 day |
|---|---|---|---|
| Orders, 06:10-08:24 UTC | 7.8 ms (7.3-8.1), 1,253 orders | 8.8 ms, 170 | 8.3 ms, 166 |
| Orders, 13:00-18:00 UTC | 6.8 ms (6.1-8.0, 6 days), 2,549 orders | – | 9.7 ms, 376 |
| Control: events, whole day | 1.3 ms (1.3-1.4) | 1.3 ms | 1.3 ms |

The control did not move, and the app's statements for an order did not change, so the difference belongs to the order's own writes:
0.5 to 1 ms in the mornings, about 3 ms in the one afternoon with all three indexes, 6 to 43 % more. Each comparison rests on one or two
days with the indexes: after them, the background traffic also moves orders on
([ADR-0010](../adr/0010-traffic-generator.md)), which changes the workload. Likely cause, not proven: a new order lands at a random place in
this index (by customer), so the index page often has to be read from disk first. The other two indexes take new rows at one place, the end of
their range (the highest order number; the newest pending order), where the page is already in memory. Proving it needs the pages read per
insert (`pg_stat_statements`).

## 7. Trade-offs and conclusion
- **Storage:** 151 MB, more than a third of the table's size, and more than the primary key.
- **Writes:** with the three indexes of INV-01 to INV-03, placing an order spends 0.5 to 3 ms more in the database (7 to 8 ms before);
  other inserts are unchanged. At about 1,000 orders a day that is small next to what the index saves (1.7 s per order history before).
  With many more writes, an index that takes new rows at random places costs the most.
- **A test keeps the statement and the index together:** it fails when the statement can't use the index any more
  ([`test_indexes.py`](../../app/tests/integration/test_indexes.py)). Another one lists the indexes the schema may have.
- **Later pages cost more:** `offset` reads and skips all orders before the page (page 1: 14 pages, page 4: 47). Deep pages of a large customer
  would need a different statement, which continues after the last order shown instead of counting from the start.
- **When b would no longer be right:** another sort order, such as by total, or a filter on the status that leaves few orders of a large customer.
- **The server's memory stays the limit.** This statement no longer reads whole tables, but the others without an index still do.

## 8. SQL used

**Work per call**, read before and after a run; the difference belongs to the run. `shared_blks_hit` are pages found in the cache,
`shared_blks_read` pages read from disk, 8 kB each. The statement has two entries, one per number type the driver sends.
```sql
select now(), sum(s.calls) as calls, sum(s.total_exec_time) as total_ms,
       sum(s.shared_blks_hit) as pages_cache, sum(s.shared_blks_read) as pages_disk
from pg_stat_statements s
join pg_roles r on r.oid = s.userid and r.rolname = 'shop_app'
where s.query like '%from shop.orders%where customer_id%order by created_at desc%';
```

**How the orders are spread over the customers.** A mean alone (10) would hide the five customers for whom index a fails.
```sql
select count(*) as customers, round(avg(n), 1) as mean, max(n) as most,
       percentile_disc(0.5) within group (order by n) as median,
       percentile_disc(0.99) within group (order by n) as p99,
       count(*) filter (where n > 10000) as big_customers
from (select customer_id, count(*) as n from shop.orders group by customer_id) c;
```

**What the planner knows about the column.** `n_distinct` is its count of different customers, `correlation` how well the table's order
follows the column (1 = fully, here 0.01: a customer's orders are everywhere).
```sql
select c.reltuples::bigint as estimated_rows, c.relpages, s.n_distinct, s.correlation, s.most_common_freqs[1:6]
from pg_class c
join pg_stats s on s.schemaname = 'shop' and s.tablename = 'orders' and s.attname = 'customer_id'
where c.oid = 'shop.orders'::regclass;
```

**The plan.** `analyze` runs the statement, `buffers` counts its pages.
```sql
explain (analyze, buffers, settings)
select id, status, total, created_at from shop.orders
where customer_id = 1 order by created_at desc, id desc limit 20 offset 0;
```

**The cost of writing** (CloudWatch Logs Insights on `/datasite/app`, one query per day; the times to leave out were then removed by
script). For the control, `route = "/events"`.
```text
filter message = "request" and method = "POST" and route = "/orders" and status = 201
| fields @timestamp, db_ms, duration_ms, db_queries, pool_wait_ms
| sort @timestamp asc | limit 10000
```
