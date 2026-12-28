# ADR-0007: Application

## Context
The application exists to create realistic database activity that can be observed and investigated. It has to show clearly what it asks the
database, behave correctly under parallel requests, and run on a small server.

## Decision
**A Python API with FastAPI and psycopg 3: plain parameterized SQL, no object-relational mapper, one connection pool.**

| Area | Choice | Reason |
|---|---|---|
| SQL | All statements in [one file](../../app/shop/sql.py), values only as parameters | Each statement can be read, copied into `EXPLAIN` and improved on its own |
| Names | Every statement carries its name as a comment behind the first word: `select /* order_history */ …` | It can be recognised in `pg_stat_statements` and in the server log. In front of the statement it would be missing in `pg_stat_statements`: PostgreSQL 18 leaves such a comment out of the text it keeps |
| Connections | Pool of 2 to 4, borrowed only after the input is known to be valid, each one checked before it is lent | The instance has memory for only a few heavy statements at once (see Connection budget); a bad request must not use a connection; a connection closed while it waited is replaced, not used |
| Prepared statements | After 5 executions, adjustable or off; never for a statement that needs a different plan for some values (`orders_by_status`) | Saves parsing and planning. But PostgreSQL may keep one plan for all values, and that plan can't use an index that leaves some of them out ([INV-03](../investigations/03-orders-by-status.md)) |
| Transactions | Reads run without one; writes use one explicitly | Fewer round trips; a failed order leaves nothing behind |
| Locks | Stock is changed in product order; an order's status is changed under a row lock | No deadlocks between orders, nothing sold or given back twice |
| Limits | Statement timeout 30 s, wait for a connection 5 s (none while the database is away), page size at most 100 | One slow statement can't block everything |
| Expensive reports | The best-selling products of the usual periods are calculated once a day; any other answer is used again for 5 minutes, and each report is calculated only once at a time (see Kept reports) | The same periods are asked for again and again, and each calculation holds a connection for seconds |
| Encryption | `sslmode=verify-full` by default | The server's identity is checked, not only the encryption |
| Password | Read from a file for every new connection | A changed password needs no restart |

## Endpoints

| Endpoint | Database work |
|---|---|
| `GET /customers?email=`, `GET /customers/{id}` | Case-insensitive lookup; key lookup |
| `GET /customers/{id}/orders` | Filter, sort, pages by offset |
| `GET /orders?status=` | Filter on a very uneven column |
| `GET /orders/{id}` | Joins, three statements |
| `GET /products`, `GET /products/{id}` | `ILIKE`, JSONB filter, joins, materialized view |
| `GET /reports/top-products` | A finished list for the usual periods, else join and aggregation over the period |
| `GET /reports/daily-sales` | A table of finished sums per day and category |
| `GET /reports/events` | Aggregation over a time range of the largest table |
| `POST /orders`, `PUT /orders/{id}/status` | Transactions over four tables |
| `POST /products/{id}/reviews`, `POST /events` | Single inserts |
| `GET /health`, `GET /metrics` | State of the database connection; Prometheus metrics |

## Pages

Four pages for people, drawn on the server from the same statements as the API ([`service.py`](../../app/shop/service.py)): HTML templates and
one style sheet, no frontend framework. The only JavaScript is one attribute per dropdown that sends the search form when the choice changes;
without it the Search button does the same. The load tests use the API, not the pages.

| Page | Shows | Statements |
|---|---|---|
| `/shop` | Product search by name, color and category (lists of both), 20, 50 or 100 per page | 2 (categories, products) |
| `/shop/products/{id}` | A product, its stock and rating, the newest 10 reviews | 2 |
| `/shop/order` | A form that places a real order (stock, order, line, payment) | 5 |
| `/shop/history` | A customer's orders, newest first, 20 per page | 2 |

**Lists by page:** each list reads one row more than a page, so it knows whether another page follows without counting all rows (a count
would read every matching row again). The page links keep the search, leave out empty values, and show the pages around the current one plus
a box to jump to any page. A form sends its empty boxes as empty values; the pages take them as "no filter". A page address with a wrong
value gets a page that names the value (400); the API keeps its JSON answer (422).

