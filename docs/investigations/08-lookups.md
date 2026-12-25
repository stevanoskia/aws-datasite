# INV-08: A product's newest reviews, and a customer by email address

**Result:** two indexes of 49 MB together take these requests from 18,536 pages to 11.5 (a product's reviews) and from 5,637 to 3.7 (a
customer by email). Alone, their medians fall from 110 to 12 ms and from 173 to 3 ms. With the whole read-heavy traffic the shop still can't keep up:
since 15 December the failed requests went from 86 to 57 %, and what is left is mostly the report of top products. Once that report was calculated ahead,
every morning, no request failed any more (section 7).

- **Measured:** 2026-12-22, PostgreSQL 18.7 on `db.t4g.micro` (2 processors, 1 GB memory); the options on a copy of the data in the pipeline
- **Endpoints:** `GET /products/{id}` (shows a product with its 10 newest reviews) and `GET /customers?email=` (finds a customer)
- **Workload:** load test button ([ADR-0011](../adr/0011-load-tests-from-the-pipeline.md)), profile `read-heavy`, seed 1, 1 minute of warm-up: one endpoint at
  a time with 0.2 requests per second for 10 minutes, then the whole profile with 5 per second for 5 minutes
- **Data:** 1.0 million reviews, 145 MB; 500,000 customers, 43 MB

## 1. The queries
```sql
-- the newest reviews of a product
select id, customer_id, rating, title, body, created_at
from shop.reviews
where product_id = $1
order by created_at desc, id desc
limit $2

-- a customer by email address, however it is written
select id, email, full_name, country, is_business, created_at, last_login_at
from shop.customers
where lower(email) = lower($1)
order by id
```
One in ten addresses is stored with capitals, so the app compares both sides in small letters.

## 2. Baseline

| One endpoint alone | Product with its reviews | Customer by email |
|---|---|---|
| Requests, failed | 121, 0 % | 120, 0 % |
| Median | 110 ms | 173 ms |
| 95th percentile | 502 ms | 307 ms |
| Slowest | 837 ms | 396 ms |
| Pages per call (Performance Insights) | 18,536 | 5,637 |
| Mean time of the statement | 128 to 161 ms | 184 to 198 ms |

**Alone, neither of them looks bad.** Both tables fit into the database's memory. In the first two minutes 61 % of the pages of the reviews came from
disk and a call took about 0.5 s, long enough for the alert `app-slow`; at the end nearly everything came from memory.

**Together with the other requests they are slow.** In the load tests with the whole profile (5 requests per second, 4 to 15 December) the same statements took
4.6 to 7.3 s (medians, of the calls that took more than 0.5 s) and up to 26 s, because every statement that reads a whole table pushes the others' pages out of memory.
So the number to judge by is the pages per call, not the time of an endpoint that runs alone.

## 3. Diagnosis

| Finding | Where it shows |
|---|---|
| Every call reads the whole table | `Parallel Seq Scan` on both; 18,536 and 5,637 pages per call, always the same |
| For the reviews, 10 rows of 1 million are wanted | `Rows Removed by Filter`; an average product has 10 reviews, the most popular one 21,246 |
| The customers have no index that fits, and an index on `email` wouldn't fit either | The condition is on `lower(email)`, a calculated value. An index on `email` was built on the copy: not used, 5,637 pages |
| The planner doesn't know how many customers have an address | It expects 2,500 rows, its guess for a calculated value, and finds one |

## 4. Options
Built one after the other on generated data in the pipeline ([script](../../db/investigations/08-lookups.sh)): the same rows, in the same order, in the same version
of PostgreSQL. Pages and sizes carry over to the server, times don't. "As the traffic asks" is the average and the highest of 100 requests
that choose products and customers like the load test.

**The reviews of a product:**

| Index on `reviews` | Size | Pages, average | Pages, highest | WAL per new review |
|---|---|---|---|---|
| None | – | 18,259 | 18,263 | 204 bytes |
| `(product_id)` | 9 MB | 308 | 12,892 | 268 bytes |
| **`(product_id, created_at)`** | **30 MB** | **12** | **25** | **276 bytes** |
| `(product_id, created_at, id)` | 39 MB | 11 | 16 | 288 bytes |
| The last one `include (customer_id, rating, title, body)` | 143 MB | 13 | 17 | 343 bytes |

- **`(product_id)`** is small, and good for most products. But for the most popular one it reads all 21,246 reviews to find the newest 10, and popular
  products are the ones that are asked for.
