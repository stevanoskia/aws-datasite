# ADR-0010: Reproducible traffic with k6, and light background traffic on the app server

## Context
The query investigations compare a workload before and after a change, so the traffic must be repeatable: the same requests,
in the same order, at the same rate, against the same amount of data. The goal asks for read-heavy and write-heavy patterns
with configurable rate, mix and duration. Between tests, a little steady use makes the dashboards and, later, the alerts show
something real.

The database started with its primary keys as the only indexes ([schema](../schema.md)): many lookups read a whole table. The order
history and the lists of open orders read all of `orders` (403 MB), order detail all of `payments` (372 MB), until they got their index; product detail still
reads all of `reviews` (142 MB), and the reports up to 1.5 GB. The instance (`db.t4g.micro`, 1 GB memory) bursts on CPU credits and
on disk throughput.

## Decision
**One k6 script for every profile:** [`loadgen/shop.js`](../../loadgen/shop.js) sends the requests, and
[`loadgen/profiles.json`](../../loadgen/profiles.json) defines the endpoints and the profiles:

| Profile | Shape | Reads / writes | Default rate, duration |
|---|---|---|---|
| `background` | constant | 90 / 10, plus the status changes of the orders it works on; only endpoints that read no big table in full | 1.5 per second, 13 hours |
| `read-heavy` | constant | 90 / 10 | 5 per second, 10 minutes |
| `write-heavy` | constant | 30 / 70 | 5 per second, 10 minutes |
| `mixed` | constant | 60 / 40 | 5 per second, 10 minutes |
| `spike` | the `mixed` load, with a burst of `PEAK` times the rate in the middle | 60 / 40 | 2 per second, peak 5×, 10 minutes |
| `soak` | the `mixed` load for a long time | 60 / 40 | 2 per second, 2 hours |

