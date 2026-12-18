# INV-04: The event counts of a week

**Result:** a BRIN index of 72 kB takes the week report from 188,507 pages to 2,640 per call, and the endpoint from a median of 10.6 s to
240 ms. A B-tree on the same column took 323 MB and read more pages for a week. The BRIN index fits because events are written in time order
and never changed. It summarizes new rows itself (`autosummarize`), because autovacuum never visits this table.

- **Measured:** 2026-12-18, PostgreSQL 18.7 on `db.t4g.micro` (2 processors, 1 GB memory)
- **Endpoint:** `GET /reports/events?start=...&end=...`, events per type and the sessions behind them, for one week
- **Workload:** load test button ([ADR-0011](../adr/0011-load-tests-from-the-pipeline.md)), profile `read-heavy`, only `event_counts`,
  0.05 requests per second for 10 minutes after 1 minute of warm-up, seed 1. It always asks for 2026-10-25 to 2026-11-01
- **Data:** about 15.06 million events; table 1,465 MB. The week holds about 180,000 of them, 1.2 %

## 1. The query
```sql
select event_type, count(*) as events, count(distinct session_id) as sessions
from shop.events
where created_at >= $1 and created_at < $2
group by event_type
order by event_type
```

## 2. Baseline

**The plan**, as the database logged it during the load test (`auto_explain`, without row counts):
```text
GroupAggregate  (cost=289034.17..308957.87 rows=5 width=21)
  Group Key: event_type
  ->  Gather Merge  (cost=289034.17..307752.43 rows=160718 width=21)
        Workers Planned: 2
        ->  Sort  (cost=288034.15..288201.57 rows=66966 width=21)
              Sort Key: event_type, session_id
              ->  Parallel Seq Scan on events  (cost=0.00..282666.44 rows=66966 width=21)
                    Filter: ((created_at >= '2026-10-25 00:00:00+00'::timestamp with time zone) AND (created_at < '2026-11-01 00:00:00+00'::timestamp with time zone))
```

**The load test:** 31 requests, none failed, median 10.6 s, 95th percentile 11.3 s, slowest 12.2 s. Performance Insights: 188,507 pages per
call, 96 % of them from disk, 10.7 s on average, 312 temporary pages written per call. While it ran, the processors waited for the disk 34 to 39 %
of the time (before: below 1 %), the disk read 74 to 92 MB/s, and `app-slow` fired. In earlier load tests that mixed all endpoints, this
statement took a median of 21 to 23 s.

## 3. Diagnosis

| Finding | Where it shows |
|---|---|
| Every call reads the whole table to count 1.2 % of its rows | `Parallel Seq Scan`; 188,507 pages |
| The table doesn't fit into memory, so each call reads it from disk again | 1,465 MB on a server with 1 GB; 181,240 of the 188,507 pages from disk |
| The rows of a week lie next to each other | Events are written in time order and never changed: the correlation of `created_at` with the order on disk is 1.0 |
| The rest of the time is a sort | `count(distinct session_id)` sorts the week's rows, and the sort spills to disk: about 300 temporary pages |
| Autovacuum never visits the table | It starts after 20 % new rows, 3 million here. The traffic adds a few thousand events a day, and the statistics are reset at every evening stop ([ADR-0005](../adr/0005-database.md)) |

## 4. Options
The options were built on a copy, not on the shop's database. The generator makes the same events from the same seed, so the copy in the `db` workflow
holds the same 15 million events, plus 70,000 that stand in for the traffic. It runs the same PostgreSQL image, with the planner settings of the
server. The copy has 188,088 pages; the server read 188,507 per call. The trial is [`04-event-counts.sh`](../../db/investigations/04-event-counts.sh).

Pages per call:

| Index on `events (created_at)` | Size | 1 day | **7 days** | 30 days | 90 days | 1 day of traffic |
|---|---|---|---|---|---|---|
| None | – | 188,178 | 188,178 | 188,178 | 188,178 | 188,178 |
| **BRIN, 128 pages per range** | **72 kB** | 534 | **2,518** | 9,814 | 28,630 | 78 |
| BRIN, 32 pages per range | 216 kB | 398 | 2,382 | 9,710 | 28,558 | 102 |
| B-tree | 323 MB | 415 | 2,818 | 12,005 | 35,634 | 51 |

- **How a BRIN index works:** it keeps only the lowest and highest time of each range of pages. A query reads every range that may hold
  rows of its window, and checks each row again. For a week that is 16 pages of the index and about 2,500 pages of the table.
- **BRIN instead of B-tree:** the B-tree reads fewer pages only for one day. From a week up it reads more, because it reads its own pages too:
  one entry for each of the 15 million rows. It is about 4,600 times larger, bigger than the database's whole cache (about 179 MB), and every new
  event writes an entry into it.
- **128 instead of 32 pages per range:** 32 reads 5 % fewer pages for a week, with an index three times larger. Both are tiny. 128 is the default.
- **One plan for all values:** with a prepared statement the BRIN index is used as well (2,518 pages). INV-03's trap doesn't apply here.
- **Writing:** one insert, rolled back, wrote 231 bytes of WAL for the B-tree and 6,715 for BRIN. The BRIN insert was the first change of its page
  since the last checkpoint and carried a copy of the whole page: one insert is not a fair comparison.

**What a BRIN index doesn't see.** It summarizes the ranges that exist when it is built. A range filled later stays unsummarized, and every
query reads it in full. In the trial, 45,000 events added after the build (about 10 days of traffic) cost every query 349 pages more, until
`brin_summarize_new_values` summarized them. Three ways keep the index summarized:

| Way | |
|---|---|
| `VACUUM` summarizes new ranges | Autovacuum never comes (section 3) |
| A job that calls `brin_summarize_new_values` | One more scheduled part |
| **`autosummarize = on`**: when an insert starts a new range, autovacuum gets a work item to summarize the one before | **Chosen** |

Proven in the trial: right after 45,000 more events a week read 3,156 pages, 5 s later 2,772 again (autovacuum woke every 5 s in the trial).

## 5. Change applied
BRIN with 128 pages per range and `autosummarize`, as migration [`0011`](../../db/migrations/0011_events_created_at_index.sql):
```sql
create index concurrently events_created_at_idx on shop.events using brin (created_at) with (pages_per_range = 128, autosummarize = on);
```
The migration built the index in 21.9 s, with the background traffic paused; no request failed. (In the trial: 5.1 s.)

## 6. After
Same requests, same seed.

| Metric | Before | After |
|---|---|---|
| Requests, failed | 31, 0 % | 31, 0 % |
| **Pages per call** | **188,507**, 96 % from disk | **2,640**, none from disk |
| Mean time of the statement | 10,697 ms | 276 ms |
| Median of the request | 10,603 ms | 240 ms |
| 95th percentile | 11.3 s | 300 ms |
| Slowest | 12.2 s | 717 ms (one of the first two calls) |
| Temporary pages written per call | 312 | 347 |
| Processors waiting for disk | 34 to 39 % | 0.2 to 1.4 % |
| Read from disk | 74 to 92 MB/s | At most 1.1 MB/s |
| CPU credits during the run | 10.5 → 9.9 | 17.7 → 18.9 |
| Alerts | `app-slow` | None |

