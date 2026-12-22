# INV-07: Cleaning up behind the orders that move on

**Result:** the list of the oldest open orders read more pages every day, because nothing removed the dead entries at the start of its index.
Autovacuum now cleans `orders` after 2,000 dead rows instead of about 500,000. On a copy, a list then stays at 20 to 25 pages; without it, it
went from 24 to 198 in ten days, and lists and cleanups together read half as many pages as the lists alone did before. On the server a list read 18 pages
the next morning, after 32 the day before.

- **Measured:** 2026-12-21, PostgreSQL 18.7
- **Query:** the 20 oldest orders of a status ([INV-03](03-orders-by-status.md)). The background traffic asks for it before it moves orders on, about 1,800
  times a day
- **On a copy:** the generator's 5 million orders, plus 14,000 that stand in for the traffic since. Ten working days of traffic were played: a list, then 5 of
  its orders move on; 9,000 changed and 1,020 new orders a day. The trial is [`07-cleanup.sh`](../../db/investigations/07-cleanup.sh), run by the `db`
  workflow. Pages carry over to the server; times don't

## 1. What wears
PostgreSQL doesn't overwrite a row. A changed order is written again elsewhere, and the old version stays behind as a dead row, with an entry in every
index. The list starts at the oldest order of its status, and those are the orders that have just moved on. So it reads past their entries first.

| | On the server | On the copy |
|---|---|---|
| Pages per list, index just built | 13.3 | 10 |
| After about a day and a half of traffic (13,000 changes) | 31.7 | 24 on the first day, 41 on the second |
| With the limit | 18.3 the next morning; 17.9 in 9 minutes after that | 20 to 25 |

## 2. Why nothing cleaned it

| Finding | Where it shows |
|---|---|
| Autovacuum comes when a tenth of the table is dead: 501,508 rows of `orders` | RDS's setting `autovacuum_vacuum_scale_factor` = 0.1 |
| The traffic leaves up to 9,000 dead rows a day | One for each changed status |
| The counter starts again every evening | The stop of the database resets its statistics ([ADR-0005](../adr/0005-database.md)), so the days are not added up |

So autovacuum would never have come, and the index would have gone on wearing without a limit.

## 3. Options

| Option | |
|---|---|
| **A limit of its own for `orders`** | **Chosen.** One setting; autovacuum comes by itself, and tries again if it was interrupted |
| A scheduled job with a daily `VACUUM` | A script, a schedule, a role and a check for one statement. Its advantage: it runs at a fixed time and never during a load test |
| Rebuilding the index regularly (`REINDEX`) | Reads the whole table each time. A list then reads only 1 or 2 pages less than after a `VACUUM` ([INV-06](06-index-review.md)) |

Four settings on the copy. The first table is the mean pages of a list, day by day:

| Day | RDS's setting | **After 2,000 dead rows** | After 2,000, indexes always too | After 6,000 (once a day), indexes always too |
|---|---|---|---|---|
| 1 | 23.8 | **20.9** | 18.3 | 20.9 |
| 2 | 40.9 | **19.8** | 18.6 | 24.9 |
| 4 | 73.6 | **20.9** | 16.5 | 23.2 |
| 6 | 106.2 | **20.4** | 13.7 | 21.1 |
| 8 | 150.9 | **23.9** | 16.7 | 25.6 |
| 10 | 198.2 | **20.5** | 15.5 | 24.4 |

What the ten days read in all:

| Pages | RDS's setting | **After 2,000 dead rows** | After 2,000, indexes always too | After 6,000, indexes always too |
|---|---|---|---|---|
| Lists | 1,877,608 | 398,510 | 294,042 | 421,947 |
| Cleanups | none | 39 runs, 524,975 | 39 runs, 1,446,084 | 10 runs, 402,074 |
| **Together** | **1,877,608** | **923,485** | **1,740,126** | **824,021** |

