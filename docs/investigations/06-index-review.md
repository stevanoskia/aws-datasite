# INV-06: Is every index worth its cost?

**Result:** three large indexes are read by no statement of the app: the primary keys of `events`, `payments` and `reviews`. The key of
`events` was removed: it took 323 MB, a quarter of all index space, and every new event had to be written into it. The other two stay,
because they are smaller and protect rows that matter. The other large indexes are all used, and none is bloated. The index of the open orders wears
as orders move on: a list reads more and more pages until a `VACUUM` cleans it.

- **Measured:** 2026-12-21, PostgreSQL 18.7
- **Question:** which indexes are unused or redundant, what each one adds to a write, and whether they need maintenance
- **Use on the server:** PostgreSQL's own counters since the morning, with the background traffic and one load test, read in the dashboard
  *Storage and indexes* ([ADR-0009](../adr/0009-metrics-prometheus-grafana.md))
- **Cost and alternatives on a copy:** the generator makes the same rows from the same seed, plus 14,000 orders that stand in for the traffic. The
  trial is [`06-index-review.sh`](../../db/investigations/06-index-review.sh), run by the `db` workflow. Pages, WAL and sizes carry over to the server;
  times don't

## 1. Who reads each index
On the copy, every statement of the app ran once, and the counters showed which indexes it had read.

| Index | Size | Read by | Scans on the server since the morning |
|---|---|---|---|
| `order_items_pkey` | 453 MB | Lines of an order, top products | 72 |
| **`events_pkey`** | **321 MB** | **None** | **0** |
| `orders_customer_id_created_at_idx` | 150 MB | Order history | 0 |
| `payments_order_id_idx` | 107 MB | Payments of an order, change of a payment | 5,198 |
| **`payments_pkey`** | **107 MB** | **None** | **0** |
| `orders_pkey` | 107 MB | Every statement about one order | 11,845 |
| **`reviews_pkey`** | **21 MB** | **None** | **0** |
| `customers_pkey` | 11 MB | A customer, checks of foreign keys | 12,352 |
| `orders_status_created_at_id_idx` | 5.4 MB | Orders by status | 1,039 |
| Keys of the products, the stock and the stored views | 9.4 MB together | Their lookups | 1,032 to 274,550 |
| `events_created_at_idx` (BRIN) | 72 kB | Event counts | 0 |
| `orders_created_at_idx` (BRIN) | 32 kB | Top products | 48 |

- **Zero scans don't prove that an index is useless.** The order history and the event counts are not part of the background traffic, so
  their indexes show 0 here, and without them those endpoints read whole tables ([INV-01](01-order-history.md),
  [INV-04](04-event-counts.md)). The list of statements decides; the counters only confirm it.
- **The planner reads indexes too.** To estimate a join it looks up the highest value of a column in an index, and that counts as a scan.
  Showing one order seemed to read the customer index; it only planned with it. So the trial counts the scans of planning apart.
- **The key of `categories` isn't read either:** the table has 200 rows, so PostgreSQL reads all of it. The key takes 16 kB and stays.
- **No index is redundant:** none has only the first columns of another one on the same table.
- **None is bloated:** their leaf pages are 90 % full, as PostgreSQL builds them; the index of the open orders 83 %.

## 2. What each index adds to a write
The same write with all indexes and without one of them, per row. Pages are visits, in memory or from disk; WAL is what the write adds to
the log, without copies of whole pages.

| Write | Pages, all indexes | WAL bytes | Without | Pages | WAL bytes |
|---|---|---|---|---|---|
| **A new event** | **3.0** | **188** | **`events_pkey`** | **2.0** | **122** |
| | | | `events_created_at_idx` (BRIN) | 3.0 | 188 |
| A new order | 9.1 | 357 | `orders_customer_id_created_at_idx` | 6.1 | 285 |
| | | | `orders_status_created_at_id_idx` | 6.0 | 249 |
| | | | `orders_created_at_idx` (BRIN) | 9.0 | 331 |
| A status change of an order | 15.9 | 404 | `orders_customer_id_created_at_idx` | 12.9 | 329 |
| | | | `orders_status_created_at_id_idx` | 13.0 | 317 |
| A new payment | 6.1 | 246 | `payments_pkey` | 5.0 | 172 |
| | | | `payments_order_id_idx` | 3.1 | 172 |
| A status change of a payment | 12.8 | 319 | `payments_pkey` | 8.1 | 248 |
| | | | `payments_order_id_idx` | 9.9 | 246 |
| A new order line | 4.7 | 163 | `order_items_pkey` | 1.0 | 88 |
| A new review | 3.0 | 164 | `reviews_pkey` | 2.0 | 98 |

- **A B-tree adds 1 to 5 pages and 66 to 108 bytes of WAL to each write, a BRIN index almost nothing.**
- **A status change of an order pays for every index,** also for those whose columns it doesn't touch. The status is in an index, so
  PostgreSQL has to write the new version of the row into all of them.

## 3. Options for the three unused keys