- **Settings:** `PROFILE`, `ENDPOINT` (one endpoint alone instead of the profile's mix), `RATE`, `PEAK`, `DURATION`, `SEED`, `BASE_URL`, `MAX_VUS` and the data set's size come from
  environment variables. Arrival-rate executors keep the rate fixed however slow the answers are; requests that can't start
  in time are counted as dropped, not delayed.
- **Reproducible:** request number *n* of a run is drawn from a random generator started from `SEED` and *n*, so the same
  seed gives the same requests in the same order, whichever virtual user sends them. Customers and products are picked as
  unevenly as the generator made them: five customers get 10% of the requests, and a few products most of them. Report
  periods are fixed days inside the generated data, so a run next month asks for the same rows.
- **Expected answers:** each request lists the statuses that are correct for it. For example, placing an order may answer 404
  (a product not for sale) or 409 (out of stock). `STRICT=1` fails the run when any other answer comes back.
- **Results in Prometheus:** k6's OpenTelemetry output sends to Prometheus' OTLP receiver on the monitoring server
  (`/api/v1/otlp/v1/metrics`, port 9090, which the app server may already reach; [ADR-0009](0009-metrics-prometheus-grafana.md)).
  Metric names start with `k6_`, and `job` is `k6`. The endpoint is the label `name`. The `url` label is dropped, or every
  product and order number would become a series of its own. Each run carries `profile` and `seed` labels.
- **Background traffic:** a `traffic` container on the app server runs the `background` profile at 1.5 requests per second
  (stack variable `background_rate`; 0 removes the container). It uses only the endpoints marked `cheap`: customer by key,
  product search (25 MB, stays in memory), daily sales from a table of finished sums, the inserts of events, orders and
  reviews, and the work on open orders (below). `cheap` means that the endpoint reads none of the big tables in full: `customers`, `orders`, `order_items`,
  `payments`, `reviews` and `events`, each above 40 MB in the full data set. The loadgen workflow measures it: right after
  the app starts, it sends the profile's 300 requests of seed 1 and reads PostgreSQL's per-table count of full reads
  (`seq_scan`). It runs in the host network like Alloy, because the app listens on the server's localhost only, and
  it publishes no port. It sends no usage report to Grafana Labs (`K6_NO_USAGE_REPORT`). It runs while the server runs
  (weekdays 07:00–19:00) and starts again after 13 hours or after a restart.
- **Open orders are worked on:** placing an order leaves it `pending`, and nothing in the shop moves it on by itself. So 3 of 100
  background requests are a pass over the open orders (`work_orders`, a *flow* in `profiles.json`): it lists the 20 oldest orders
  that are `pending`, `paid` or `shipped`, and moves up to 5 of them one step on, through the API like any other client. An order
  is paid 1 hour after it was placed, shipped after 1 day and delivered after 3 days. In Prometheus the requests count as the
  endpoints they call, `orders_by_status` and `change_status`.
- **Flows belong to the background traffic only.** What a pass asks for depends on the orders at that moment, so a load test that
  contains one could not be repeated. The load test button doesn't offer it, and a test refuses it in the other profiles.
- **Delivery:** the stack `40-observability` reads `loadgen/*.js` and `*.json` and writes them to the app server with the
  collector's files ([`modules/observability`](../../terraform/modules/observability/main.tf)). A change in `loadgen/`
  therefore goes through an approved infrastructure apply, and the infra workflow plans for it.

## Alternatives considered
| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Locust (Python) | Same language as the app | Its rate depends on the answers (closed model); needs more memory per user | k6 holds a fixed arrival rate and sends to Prometheus without extra code |
| JMeter | Many protocols, a GUI | JVM memory on a 2 GB server; test plans are XML | Too heavy for the app server |
| k6 remote-write output | No receiver to enable | Deprecated in k6 2.4, to be removed in k6 3 | The OpenTelemetry output is k6's recommended way, and Prometheus receives it directly |
| Background traffic with the full mix | More realistic | Full scans all day: CPU credits and disk burst used up (in unlimited mode, extra CPU is charged), and every measurement during working hours disturbed | Only cheap endpoints until indexes exist |
| Move orders on with SQL on a schedule (`pg_cron`) | No requests; keeps pace whatever the traffic does | Goes around the app: its rules, its locks, the payment | The status changes are useful traffic themselves: updates, not only inserts |
| Only as many status changes as new orders | A third of the writes at first; the share of pending orders stays as it was | A new order waits behind about 18,000 older ones, some three weeks | Orders that move within days look like a shop |
| Load from GitHub's runners | No load on the app server | The app and the database are not reachable from outside the VPC (ADR-0003) | Not possible without opening the network |

## Consequences
- **Cost:** no new resources. The background traffic writes about 0.15 rows per second (events, orders, reviews), so the
  tables keep growing during working hours. That growth is measured with the size snapshots.
- **Status changes come on top of the 1.5 requests per second:** up to 9,700 a working day while old open orders are left, then about
  3,000, three for every new order. A simulation with the real script and the open orders of 17 December clears them in 19 working
  days. After that about 90 orders are pending, 900 paid and 2,000 shipped at any time, and writes are 13 to 14 % of all requests.
- **Pending orders become rarer:** from 0.36 % of all orders to almost none. Investigations that need a rare status have `cancelled` (1 %)
  and `returned` (0.4 %), which the background traffic doesn't touch.
- **The list works like a queue, which is hard on an index.** It always starts at the oldest open order, where the entries of orders that moved
  on are left behind until a vacuum removes them. Autovacuum starts when a tenth of the table changed, about 500,000 rows, and its
  counters are reset every evening ([ADR-0005](0005-database.md)): it never starts for this. The pages per call of `orders_by_status` show the effect.
- **Measurements:** the background traffic is part of what the database sees. A measured run stops it first and starts it
  again afterwards.
- **A label is a claim until it is measured:** `orders_delivered` (`/orders?status=delivered&limit=20`) was first marked
  `cheap`, on the assumption that the scan stops at the first delivered orders. Its statement sorts by `created_at`, which
  has no index, so every call read and sorted all 5 million orders (403 MB). At 0.15 calls per second it emptied the
  database's disk burst several times a day (`EBSByteBalance%` at 0 %) and kept its CPU credits at 0. On 2026-12-01 it
  caused 85 statement timeouts in the first hour after the start, and a refused deploy: the deploy's database check could
  not connect within 5 seconds. It is no longer part of the background mix; its share went to `customer` and `daily_sales`.
- **Security:** like Alloy, k6 runs in the app server's host network and can reach the instance metadata and the server's role.
  The image is pinned by digest, and the scripts come from Git through an approved apply.
- **Hot rows:** the hottest products lose stock over time; their orders then answer 409, which counts as a correct answer.
  The profiles that return orders give stock back.
- **Data size:** the script assumes the full data set unless `DATA_CUSTOMERS`, `DATA_PRODUCTS` and `DATA_ORDERS` say otherwise.
  A test compares these numbers with the generator's.

## Validation
- File tests ([`test_loadgen.py`](../../scripts/tests/test_loadgen.py)):
  - The background profile uses only cheap endpoints, those of its flow included.
  - Each step of the flow is one the app allows, the steps lead from `pending` to `delivered`, and each waits longer than the one before.
    No step starts at `delivered`: listing those orders reads the whole table ([INV-03](../investigations/03-orders-by-status.md)).
  - No other profile contains the flow.
  - Each profile has the read/write share it claims, and its weights add up to 100.
  - The script has a request for every endpoint and no other; every request is a route of the app, with the method that
    fits its kind.
  - The data size equals the generator's full set.
  - The CI workflow uses the same images and Prometheus flags as the servers.
- File and module tests of the app server's stack:
  - The traffic container opens no port, sends no usage report and sends to the OTLP receiver (host and port, no scheme).
  - The files reach the server unchanged.
  - Rate 0 removes the container; a rate above 5, or no files, is refused.
- Infra workflow test: every folder outside `terraform/` that a stack reads starts the workflow and a plan.
- 16 deliberate mistakes in the profiles, the script, the compose files, the module, the workflow and the infra trigger: all
  caught.
- Read-only plan against the real account: 0 to add, 4 to change (the two documents and their associations), 0 to destroy.
  The app server's document is 11.1 KB of SSM's 64 KB.
- The [`loadgen`](../../.github/workflows/loadgen.yml) workflow checks three things for real, and passed on its first run:
  - Every profile ran against the app on PostgreSQL 18 with the small data set, with `STRICT=1`: every answer was expected.
  - Seed 7 twice gave the same 300 requests, and seed 8 gave others.
  - The results arrived in a Prometheus configured as on the monitoring server, with `job="k6"` and the labels
    `name` (all 15 endpoints), `method`, `status`, `expected_response`, `scenario`, `profile` and `seed`, and no `url`.
- The loadgen workflow measures the background traffic: 300 requests of seed 1 against the app on PostgreSQL 18 with the
  small data set, about 22 seconds. With the old mix it failed as intended: `orders` was read in full 32 times, once per
  planned `orders_delivered` request. The other tables read in full were small: `products`, `mv_product_rating`, `inventory`.
  With the new mix the step passed: no big table was read in full, only `products` (116 times), `mv_product_rating` (86)
  and `inventory` (4).
- The same step looks at the orders themselves, because a refused status change (409) is an expected answer: it fails when no old order moved
  on, when an order placed in this run moved, or when the run never got as far as a new order.
- The flow's script ran outside k6 against a stand-in shop with the app's rules and about 43,000 open orders, as many as on 17 December, for 25 working
  days: always the oldest order first, none too early, none refused.
- 25 deliberate mistakes in the flow, its settings, the app's rules and the workflow's check: all caught.
- First real run of the flow in k6 (loadgen workflow, seed 1): 8 of the 300 requests were the flow. 15 old orders moved on and none was left
  `pending`; none of the 3 orders placed in the run moved.
- On the servers, in the first 16 minutes after the apply: 40 lists and 200 status changes, 5 per list, all answered 200 (no 409). A
  change took 4.7 ms (median; slowest 15.2 ms), 2.2 ms of it in the database. No 5xx, no statement over the slow threshold, no database
  error. Disk burst balance 99 %, CPU 6–7 %, reads at most 1.1 MB/s, as in the hour before. A load test paused the traffic; afterwards
  the changes went on.
- Effect of taking `orders_delivered` out of the mix, from the database's log files and CloudWatch:

  | | Old mix | New mix, first 10 working hours |
  |---|---|---|
  | Statements over the slow threshold (logged with a plan), one full working day | 6,477, about 500 an hour | 0 |
  | Statement timeouts, one full working day | 788 | 0 |
  | `FATAL` lines, one full working day | 911 | 4, all from RDS's own start sequence |
  | Restarts after running out of memory (RDS events "Recovery") | 6 in about 21 working hours, 4 of them with "critically low on memory" | 0 |
  | CPU, hourly average, hours with the app connected | 15–31 % | 4–9 % |
  | Reads from disk, highest per hour | 50–78 MB/s | 1.1 MB/s |
  | Disk burst balance (`EBSByteBalance%`), lowest per hour | 0 % in most hours | 87–99 % |
  | CPU credits | balance 0, surplus up to 40.7 | surplus at most 2.0, repaid within the hour; balance up to 43 by the evening |
  | Connections, highest per hour | 10–12 | 2–5 |
  | Swap, highest | 160 MB | 181 MB, free memory 107–134 MB |

  The restarts began 78 minutes after the background traffic first ran; from the database's creation until then, the
  full data load included, there was none. Swap was not what preceded them: it was higher with the new mix, without a
  restart. The deploy that its database check had refused passed when run again with the new mix.
- Metric names as Prometheus stores them (OpenTelemetry translation, unit as suffix):
  - Durations are histograms with fixed buckets: `k6_http_req_duration_milliseconds_bucket`, `_sum` and `_count`. Likewise
    `k6_http_req_waiting_…`, `k6_http_req_blocked_…`, `k6_iteration_duration_…` and the other request phases.
  - Counters: `k6_http_reqs_total`, `k6_http_req_failed_total`, `k6_checks_total`, `k6_iterations_total`,
    `k6_data_sent_bytes_total`, `k6_data_received_bytes_total`.
  - Gauges: `k6_vus`, `k6_vus_max`.
- After the apply, both servers' installs reported their containers running: `alloy traffic` on the app server,
  `grafana prometheus` on the monitoring server.

## Outcome and further improvements
Every profile can be run with one command, and the same seed repeats it. The background traffic keeps the dashboards
supplied without reading a big table in full, which the loadgen workflow measures. The *Load test* dashboard shows k6's view per endpoint, with a profile selector. Its duration
percentiles come from fixed histogram buckets, so values between two bucket limits are estimates. Load tests from the
pipeline, with warm-up, paused background traffic, CPU credit check and row estimates: [ADR-0011](0011-load-tests-from-the-pipeline.md).
Recommended next: finer duration buckets (native histograms) if the fixed ones prove too coarse.