- **PostgreSQL leaves the indexes out of a cleanup** when less than 2 % of the table's pages hold dead rows: "index scan bypassed: 345 pages from
  table (0.74% of total)". The entries then stay. That looked like a reason to force them (`vacuum_index_cleanup = on`), but the pages add up from run to run:
  12 of the 39 runs did clean the indexes, about every third. That is often enough.
- **Forcing the indexes costs more than it saves:** each of those runs reads three indexes from end to end, about 37,000 pages. A list becomes only
  5 pages cheaper.
- **2,000 instead of 6,000:** with 9,000 changes a day, 6,000 reads a little less. But those are the old orders of the generated data being worked off. Without
  them only as many orders move on as new ones come, about 3,000 changes a day, and a limit of 6,000 would never be reached.

The quieter traffic, on the copy, 3,000 changes a day:

| Day | RDS's setting | **After 2,000 dead rows** |
|---|---|---|
| 1 | 18.2 | **18.2** |
| 5 | 41.6 | **23.7** |
| 10 | 67.8 | **24.4** |

Here the ten days read about the same with and without the limit, 260,000 pages: the cleanups cost what the lists saved. After that the limit is ahead,
because without it the index goes on wearing.

## 4. Change applied
Migration [`0016`](../../db/migrations/0016_orders_autovacuum.sql):
```sql
alter table shop.orders set (autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 2000);
```
The column *VACUUM starts at* in the dashboard *Storage and indexes* knew only the server's setting. It now shows a table's own limit first.

On the server, 21 and 22 December (UTC):

| | |
|---|---|
| Setting changed | 21 December 15:30:34 |
| First autovacuum of `orders` | 4 seconds later: 9.4 s, 4.1 s of it in pauses. 2,999 of 51,804 pages of the table and its 4 indexes read, 14,357 old entries removed; the index of the open orders freed 82 of its 729 pages |
| The next morning | Once, after 2,000 changes, at 08:36: less than a second, so not in the log (it shows runs longer than a second) |
| Pages per list, 22 December | 18.3 on average from the morning start to 09:11; 17.9 from 09:12 to 09:21 (17 lists), about 0.5 ms |

**`events` was looked at and left as it is.** A range of its time index stays unfinished only if the server stops in the seconds before
autovacuum takes the work ([INV-04](04-event-counts.md)). A new range starts about every second day.

## 5. Trade-offs and conclusion
- **Nobody will notice it today.** A list takes about 1 ms on the server either way. The setting stops a cost that would have grown every day.
- **The time index of the orders gets less exact.** Changed and new orders are now written into the space that the cleanups free, between older orders. A range
  of pages then covers a longer time, and a report of new orders reads more of them: 2,698 instead of 262 pages of `orders` on the copy, a month 2,698 instead of 2,822. It
  stays at that, because space is freed only where open orders were. The report of top products reads about 29,000 pages in all
  ([INV-05](05-top-products.md)).
- **A cleanup can meet a load test.** With the indexes it reads about 300 MB, up to 7 s on the copy; the first one on the server took 9.4 s. Reads and writes go on meanwhile. The database log
  shows every run longer than a second.
- **Payments don't need it:** 80 % of their changes stay on their page, where no index has to follow, and nothing lists them in order.
- **When this choice would no longer be right:** if the traffic grew much, the limit would be reached many times a day. A share of the table
  or a higher limit then costs less.

## 6. SQL used

**When autovacuum comes to a table, and whether it did:**
```sql
select relname, n_dead_tup, autovacuum_count, last_autovacuum, reloptions
from pg_stat_user_tables join pg_class using (relname) where schemaname = 'shop' order by n_dead_tup desc;
```

**What one cleanup does,** and whether it includes the indexes:
```sql
vacuum (verbose) shop.orders;
```

**Pages of one list:**
```sql
explain (analyze, buffers) select id, customer_id, status, total, created_at
from shop.orders where status = 'pending' order by created_at, id limit 20;
```
