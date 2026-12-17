# INV-02: The payments of one order

**Result:** one index, `payments (order_id)`, takes the two statements that look for an order's payments from 47,837 pages to
4 (showing an order) and from 47,846 to 16 (changing its status). The median of showing an order falls from 1.57 s to
13 ms, of changing its status from 3.43 s to 18 ms.

- **Measured:** 2026-12-16 and 2026-12-17, PostgreSQL 18.7 on `db.t4g.micro` (2 processors, 1 GB memory)
- **Endpoints:** `GET /orders/{id}` (shows an order, with its payments) and `PUT /orders/{id}/status` (changes its status, and the payment's with it)
- **Workload:** load test button ([ADR-0011](../adr/0011-load-tests-from-the-pipeline.md)), profile `read-heavy`, one endpoint at a time, 10 minutes each:
  `order_detail` with 0.2 requests per second, 1 minute of warm-up, seed 1; `change_status` with 0.1 per second, no warm-up, seed 1 before and
  seed 2 after (reason in section 6)
- **Data:** 5,012,435 payments, one per order; table 374 MB, its primary key 107 MB

## 1. The queries
```sql
-- show an order
select id, method, status, amount, created_at
from shop.payments
where order_id = $1
order by id

-- change its status, in the same transaction as the order itself
update shop.payments set status = $1 where order_id = $2
```
Both look for the payments of one order. The table allows several per order, for example a second attempt after a refused card, so the app
asks for all of them.

## 2. Baseline

**The plan** for one order in the middle of the table. It is the same for the first and the last one:
```text
Sort (actual time=1764.315..3021.113 rows=1.00 loops=1)
  Sort Key: id
  Buffers: shared hit=21251 read=26586
  ->  Gather (actual time=1653.542..3011.697 rows=1.00 loops=1)
        Workers Launched: 2
        ->  Parallel Seq Scan on payments (cost=0.00..73995.61 rows=1 width=36) (actual time=947.962..1234.618 rows=0.33 loops=3)
              Filter: (order_id = 2500000)
              Rows Removed by Filter: 1670799
              Buffers: shared hit=21251 read=26586
Execution Time: 3042.177 ms
```
The update has the same scan, in one process: PostgreSQL doesn't use parallel workers for a statement that changes rows.

**The load tests:**

| | Show an order | Change its status |
|---|---|---|
| Requests, failed | 120, 0 % | 60, 0 % |
| Median | 1,571 ms | 3,426 ms |
| 95th percentile | 2.8 s | 16.0 s |
| Slowest | 7.3 s | 28.2 s |
| Pages per call (`pg_stat_statements`) | 47,837, 64 % of them from disk | 47,846, 54 % from disk |
| Mean time of the statement | 1.66 s | 2.60 s |

Nothing failed, because the rates are low: one order every 5 seconds, one change every 10. The processors still waited for the disk
21 to 74 % of the time (just before the runs: at most 6 %), the disk delivered 19 to 75 MB/s, and `app-slow` fired in both runs.

## 3. Diagnosis

| Finding | Where it shows |
|---|---|
| Every call reads the whole table to find one row | `Seq Scan`; 47,837 pages are the table |
| All but one of 5 million rows are thrown away | `Rows Removed by Filter`: 1.67 million per process, three processes |
| The planner isn't wrong | It expects 1 row and finds 1. `order_id` has a different value in every row (`n_distinct` -1), and the planner knows it. It has no other way to the row |
| The order stays locked while the table is read | The app locks the order first, so that two changes of the same order can't both succeed. The lock lasts until the end of the transaction, so a second change of this order waits for the scan as well |

The foreign key from `payments` to `orders` doesn't help: PostgreSQL makes an index for the referenced side only (the primary key of `orders`),
not for the referencing column.

## 4. Options
Three were built on the real data with `create index concurrently`, measured with the same calls, and dropped again. Pages per call:

| Index on `payments` | Size | Build | Show: first order / middle / placed the same day | Change (two orders) |
|---|---|---|---|---|
| None | – | – | 47,837 | 47,846 |
| **a: `(order_id)`** | **107 MB** | **32 s** | **4 / 4 / 4** | **32, 16** |
| b: a `include (method, status, amount, created_at, id)` | About 300 MB (calculated) | Not built | | |
| c: hash `(order_id)` | 128 MB | 43 s | 2 / 2 / 2 | 29, 13 |
| d: BRIN `(order_id)`, 32 pages per range | 72 kB | 6 s | 42 / 136 / 40 | 132, 148 |

- **a** goes down three levels of the index to the order, then to the row. It needs no care.
- **b** could save only the last of the 4 pages, for three times the size. A change of the status would have to be written into it as well.
- **c** finds the row with 2 pages instead of 4, which no customer notices. It is 20 % larger, takes longer to build, and answers only `=`:
  no range and no order.
- **d** is a thousand times smaller. It only notes the lowest and highest order of every 32 pages. That works because the table is stored in the order of
  its orders (correlation 1.0). But a full page has no room for the new version of a changed row, so it goes to the end of the table (58 of
  58 changes in the load test). There, one old order widens the range of its 32 pages to millions of orders. After 62 changes
  most reads had to look through 4 ranges instead of 1. It gets worse with every change, so it would need regular maintenance.

Not unique, on purpose: several payments per order are allowed.

**Parameters:** as in [INV-01](01-order-history.md), small order numbers arrive as `smallint`, and PostgreSQL may switch to one plan for all values.
Both were tried, and all three indexes were used in both cases.

## 5. Change applied
Option a, as migration [`0009`](../../db/migrations/0009_payments_order_index.sql):
```sql
create index concurrently payments_order_id_idx on shop.payments (order_id);
```

**What protects the shop during a build:** the trial already used the migration's careful settings, one process and 16 MB of sort memory, but
the background traffic kept running. The migration pauses it ([ADR-0008](../adr/0008-deployment.md)):

| | Trial, index a | Trial, index c | Migration |
|---|---|---|---|
| Sort memory, processes | 16 MB, one | 16 MB, one | 16 MB, one |
| Background traffic | Running | Running | Paused |
| Time | 31.6 s | 43.4 s | 19.7 s |
| Failed requests | 4 | 10 | 0 |

So the settings alone are not enough on this server. With the pause, nobody asks while the build needs the memory and the disk. On a shop with
customers that means: announce it, or build at a quiet time.

## 6. After

**Why seed 2 for the status changes:** the test sets orders to "returned". The same seed picks the same orders, which are returned already, and
the app refuses the second change before it touches `payments`. So the run after the change uses other random orders, and no warm-up, which would use
up the first orders of the run. The plan and the work are the same for every order.

| Metric | Show, before | Show, after | Change, before | Change, after |
|---|---|---|---|---|
| Requests, failed | 120, 0 % | 120, 0 % | 60, 0 % | 61, 0 % |
| **Pages per call** | **47,837** | **4** (first 16 calls) | **47,846** | **16** |
| Mean time of the statement | 1,660 ms | About 0.3 ms (first 16 calls) | 2,596 ms | 3.0 ms |
| Median of the request | 1,571 ms | 13.2 ms | 3,426 ms | 18.5 ms |
| 95th percentile | 2.8 s | 22 ms | 16.0 s | 24 ms |
| Slowest | 7.3 s | 53 ms | 28.2 s | 27 ms |
| Processors waiting for disk | 21 to 41 % | 0.8 to 3.7 % | 31 to 74 % | 0.1 to 0.9 % |
| Read from disk | 45 to 75 MB/s | 0.05 MB/s, at most 1.2 | 19 to 24 MB/s | 0.01 MB/s, at most 0.8 |
| Alerts | `app-slow` | None | `app-slow` | None |

**The plan** for the same order:
```text
Sort (actual time=1.318..1.319 rows=1.00 loops=1)
  Sort Key: id
  Buffers: shared hit=2 read=2
  ->  Index Scan using payments_order_id_idx on payments (cost=0.43..8.45 rows=1 width=36) (actual time=1.307..1.309 rows=1.00 loops=1)
        Index Cond: (order_id = 2500000)
        Buffers: shared hit=2 read=2
Execution Time: 1.345 ms
```
A status change needs 12 pages more than showing the order: it looks for the row in the same way, then writes the new version on another page
and an entry into both indexes.

## 7. Trade-offs and conclusion
- **Storage:** 107 MB, as much as the primary key. Both indexes together are 57 % of the table's size.
- **Every status change writes into both indexes of the table,** because the changed row moves to another page. Free space in the pages (`fillfactor`)
  would let most changes stay on their page and skip the indexes, at the price of a larger table.
- **A foreign key without an index is a good first suspect** when a detail page is slow. Here it was hidden as long as the traffic was light: no request
  failed, each just read 12,000 times the pages it needed.
- **A test keeps the statements and the index together:** it fails when one of the two can't use it any more
  ([`test_indexes.py`](../../app/tests/integration/test_indexes.py)).
- **When a would no longer be right:** if payments were hardly ever changed and storage mattered, the BRIN index would do the job with 72 kB.

## 8. SQL used

**Work per call.** The statistics start again with every start of the database, so a reading belongs to one day.
```sql
select left(s.query, 60) as query, s.calls, round(s.mean_exec_time::numeric, 1) as mean_ms,
       round((s.shared_blks_hit + s.shared_blks_read)::numeric / s.calls, 1) as pages_per_call
from pg_stat_statements s
join pg_roles r on r.oid = s.userid and r.rolname = 'shop_app'
where s.query ~* '(from|update) +shop.payments'
order by s.calls desc;
```

**What the planner knows about the column, and how the table is stored.** `n_distinct` -1 means that every row has its own value, `correlation` 1.0 that
the table is stored in the order of the column: the condition for a BRIN index.
```sql
select c.reltuples::bigint as estimated_rows, c.relpages, s.n_distinct, s.correlation
from pg_class c
join pg_stats s on s.schemaname = 'shop' and s.tablename = 'payments' and s.attname = 'order_id'
where c.oid = 'shop.payments'::regclass;
```

**Where changed rows go.** `n_tup_hot_upd` are changes that stay on their page and need no index entry, `n_tup_newpage_upd` those that move to
another page. Here 0 and 58.
```sql
select n_tup_upd, n_tup_hot_upd, n_tup_newpage_upd, seq_scan, idx_scan
from pg_stat_user_tables
where relid = 'shop.payments'::regclass;
```

**The plan of the update without changing anything.** `explain` without `analyze` only plans it. With `analyze` it runs: then inside a transaction
that is rolled back.
```sql
begin;
explain (analyze, buffers, wal) update shop.payments set status = 'refunded' where order_id = 1250000;
rollback;
```