**The plan** of one of the first two calls, logged by the database:
```text
GroupAggregate  (cost=263865.49..283767.49 rows=5 width=21)
  Group Key: event_type
  ->  Gather Merge  (cost=263865.49..282563.37 rows=160543 width=21)
        Workers Planned: 2
        ->  Sort  (cost=262865.47..263032.70 rows=66893 width=21)
              Sort Key: event_type, session_id
              ->  Parallel Bitmap Heap Scan on events  (cost=73.65..257504.14 rows=66893 width=21)
                    Recheck Cond: ((created_at >= '2026-10-25 00:00:00+00'::timestamp with time zone) AND (created_at < '2026-11-01 00:00:00+00'::timestamp with time zone))
                    ->  Bitmap Index Scan on events_created_at_idx  (cost=0.00..33.51 rows=163623 width=0)
                          Index Cond: ((created_at >= '2026-10-25 00:00:00+00'::timestamp with time zone) AND (created_at < '2026-11-01 00:00:00+00'::timestamp with time zone))
```
The later calls took less than the 500 ms from which the database logs a statement.

## 7. Trade-offs and conclusion
- **Storage:** 72 kB. It grows by one entry for each 128 pages (1 MB) of events.
- **It depends on the order of the rows.** Events are only inserted, never changed, and they arrive in time order. Changed or late rows would widen
  the ranges, and the index would read more: a BRIN index on `payments` was spoiled by 62 changed rows ([INV-02](02-order-payments.md)).
  A bulk load of old events would do the same.
- **Unsummarized ranges can stay.** A work item of `autosummarize` lives in memory: it is lost when the server stops before autovacuum takes
  it, as at the evening stop, or when the queue is full. That range then stays unsummarized, and each query reads its 128 pages in full, until a
  `VACUUM` or `brin_summarize_new_values` summarizes it.
- **Long windows cost more.** 90 days read 28,630 pages, 15 % of the table. The cost grows with the window, not with the table.
- **What's left in the time is the sort.** `count(distinct session_id)` writes about 350 temporary pages per call (`work_mem` 4 MB). On the copy,
  with everything in memory, the call took 100 ms; on the server 276 ms.
- **Tests keep it together:** the statement must use the index ([`test_indexes.py`](../../app/tests/integration/test_indexes.py)), and the schema test lists
  the index with `autosummarize` ([`schema.sql`](../../db/tests/schema.sql)). A B-tree or `autosummarize = off` fails it.
- **Measured without touching the shop's database:** the pages per call came from Performance Insights, and the options from the copy. On the real
  database, the index trials of INV-01 and INV-02 made 38 and 14 shop requests fail, and the plans of INV-03 33.
- **When this choice would no longer be right:** if events were changed or loaded out of order, or if reports asked for whole months or years.

## 8. SQL used

**Pages per call, without a connection to the database:** Performance Insights keeps the statistics of each statement for 7 days. The
resource ID comes from `aws rds describe-db-instances`.
```bash
aws pi describe-dimension-keys --service-type RDS --identifier <resource id> \
  --start-time 2026-12-18T10:31:00Z --end-time 2026-12-18T10:43:00Z \
  --metric db.load.avg --group-by '{"Group":"db.sql_tokenized","Limit":25}' \
  --additional-metrics db.sql_tokenized.stats.shared_blks_hit_per_call.avg db.sql_tokenized.stats.shared_blks_read_per_call.avg \
    db.sql_tokenized.stats.avg_latency_per_call.avg db.sql_tokenized.stats.temp_blks_written_per_call.avg \
  --output json
```
It lists only statements that its sampling caught at work: a cheap statement may be missing.

**How well the table is ordered by time,** on the copy:
```sql
select correlation from pg_stats where schemaname = 'shop' and tablename = 'events' and attname = 'created_at';
```

**Pages of one window** (the trial does this for each index and each window):
```sql
prepare counts(timestamptz, timestamptz) as
  select event_type, count(*) as events, count(distinct session_id) as sessions
  from shop.events where created_at >= $1 and created_at < $2 group by event_type order by event_type;
explain (analyze, buffers, settings) execute counts('2026-10-25', '2026-11-01');
```

**Summarize the ranges that are still open**, by hand. It returns how many it summarized:
```sql
select brin_summarize_new_values('shop.events_created_at_idx');
```
