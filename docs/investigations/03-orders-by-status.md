# INV-03: The oldest orders of a status

**Result:** a partial index of 5 MB, which leaves out the delivered orders, takes the list from 51,796 pages to 13 per call, and the endpoint
from a median of 1.55 s to 3.5 ms. The index alone would not have been safe: with a prepared statement PostgreSQL can settle on a plan that
ignores it. The app therefore never prepares this statement.

- **Measured:** 2026-12-17, PostgreSQL 18.7 on `db.t4g.micro` (2 processors, 1 GB memory)
- **Endpoint:** `GET /orders?status=...`, the list of orders to work on, oldest first
- **Workload:** load test button ([ADR-0011](../adr/0011-load-tests-from-the-pipeline.md)), profile `read-heavy`, only `orders_by_status`,
  0.2 requests per second for 10 minutes after 1 minute of warm-up, seed 1. It asks for all statuses except `delivered`
- **Data:** 5,012,912 orders; table 404 MB

## 1. The query
```sql
select id, customer_id, status, total, created_at
from shop.orders
where status = $1
order by created_at, id
limit $2
```

## 2. Baseline

**How the orders are spread over the statuses:**

| Status | Orders | Share |
|---|---|---|
| `delivered` | 4,900,679 | 97.76 % |
| `cancelled` | 49,695 | 0.99 % |
| `returned` | 19,784 | 0.40 % |
| `pending` | 17,918 | 0.36 % |
| `shipped` | 14,820 | 0.30 % |
| `paid` | 10,016 | 0.20 % |

**The plan** for `pending`. `shipped` and `returned` have the same scan:
```text
Limit (actual time=2379.590..4322.151 rows=20.00 loops=1)
  Buffers: shared hit=21341 read=30400
  ->  Sort (actual time=2377.935..4317.063 rows=20.00 loops=1)
        Sort Key: created_at, id
        Sort Method: top-N heapsort  Memory: 26kB
        ->  Gather (actual time=1922.413..4288.720 rows=17918.00 loops=1)
              Workers Launched: 2
              ->  Parallel Seq Scan on orders (cost=0.00..77846.62 rows=1602 width=39) (actual time=1873.579..1964.207 rows=5972.67 loops=3)
                    Filter: (status = 'pending'::text)
                    Rows Removed by Filter: 1664998
Execution Time: 4540.429 ms
```

**The load test:** 120 requests, none failed, median 1.55 s, 95th percentile 6.1 s, slowest 10.8 s. `pg_stat_statements`: 51,796 pages per call, 66 % of
them from disk, 2.04 s on average. The processors waited for the disk up to 59 % of the time (before the run: below 1 %), and `app-slow` fired.

## 3. Diagnosis

| Finding | Where it shows |
|---|---|
| Every call reads the whole table to show 20 orders | `Parallel Seq Scan`; 51,796 pages |
| Then it sorts all orders of the status to find the oldest | `Sort`, 17,918 rows for 20 |
| The estimate is too low, but not the cause | The planner expects 3,844 pending orders and finds 17,918: its statistics are older than most of them. It has no other way to the rows |
| The column has only six values, and one of them has nearly all rows | An index on it helps for five values and never for the sixth |

## 4. Options
Two were built on the real data with `create index concurrently`, measured, and dropped again. Pages to show 20 orders:

| Index on `orders (status, created_at, id)` | Size | Pending / paid / shipped | Cancelled / returned | Delivered |
|---|---|---|---|---|
| None | – | 51,796 | 51,796 | 51,796 |
| a: `where status in ('pending', 'paid', 'shipped')` | 1.7 MB | 13 / 10 / 6 | Whole table | Whole table |
| **b: `where status <> 'delivered'`** | **5 MB** | **13 / 10 / 6** | **15 / 20** | Whole table |
| c: all orders (not built) | About 220 MB (calculated) | Expected like b | Expected like b | Expected like b |

- **Why three columns:** the index delivers the orders of a status already sorted, so PostgreSQL stops after 20. An index on `status` alone would find
  17,918 pending orders and read each of them before it could sort.
- **b instead of a:** 3.4 MB more for two more statuses.
- **b instead of c:** c only adds the list of delivered orders, oldest first, which no page shows. For that, it would hold 4.9 million
  entries more, and every new version of a delivered order would be written into it.

**The catch of a partial index.** PostgreSQL may only use it if the query surely needs no row that it lacks. With `status = 'pending'` that is certain. With
`status = $1` it is not: `$1` could be `delivered`. A prepared statement can meet both cases:

| First calls on a connection | Then a list of pending orders |
|---|---|
| 6 x `pending` | Uses the index: PostgreSQL goes on planning for each value |
| 6 x `delivered` | Reads the whole table: PostgreSQL has settled on one plan for all values |

For the first five calls it plans for the value at hand. From the sixth on it compares: if one plan for all values doesn't look more expensive than the
average so far, it keeps that one. The lists of delivered orders are expensive, so after them the general plan looks like a bargain, and the connection keeps it.
The app keeps a connection for up to an hour, so the shop would be slow now and then, on some connections only.

| Way out | Effect | |
|---|---|---|
| **The app never prepares this statement** | Planned for its value each time, about 0.1 ms | **Chosen** |
| `plan_cache_mode = force_custom_plan` for the app | The same for all its statements, also where one plan is fine | Wider than needed |
| Index c | Any plan can use it | 220 MB |
| `and status <> 'delivered'` in the query | Any plan can use the index | The list could never show delivered orders |

## 5. Change applied
Option b, as migration [`0010`](../../db/migrations/0010_orders_by_status_index.sql):
```sql
create index concurrently orders_status_created_at_id_idx on shop.orders (status, created_at, id) where status <> 'delivered';
```
And in the app ([`sql.py`](../../app/shop/sql.py)): this statement has `prepare=False`.

The migration built the index in 10.6 s, with the background traffic paused; no request failed.

## 6. After
Same requests, same seed.

| Metric | Before | After |
|---|---|---|
| Requests, failed | 120, 0 % | 121, 0 % |
| **Pages per call** | **51,796** | **13.3**, none from disk |
| Mean time of the statement | 2,038 ms | 0.32 ms |
| Median of the request | 1,547 ms | 3.5 ms |
| 95th percentile | 6.1 s | 5.5 ms |
| Slowest | 10.8 s | 22 ms |
| Processors waiting for disk | 12 to 59 % | 0.4 to 2.1 % |
| Read from disk | 44 to 79 MB/s | Below 0.1 MB/s, at most 1.2 |
| Alerts | `app-slow` | None |

**The plan** for `pending`:
```text
Limit (actual time=1.638..1.671 rows=20.00 loops=1)
  Buffers: shared hit=13
  ->  Index Scan using orders_status_created_at_id_idx on orders (cost=0.42..7147.72 rows=3843 width=39) (actual time=1.637..1.667 rows=20.00 loops=1)
        Index Cond: (status = 'pending'::text)
        Buffers: shared hit=13
Execution Time: 1.728 ms
```
No `Sort` any more: the index delivers the orders oldest first, and the scan stops after 20.

## 7. Trade-offs and conclusion
- **Storage:** 5 MB for a table of 404 MB. It grows with the open, cancelled and returned orders, not with the sales.
- **Changing a status costs more:** the new version of the order gets an entry in the two other indexes of the table, and in this one unless it is delivered.
  With `status` in an index, PostgreSQL can't save these entries any more, not even if the new version fits on the same page.
- **The list of delivered orders still reads the whole table.** No page and no load test profile asks for it. The endpoint allows it.
- **Two tests keep it together** ([`test_indexes.py`](../../app/tests/integration/test_indexes.py)): the statement uses the index, and it still does so on a connection
  that has listed delivered orders 15 times. The second fails when the statement may be prepared.
- **Lesson for measuring:** three plans without an index, one after the other right after the load test, made 33 requests of the background
  traffic fail. On this server a plan with `analyze` that reads a whole table is a load test of its own.
- **When b would no longer be right:** if delivered orders had to be listed too, or if most orders stayed open.

## 8. SQL used

**Orders per status.** It reads the whole table once.
```sql
select status, count(*) as orders, round(100.0 * count(*) / sum(count(*)) over (), 3) as percent
from shop.orders
group by status
order by 2 desc;
```

**What the planner knows about them:** the most common values and their shares.
```sql
select n_distinct, most_common_vals, most_common_freqs
from pg_stats
where schemaname = 'shop' and tablename = 'orders' and attname = 'status';
```

**The trap, without reading the table.** `explain execute` counts as a call, but doesn't run the statement. The last `explain` shows a `Seq Scan`;
`pg_prepared_statements` counts the plans for one value and for all values.
```sql
prepare by_status(text, bigint) as
  select id, customer_id, status, total, created_at from shop.orders where status = $1 order by created_at, id limit $2;
explain execute by_status('delivered', 20);  -- six times
explain execute by_status('pending', 20);
select generic_plans, custom_plans from pg_prepared_statements where name = 'by_status';
```