| Option | Saves | Costs | |
|---|---|---|---|
| **Remove the key of `events`** | 321 MB; a third of the pages and of the WAL of each new event | Nothing refuses a number that is used twice | **Chosen** |
| Build it again with full pages (`fillfactor 100`) | 31 MB | Every event is still written into it | Not chosen: most of the cost stays |
| Remove the key of `payments` | 107 MB | A payment could be stored twice, or not be found by its number | Not chosen: payments are money |
| One key on `payments (order_id, id)` instead of its two indexes | 63 MB, and 52 bytes of WAL per payment | A payment could not be found by its number alone | Not chosen: little gain. The payments of an order would be found as before |
| Remove the key of `reviews` | 21 MB | As for the payments | Not chosen: little gain, about 60 new reviews an hour |

**Why `events` can do without a key:** the table is a log. The app only adds events and counts them by time. It never changes, deletes or
shows a single one, and no other table points to it. The number itself stays: the database still gives every event the next one.

Two other ways to save space were tried and not used:
- **`order_items_pkey` with full pages:** 409 instead of 452 MB. The lines are never changed, so it would fit, but it saves 43 MB once, and the
  build would need a second copy of the index for a while.
- **10 % free room in the pages of `payments`** (`fillfactor 90`), so that a changed payment stays in its page and no index has to follow: 35 % of the
  changes stayed on the copy, for a table 40 MB larger. On the server, 80 % of them stay already.

## 4. The index of the open orders wears
It lists the oldest orders of a status first, and the traffic moves exactly those on. Their entries stay in the index until a `VACUUM` removes
them, and every list starts by reading past them. Pages for a list of 20 orders, on the copy:

| After | Pending | Paid | Shipped | Size of the index |
|---|---|---|---|---|
| The index built anew | 13 | 10 | 6 | 5.0 MB |
| 9,000 status changes | 29 | 28 | 28 | 5.3 MB |
| 18,000 | 34 | 53 | 45 | 5.7 MB |
| 27,000 | 49 | 79 | 59 | 6.0 MB |
| 36,000 | 63 | 91 | 78 | 6.3 MB |
| 45,000 | 78 | 108 | 96 | 6.6 MB |
| **A `VACUUM` of `orders`** (less than 1 s) | **6** | **14** | **20** | 6.6 MB |
| A `REINDEX` | 4 | 12 | 19 | 4.4 MB |

- **The server shows the same:** 13.3 pages per list on 2026-12-17, 31.7 on 2026-12-21, after about 12,000 changes. That is still fast, about 1 ms.
- **Autovacuum doesn't come:** it starts at about 500,000 dead rows in `orders`. The traffic leaves about 9,000 a day, and the counters start at zero
  after every evening stop ([ADR-0005](../adr/0005-database.md)).
- **A `VACUUM` is enough** ([INV-07](07-cleanup.md) lets autovacuum do it). A `REINDEX` makes the index smaller, but a list then reads only 1 or 2 pages less.

## 5. Change applied
The key was removed by migration [`0015`](../../db/migrations/0015_events_without_key.sql):
```sql
set local lock_timeout = '10s';
alter table shop.events drop constraint events_pkey;
```
The data generator changed with it. After a load it looked up the highest event number, which now would read the whole table. It uses the
number of generated events instead, and never sets the counter back.

## 6. After
| | Before | After |
|---|---|---|
| Free disk space on the server | 12,766 MB | 13,089 MB |
| Pages per new event, on the copy | 3.0 | 2.0 |
| WAL per new event, on the copy | 188 bytes | 122 bytes |
| Database time of `POST /events` on the server, median | 1.3 ms (2,917 events) | 1.3 ms (63 events) |

- **The migration took less than half a second,** with the background traffic paused. No request failed.
- **New events are not noticeably faster:** their time is mostly the way to the database and the commit. What is saved is disk space, memory
  for other pages, and log.

## 7. Trade-offs and conclusion
- **Nothing refuses an event number that is used twice.** The database numbers the events itself, so that takes a number set by hand or a counter
  set back. The tests load the data twice with new events in between and check that no number comes back.
- **Finding one event by its number reads the whole table.** Only a person would do that; with its time as well, the BRIN index helps.
- **The key would also have been in the way of partitioning `events` by month:** the key of a partitioned table must contain the column it is
  partitioned by.
- **The key can come back without stopping the writes:** the two statements are in the migration's comment.
- **When this choice would no longer be right:** if a table pointed to single events, if the app changed or showed one, or if events were
  imported from outside with their own numbers.
- **The wear of the index of the open orders** was solved separately, with a limit for autovacuum: [INV-07](07-cleanup.md).

## 8. SQL used

**Size and use of every index,** counted since the last reset of the statistics:
```sql
select relname, indexrelname, pg_size_pretty(pg_relation_size(indexrelid)) as size, idx_scan
from pg_stat_user_indexes where schemaname = 'shop' order by idx_scan, pg_relation_size(indexrelid) desc;
```

**How full the leaf pages are** (reads the whole index; needs the extension `pgstattuple`):
```sql
select avg_leaf_density from pgstatindex('shop.orders_pkey');
```

**What an index adds to a write:** the same insert twice, the second time without the index, both taken back:
```sql
begin;
alter table shop.events drop constraint events_pkey;
explain (analyze, buffers, wal) insert into shop.events (event_type, session_id) select 'view', gen_random_uuid() from generate_series(1, 20000);
rollback;
```
This locks the table until the `rollback`, so it belongs on a copy.