- **`(product_id, created_at)`** gives the reviews in the right order, so the scan stops after 11 rows. The query also sorts by `id`, for two reviews
  of the same moment; PostgreSQL sorts such a group itself (`Incremental Sort`).
- **With `id`** that last sort disappears. It saves less than one page and takes 9 MB more.
- **With the whole review** the table would not be needed at all. It saves nothing here, takes as much space as the table, and it would break the
  shop: an index entry may have 2,704 bytes, a review 5,000 characters. PostgreSQL refused to store such a review (`index row size 5056 exceeds btree
  version 4 maximum 2704`).

Every index adds 3 pages to a new review. The shop gets about 750 a day. After 15,000 more reviews the first index had grown by 16 kB, and the next two
showed the same size in MB as before: the pages of a new index are filled to 90 %, and new reviews spread over all of them.

**A customer by email:**

| Index on `customers` | Size | Pages, average | Rows expected before `ANALYZE` | Stops a second account |
|---|---|---|---|---|
| None | – | 5,637 | 2,500 | No |
| `(email)` | 19 MB | 5,637, not used | 2,500 | No |
| `(lower(email))` | 19 MB | 3.6 | 2,500 | No |
| **`(lower(email))`, unique** | **19 MB** | **3.6** | **1** | **Yes** |
| Hash `(lower(email))` | 16 MB | 1.9 | 2,500 | No |

- **Unique** costs the same as the plain index and does two things more. Nobody can have a second account whose address differs only in capitals. And
  PostgreSQL knows without any statistics that there is at most one row; the others need an `ANALYZE` first, because a new index on a calculated value
  starts without statistics.
- **Hash** saves two pages of memory per call, and can't be unique.

Not looked at further: storing the addresses in small letters. It would change what customers see as their own address, and an ordinary index would
be no smaller.

## 5. Change applied
Migrations [`0017`](../../db/migrations/0017_product_reviews_index.sql) and [`0018`](../../db/migrations/0018_customer_email_index.sql):
```sql
create index concurrently reviews_product_id_created_at_idx on shop.reviews (product_id, created_at);
create unique index concurrently customers_lower_email_idx on shop.customers (lower(email));
```
The builds took 8.1 s and 4.4 s, with the background traffic paused ([ADR-0008](../adr/0008-deployment.md)). No request failed.

If the table had held two accounts with the same address, the second migration would have stopped with that address, before the new version was started.

## 6. After

**One endpoint alone,** the same requests in the same order:

| | Product, before | Product, after | Customer, before | Customer, after |
|---|---|---|---|---|
| Requests, failed | 121, 0 % | 121, 0 % | 120, 0 % | 121, 0 % |
| Median | 110 ms | **12 ms** | 173 ms | **3 ms** |
| 95th percentile | 502 ms | **21 ms** | 307 ms | **5 ms** |
| Slowest | 837 ms | 42 ms | 396 ms | 11 ms |
| **Pages per call** | **18,536** | **11.5** | **5,637** | **3.7** |

The pages after the change are from `pg_stat_statements`, during the test with the whole profile (119 and 38 calls). They match the copy.

**The plans,** from the copy, for the most popular product and for one address (left out here):
```text
Limit (actual time=0.089..0.090 rows=10.00 loops=1)
  ->  Incremental Sort (actual time=0.088..0.088 rows=10.00 loops=1)
        Sort Key: created_at DESC, id DESC
        Presorted Key: created_at
        ->  Index Scan Backward using trial_idx on reviews (cost=0.42..55304.87 rows=21832 width=108) (actual time=0.036..0.046 rows=11.00 loops=1)
              Index Cond: (product_id = 1)

Sort (actual time=0.064..0.064 rows=1.00 loops=1)
  Sort Key: id
  ->  Index Scan using trial_idx on customers (cost=0.42..8.44 rows=1 width=60) (actual time=0.042..0.042 rows=1.00 loops=1)
        Index Cond: (lower(email) = '…'::text)
```

**The whole read-heavy profile,** 5 requests per second for 5 minutes, the same requests as a week earlier. Between the two runs lie all seven indexes and
the new statement for the top products, not only the two indexes of this page:

| | 2026-12-15 | 2026-12-22 |
|---|---|---|
| Requests | 1,481 | 1,480 |
| **Failed** | **86 %** | **57 %** |
| 95th percentile | 11.6 s | 5.0 s |
| Slowest | 30.0 s | 35.2 s |
| Read from disk | 58 to 128 MB/s | 6 to 19 MB/s |
| Database time spent waiting for reads from tables and indexes | 72 % | 25 % |
| Database time of these two statements | 15 % | Less than 4 % |
| Processors waiting | 50 to 65 % | 51 to 69 % |
| Swapping in, highest minute | 2.9 MB/s | 5.0 MB/s |

**What still fails, and why.** 835 of the 848 failures were requests that waited 5 s for one of the app's 4 connections and got none, cheap
requests as well as expensive ones. In the warm-up before, the app also could not open new connections for 26 s.

- **The report of top products takes 45 % of the database's time,** with 2 % of the requests. 13 of its calls were cancelled after 30 s, 4 finished,
  after 11.5 s on average (warm-up included). Each one holds a connection that long. The event counts follow with about 17 %.
- **The server runs out of memory.** It swaps up to 5 MB/s in and out, so even a request that reads 4 pages has to wait. The report alone
  causes up to 3.9 MB/s ([INV-05](05-top-products.md)), so it is the likely cause here too. That is not proven: no run without it was made.

## 7. Trade-offs and limits
- **49 MB more** in the database, and 3 more pages for every new review. Customers are only read: nothing in the app adds or changes one.
- **A sign-up page would have to handle a refused address.** The database now answers with error 23505; the app has no such page yet.
- **The reviews are found by product only.** Showing all reviews of a customer would still read the whole table.
- **No index helps the rest of the read-heavy traffic.** Two ways were tried together afterwards, in the app ([ADR-0007](../adr/0007-application.md)): the
  answer of a report is kept for 5 minutes, and each report is calculated only once at a time. The same test on 2026-12-24:

  | | 2026-12-22 | 2026-12-24, reports kept |
  |---|---|---|
  | Requests | 1,480 | 1,479 |
  | **Failed** | **57 %** | **61 %** |
  | 95th percentile | 5.0 s | 9.0 s |
  | Event counts, failed | 66 % | **2 %** |
  | Top products, failed | 88 % | 73 % |
  | Database time of the top products, warm-up included | 45 % | 56 % |
  | Swapping in, highest minute | 5.0 MB/s | 5.6 MB/s |

  It removed the event counts from the load, but not the top products. A month or a quarter needs more than 30 s under this load, is cancelled, and leaves
  nothing to keep, so the next request starts it again. Although only one ran at a time, the other requests failed as often as before. Each column
  is one run, so the 4 points between them say only that nothing improved.
- **What helped was not to calculate the report under load at all.** A daily upkeep stores its answers for the usual periods
  ([ADR-0005](../adr/0005-database.md#daily-upkeep)). The same test on 2026-12-25, a few minutes after the first upkeep:

  | | 2026-12-24, reports kept | 2026-12-25, finished lists |
  |---|---|---|
  | Requests | 1,479 | 1,501 |
  | **Failed** | **61 %** | **0** |
  | Median | 5.0 s | 5 ms |
  | 95th percentile | 9.0 s | 18 ms |
  | Slowest | 44.1 s | 0.45 s |
  | Top products, failed | 73 % | 0, slowest 13 ms |
  | Processors waiting, highest minute | 76 % | 6 % |
  | Read from disk, highest minute | 27 MB/s | 1.4 MB/s |
  | Swapping in, highest minute | 5.6 MB/s | 0.4 MB/s |

  So one report, 2 % of the requests, was what made all the others fail, and very likely also what caused most of the swapping: every change between the two runs
  belongs to the upkeep. Again each column is one run, but the difference is far larger than between any two runs before.
- **The load test asks only for periods that have a finished list.** For any other period the report still calculates, up to 0.4 GB, and one such request
  can slow the shop down for some seconds ([ADR-0007](../adr/0007-application.md)).

## 8. How it is protected
| Test | Notices |
|---|---|
| [Tables](../../db/tests/schema.sql) | Another index than these two; a second account with the same address in other capitals that is accepted; a review of 5,000 characters that is refused |
| [Statements and their indexes](../../app/tests/integration/test_indexes.py) | A statement that no longer uses its index; reviews that are all read and sorted, although only the newest are wanted |
| Deliberate mistakes ([database](../../db/tests/break_it.py), [app](../../app/tests/break_it.py)) | 82 of 82 and 120 of 120 caught, 9 of them about these two indexes |