**Each page ends with what it cost:** the number of statements, the time in the database, and the request ID, which is also in the log line.
For a customer with many orders the history shows the cost of a missing index directly.

**Safety:** every value is escaped when the page is drawn, so a product name or review can't run code in the browser. A form sent by another
web page in the same browser is refused (the browser's `Origin` and `Sec-Fetch-Site` headers). After an order the browser is sent to a new
page, so that reloading can't place it twice.

## What can be observed

| Where | What |
|---|---|
| Metrics | Requests and durations per route and status, duration and errors per statement, waiting time for a connection, state of the pool, error answers by kind and route (`shop_errors_total`), failed attempts to open a connection by kind (`shop_db_connect_failures_total`), whether the last attempt worked (`shop_database_up`), answers of the kept reports by source: kept, stored (a finished list), calculated, busy (`shop_report_answers_total`) |
| Log | One JSON line per request: request ID, route, status, duration, number of statements, time in the database, and the error's kind if it failed. A warning per failed request and per failed attempt to connect, with kind, class and SQLSTATE |
| Trace | The steps of every request with their times: the wait for a connection, each statement, begin and commit, drawing the page. Found by the request ID, or from a chart: the durations on `/metrics` name the trace of a request, for a reader that asks for OpenMetrics ([ADR-0015](0015-traces.md)) |
| Response | `X-Request-ID` and `Server-Timing` (time and number of statements); an error answer also names its kind and the request ID. A kept report carries its age in seconds (`Age`) |

Routes are recorded as patterns (`/orders/{order_id}`), never as addresses: each order would otherwise be its own time series. Addresses, query
strings and messages of database errors are not logged, because they can contain personal data or the server's address. The connection pool's
own line for a failed connection holds both; it is replaced by the app's line with the kind.

## Errors

Every error answer has the same form: `{"detail": "...", "error": "<kind>", "request_id": "..."}`. The kind is decided in
[`errors.py`](../../app/shop/errors.py), from the error's SQLSTATE and class; only for a connection that could not be opened is the message
read, because the server sends no SQLSTATE before the login.

| Kind | Answer | When |
|---|---|---|
| `database_unreachable` | 503, retry after 5 s | No connection can be opened: timeout, refused, closed while connecting, or no attempt has ended yet |
| `database_starting` | 503, retry after 5 s | The server is starting, stopping or recovering (57P03) |
| `login_failed` | 503, retry after 5 s | Wrong password, unknown role or database, no access rule (28xxx) |
| `connection_lost` | 503, retry after 1 s | An open connection broke during the request (57P01, 57P02, 08xxx, or no answer at all) |
| `connection_limit_role` | 503, retry after 1 s | `shop_app` has as many connections as its limit allows |
| `connection_limit_server` | 503, retry after 1 s | The server has no free connection slot (53300) |
| `pool_exhausted` | 503, retry after 1 s | No free connection within 5 s while connecting works: every connection is busy |
| `transaction_conflict` | 503, retry after 1 s | Deadlock or serialization failure (40P01, 40001) |
| `database_resources` | 503, retry after 5 s | Disk full, out of memory, a configuration limit (53xxx) |
| `statement_timeout` | 504 | A statement ran longer than 30 s (57014) |
| `report_busy` | 503, retry after 5 s | The same report was being calculated for other requests for more than 10 s |
| `unknown_reference`, `conflict`, `invalid_value` | 404, 409, 422 | A foreign key, another constraint, a value the database refuses (23503, 23xxx, 22xxx) |
| `query_failed` | 500 | The statement doesn't fit the schema (42xxx), such as a column a migration hasn't added |
| `database_error`, `internal_error` | 500 | Any other database error; an error in the app |
| `not_found`, `invalid_request`, `conflict`, ... | 404, 422, 409, ... | The app's own checks, named by their status |

**Waiting in vain for a connection** (`PoolTimeout`) has no cause of its own: the pool opens connections in the background. The pool opens
them through a connection class that records the outcome of each attempt; the wait is named after the last attempt that ended: its failure,
`database_unreachable` if none has ended yet, `pool_exhausted` if it worked. `/health` names the kind when it answers 503, and the deploy's
schema check prints it.

**While the database is away** (the last attempt ended `database_unreachable`, `database_starting` or `login_failed`), a request that finds
no free connection is answered at once with that kind, instead of after the 5 s wait; the answer keeps that kind even if the next attempt
works meanwhile. A free connection is still used: after a password change, the connections opened before it keep working. The pool keeps
trying in the background ([`database.py`](../../app/shop/database.py)):

| Part | How | Reason |
|---|---|---|
| Pause between attempts | Doubles from 1 s, at most 5 s | A database that is back is found within 5 s; uncapped, after up to as long again as it was away |
| Giving up | Never (the library's default stops after 5 minutes) | Requests don't ask the pool while the database is away, so only these attempts can find it again |
| Check before lending | An empty statement, never prepared | A connection closed while it waited, such as at a restart of the database, is replaced instead of failing the request |

The pages answer a database failure with an HTML page that names the cause and the request ID, not with JSON. A page that was only read
loads itself again after `Retry-After`; after a sent order form the page points to the order history instead, because the form is never
sent again by itself.

## Kept reports

`GET /reports/top-products` and `GET /reports/events` read up to 0.4 GB. In a load test with the whole read-heavy traffic they took about 62 % of the
database's time with 5 % of the requests, for four different questions in all ([INV-08](../investigations/08-lookups.md)). Two things keep them
cheap ([`reports.py`](../../app/shop/reports.py)).

**Finished lists.** Every weekday morning the [daily upkeep](0005-database.md#daily-upkeep) stores the 100 best-selling products of the last 7, 30
and 90 finished days in the table `top_products_lists`, and those of the three periods that the load tests ask for. A question for exactly such a
period is answered from there: 36 pages instead of up to 0.4 GB. Without dates the report covers the last 30 finished days, which is one of the
lists. A list counts for 4 days, enough for a weekend and one failed run; after that the app calculates again.

**Kept answers.** Whatever has been answered once stays in the app's memory for some minutes:

| Rule | Value | Reason |
|---|---|---|
| Order | Kept answer, finished list, calculation | A list is looked up before the wait for the one calculation, so it never waits behind another period |
| An answer is used again | For 5 minutes, counted from the start of its calculation | Calculating the three usual periods of the top products takes about 20 s alone: every 5 minutes that is 7 % of one connection's time, every minute it would be 33 % |
| The same question | Report, start, end and number of products | Any other value may give another answer |
| At the same time | One calculation per report | The two reports hold at most 2 of the 4 connections; who asks the same question meanwhile gets the result of the first |
| Who waits | At most 10 s, without a connection, then `report_busy` | A waiting request holds one of the web server's 40 threads |
| A failure | Is not kept | The next request tries again |
| Memory | At most 100 answers of at most 100 rows, the oldest goes first | A caller may ask for any period |

`REPORT_KEEP_SECONDS` sets the time; with 0 nothing is kept, and there is still only one calculation at a time. Daily sales are not kept: they
come from a small table and take about 4 ms.

## Connection budget

The db.t4g.micro has about 717 MB of memory for everything (RDS's `DBInstanceClassMemory`, read back from `shared_buffers`). RDS derives
the connection limit from it: `max_connections` = 78. Every login has its own limit, and all of them together leave the reserved
connections free:

| Who | Connections | Reason |
|---|---|---|
| AWS's own administration | 3 (`superuser_reserved_connections`) | Backups, monitoring, the master password's rotation |
| Roles with `pg_use_reserved_connections` | 2 (`reserved_connections`) | A way in when everything else is full |
| `shop_app` | Limit 60, pool of 2 to 4 | The pool decides; the limit stays above it, so a full pool waits in the app (`pool_exhausted`) instead of being refused by the database (`connection_limit_role`) |
| `shop_migrate` | Limit 3 | Migrations |
| `shop_monitor` | Limit 4 | The database exporter: one connection it keeps, one per scrape. Grafana, for the dashboards that ask the database itself: at most 2 ([ADR-0009](0009-metrics-prometheus-grafana.md)) |

**Memory, not the number of connections, is the limit.** A statement that reads a whole table sorts and hashes in its own memory, and so
does each of its parallel workers. With about 10 of the app's connections busy with such statements the database ran out of memory and
restarted, twice in one morning (RDS event "critically low on memory"). In the first load test, all 10 connections of the pool were busy
with them for 20 to 26 s each, and then the database accepted no new connection for 94 s. A pool of 4 keeps the heavy statements at four at
once; the other requests wait in the app.

The same load test with the pool of 4 (ADR-0011): 4 connections instead of 14, new connections possible throughout instead of refused for
94 s, the slowest answer 41 s instead of 60 s. Memory and disk were as busy as before (swap up to 126 MB, disk reads up to 128 MB/s): four
statements that read whole tables already use the disk fully. Only indexes make them cheaper.

[A test](../../app/tests/unit/test_connection_budget.py) reads the limits from the migrations and the pool from the settings: every login
has a limit, all limits and the reserved connections fit into 78, the pool stays two below its login's limit and at most 4, the deploy
sets no other pool size, and Grafana's connections and the exporter's fit into the limit of `shop_monitor`.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| An object-relational mapper (SQLAlchemy, Django) | Hides and generates the SQL that is to be investigated |
| Asynchronous code | More parallel requests than a database with memory for a few heavy statements can serve; harder to debug |
| Node.js, Go or Java | Also suitable; Python has the most direct control over prepared statements with psycopg 3 |
| A connection per request | Connecting takes longer than most statements |
| Reports: Redis, or a proxy that keeps answers | Another service to run and to pay for. The app is one process, so its own memory does the same |
| Reports: sums per day and product, stored in the database | Would answer any period, but by calculation from the generator's distribution such a table has about 70 % as many rows as the order lines themselves |
| Reports: finished lists for every possible period | 7, 30 and 90 days are the ones that are asked for; every further one is calculated each morning whether somebody wants it or not |
| Reports: the finished lists only in the app's memory | Every deploy and every morning start would have to calculate them first |
| Reports: only one at a time, nothing kept | Protects the other requests, but the report stays slow for everyone who asks |
| Connection as a FastAPI dependency | Dependencies run even for invalid requests, which then use up the pool |

## Consequences
- **No login:** the application has no users of its own. It is reachable only through the private access path (ADR-0003).
- **One process:** it uses about one CPU core, which is enough while the database is the bottleneck.
- **Slow at first:** with primary keys only, several endpoints read whole tables. That is the starting point of the investigations.
- **A report can be 5 minutes old, one from a finished list up to 4 days:** an order placed or returned meanwhile is missing. `Age` says how old the
  answer is.
- **Without dates the report ends with yesterday** (UTC): today would look like a weak day until it is over.
- **For any other period the first request still waits for the whole calculation:** after a deploy, after the start in the morning and whenever 5 minutes
  are over. If it is cancelled after 30 s, nothing is kept. The same holds for the periods until yesterday before the day's upkeep has run.
- **One calculation alone can still slow down the whole shop** for some seconds, when its data has to come from the disk (see Validation). Keeping the
  answers makes that rarer; only a cheaper calculation would end it.
- **Under full load the kept answers alone don't help the top products** (see Validation). There a month or a quarter takes longer than the 30 s a
  statement may run, so it is cancelled, nothing is kept, and the next request starts the same calculation again: one is running almost all the
  time. That is why the finished lists exist.
- **Several processes would each keep their own answers,** and calculate each report once per process.
- **A load test of one of these reports now measures mostly kept answers.** To repeat the measurements of [INV-04](../investigations/04-event-counts.md) or
  [INV-05](../investigations/05-top-products.md), `REPORT_KEEP_SECONDS` has to be 0; for INV-05 `top_products_lists` has to be empty, too.
- **Deep pages are slow:** pages by offset read and throw away all rows before them.
- **Parameter types:** psycopg sends small and large numbers as different types, so one statement can have up to three prepared versions.
- **Retries** are up to the caller: every 503 carries `Retry-After`, 5 s while the database can't be used at all, 1 s otherwise.
- **A failure that has just begun** is named after the attempt before it, until the pool's next attempt ends: at most the connect timeout
  of 5 s.
- **The first request after the database went away** finds the closed connections and waits for a new one, at most 5 s. Every request
  after it is answered at once, until the database is back.
- **While new connections are refused, a busy pool counts as away:** a request that finds every open connection busy is refused at once
  instead of waiting for one to come free.
- **One more round trip per request:** the check before lending.
- **At most 4 statements at once:** a fifth request waits up to 5 s for a connection, then gets `pool_exhausted`. Cheap requests wait
  behind heavy ones, because they share the pool.
- **A connection that gets no answer at all** (a network path that drops packets instead of refusing them) is not covered: the check then
  waits as long as the operating system's TCP timeout.
- **Messages in English:** the kinds of a failed connection are read from libpq's and the server's messages. In another language they
  would all be `database_unreachable`.

## Validation

| Check | Result |
|---|---|
| 82 tests without a database: settings, the connection budget, refused input, every kind of the error catalogue, the connection record, the pool's log line, answers without a database and with a stand-in that fails on purpose; the database away: answered at once, a free connection still used, pauses between attempts capped and never given up (ten minutes on a clock moved by the test), pages in HTML | Pass |
| The connection budget's 6 tests | Failed with the pool of 10; 6 of 6 deliberate mistakes caught: pool of 10, login limit 5 (below the pool), a login without a limit, a limit of 72 or -1 (no room for the reserved connections), a pool size set by the deploy |
| 14 page tests with a stand-in database: empty boxes, filters kept on every page, a next link only when rows follow, wrong addresses | Pass; 10 of 10 deliberate mistakes caught |
| 20 tests of the traces, with stand-ins for Tempo and the database's connections ([ADR-0015](0015-traces.md)) | Pass |
| 81 tests on PostgreSQL 18 with the real migrations and generated data, logged in as `shop_app`, the pages included | Pass |
| Kept reports, 21 tests with a clock moved by the test, calculations that end when the test says so, and a stand-in database behind the API: kept for its time and not longer, every value belongs to the question, eight equal requests at once are one calculation, the two reports don't block each other, refused after the wait, a failure not kept, the oldest goes first, daily sales not kept; a finished list is used before anything is calculated, doesn't wait for another period, and its age is told | Pass. The kept answers: 22 of 22 deliberate mistakes caught, each planted alone in a copy. The first try caught 21: a wait of 15 s instead of 0.2 s was not noticed, so the test now has a time limit |
| In the account, both reports asked twice for the same week, soon after the deploy | Top products 9.8 s, then 0.07 s; event counts 1.0 s, then 0.07 s, through the tunnel. The second answers were the same, byte for byte, with 0 statements. **The first calculation of the top products disturbed the shop:** 4 other requests failed within a second (`pool_exhausted`, `database_unreachable`), because no new connection could be opened for 5 s; a product search needed 4.5 s before it began, and the database's swap grew from 37 to 75 MB in two minutes |
| In the account, the whole read-heavy traffic (5 per second for 5 minutes), the same requests as before the change | **No gain overall:** 61 % failed, before 57 %. Event counts: 2 % failed instead of 66 %, median 2 ms, their statement no longer among the database's busiest. Top products: 73 % failed instead of 88 %. Only the week was ever kept (8 answers); 8 calculations of a month or a quarter ran one after the other for 275 of the 300 s, and all were cancelled. The report took 56 % of the database's time, before 45 % (warm-up included). Details in [INV-08](../investigations/08-lookups.md) |
| In the account, the same traffic once more, after the first daily upkeep had stored the finished lists | **No request failed** (1,501), median 5 ms, before 5.0 s; 95th percentile 18 ms, before 9.0 s. Top products: slowest answer 13 ms, no calculation. The database's processors waited 6 % of the time at most, before 76 %. No alert, no banner. The load test asks only for periods that have a list. Details in [INV-08](../investigations/08-lookups.md) |
| 12 parallel orders for the last 5 items | 5 sold, 7 refused, stock 0 |
| 80 parallel orders with the same products in opposite order | All succeed, no deadlock |
| 6 parallel cancellations of one order | One succeeds, stock given back once |
| Statement timeout, full pool, a connection closed while it waited (with a changed password), a connection killed during a request | `statement_timeout` 504, `pool_exhausted` 503, 200 (replaced before it was lent), `connection_lost` 503; works again afterwards |
| The database away for 17 s: a proxy closes every connection and refuses new ones, then lets them through again | First answer `database_unreachable` after the 5 s wait, each later one within 1 s, the shop page in HTML; found again within 8 s |
| A wrong password, then the right one and a busy pool | `login_failed`, then `pool_exhausted`: an old failure isn't blamed |
| The login's connection limit set to 0 | `connection_limit_role` |
| Deliberate mistakes in the code ([list](../../app/tests/break_it.py)) | 190 of 190 caught, in four parts side by side; 35 are about the traces, one is a pool larger than 4, 22 are about the kept reports, 13 about the finished lists and the days that count as finished. 15 in the database-away part: a pause not capped, giving up, no check before lending, waiting although the database is away, refusing although a connection is free, pages in JSON, a sent form sent again. 5 of them once more against the outage test alone, which the quicker tests would otherwise always reach first. 17 in the error catalogue: a wrong kind or status, a wait always blamed on busy connections, an attempt not recorded, the pool's line with the address kept, no request ID, no `Retry-After`, errors not counted |
| In the account, after the deploy | The background traffic's refusals are logged as `not_found`; no line of the pool with the database's address |
| In the account, two morning starts of the database | Every refusal named `database_unreachable` (234 and 249) or `connection_lost` (3 and 3, the database's own restart during its start), none `pool_exhausted`; no 5xx after the start. Each `database_unreachable` answer took the full 5 s wait. The app's first connection came 45 s after the database was ready (both days): the pause between its attempts had grown to about 30 s. After the restart it came 3 and 12 s after the database was ready. These are the reasons for answering at once and capping the pause |
| In the account, the first morning start with the database-away part (2026-12-07) | 162 refusals, all `database_unreachable`, none `connection_lost` or `pool_exhausted`; at the restart two connection attempts were named `database_starting` ("the database system is shutting down"). 155 answered within 2 ms, 7 after the 5 s wait: 5 that arrived before the app's first connection attempt had ended, 2 at the restart. The app's first connection came 3.6 s after the database was ready, and 0.5 s after it was ready again following the restart (before: 45 s and 3 to 12 s). At most 4 of the app's connections at once, 2 afterwards; no 5xx after the start |
| In the account, the 4 December load test again with the pool of 4 (ADR-0011) | At most 4 of the app's connections; every refusal `pool_exhausted` (1,513), none `database_unreachable`; 10 statement timeouts (before: 19); no RDS event |
| Pages: same results as the API, values escaped, orders from another site refused, cost shown | Pass |

The outage test first missed a pause without its cap: with a pool of up to 4, the request that waits makes the pool grow, and that later
series of attempts could land just after the database was back. It now uses one connection, so the times of its attempts are known
(measured without a database: 0.9, 2.7, 6.4, 13.6, 28.1 s uncapped; every 5 s after 7 s capped).

The first run of the deliberate mistakes caught 36. Two of the others were also stopped by the database's own rules, and one showed a missing
test (inactive products in the search); the tests were extended.

From 7 to 17 December 2026 these runs proved less than they said: the copy they break lacked the deploy script, which one of the tests reads, so that test
failed every time and counted 83 of 111 mistakes as caught. The copy is now complete, and the run stops if the tests don't pass
without a mistake. Repeated like this, every mistake is caught by a test that is about it.

## Outcome and further improvements
The API covers all planned kinds of database work, and every request shows its cost in the database. Recommended improvements: pages by key
instead of offset, several processes if the CPU becomes the limit, and a retry for deadlocks.
