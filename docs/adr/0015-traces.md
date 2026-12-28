# ADR-0015: The steps of a request, as traces in Tempo

## Context
The metrics say that requests are slow, and the log says which ones: one line per request with its total time, the wait for a connection, the
time in the database and the number of queries. Neither says **where** in a request the time went: in the second of four statements, in the
commit, before the first statement or after the last. In the load tests that question came up again and again, and the answer had to be put together
from the app's log, the database's log and the metrics.

A **trace** is the answer in one picture: the steps of one request, one below the other, each with its start and its duration.

The conditions are those of the rest of the monitoring: inside the private network, no new paid service, little work for a small server, and
nothing in it that identifies a customer. The background traffic alone makes about 1.4 million requests a month (1.5 a second in working hours).

## Decision
**Grafana Tempo** 3.1.2 keeps the traces, as a fourth container on the monitoring server. Grafana reads them there, next to the metrics and the logs.

```
app server:         the app ── OpenTelemetry (OTLP over HTTP), port 4318 ──> monitoring server: Tempo ──> its disk, 7 days
monitoring server:  Grafana ── localhost:3200 ──> Tempo
```

- **One process, local disk** ([`tempo.yaml`](../../terraform/modules/observability/files/obs/tempo.yaml)): Tempo's "monolithic" mode needs no
  message queue and no object storage. Its documentation recommends local storage for evaluation and small installations, not for
  production; here a lost disk loses a week of traces and nothing else.
- **A trace is found by the request's ID.** The shop gives every request an ID of 32 hexadecimal digits, which it returns to the browser and writes
  into its log. OpenTelemetry's trace IDs have the same form, so one ID leads to the log lines and to the trace. If a caller sends an ID of
  another form, the trace gets one of its own, and the request's log line names both (`trace_id`).
- **Network:** one new port. The monitoring server's security group accepts 4318 from the app server's group only, and the app server's group
  may send there. The port for questions (3200) is published on the server's localhost, for Grafana. The other ways of sending traces that
  Tempo offers (gRPC, Jaeger, Zipkin) are not switched on.
- **Straight from the app, not through Alloy.** The app's container has a network of its own and can't reach a collector that listens on the
  server's localhost; it already reaches the monitoring server for its banner ([ADR-0014](0014-banner.md)).
- **The address** is a parameter in SSM, `/datasite/obs/traces`. The deploy script reads it when it starts a version. Without it the app runs
  as before and sends nothing.
- **Limits:**
  - 300 MB of memory. Tempo tells Go about the container's limit (`automemlimit`), so that it cleans up earlier instead of being stopped.
  - At most 50 MB of traces that are still arriving (the default, 250 MB, is made for larger servers), and 3 MB a second.
  - 7 days. Both of Tempo's programs that deal with old traces need the number: one decides, the other deletes.
- **Few rights:** its own user, no Linux capabilities, a read-only file system except its volume. It is on the compose project's network, where the
  server's credentials can't be read. Its usage report to the maker is off.

### What the shop records
A small module of the shop, [`traces.py`](../../app/shop/traces.py), with Python's own library only:

| Step | What its time means |
|---|---|
| `wait for a connection` | Until the pool lent one, its check included; also a wait in vain |
| `begin`, `commit`, `rollback` | The round trips around a transaction. They are not part of the log's `db_ms`, which counts statements |
| The name of a statement, such as `take_stock` | From sending it until its rows are there, a wait for a lock included. A failed one carries its SQLSTATE |
| `wait for the report's turn` | One calculation per report runs at a time ([ADR-0007](0007-application.md#kept-reports)) |
| `make the page` | Drawing the HTML |

- **What lies between the steps is the app itself:** waiting for a worker thread, checking the input, making the JSON.
- **Every request is recorded,** except the ones of the monitoring (`/health`, `/metrics`), the style sheet and addresses that don't exist.
- **Names and times only.** A trace holds the route's pattern (`/orders/{order_id}`), method, status, the error's kind and the version. No address, no
  search text, no email, no number of a customer or an order, no value of a statement and no message of an error: the rule of the log
  ([ADR-0012](0012-central-logs.md)).
- **No request waits for it.** A finished request joins a list in memory; a thread sends the list every 2 seconds and waits at most 2 seconds for
  the answer. What Tempo doesn't take is dropped, not tried again. The list holds 1,000 requests at most, and a normal stop sends the rest.
- **What gets lost is counted:** the metric `shop_traces_total` counts sent and dropped requests, and the log says once when Tempo stops taking them
  and once when it takes them again.

### From a chart to one request
A trace helps only if the way to it is short. Grafana's dashboard *Request*
([`request.json`](../../terraform/modules/observability/files/obs/grafana/request.json)) has three parts:

| Part | What it shows |
|---|---|
| One request | For the ID at the top (from a page's last line, an error's body, the log or the header `X-Request-ID`): its steps, and everything the app wrote about it |
| Slow requests to choose from | The 50 latest requests that took longer than 20 ms, 100 ms or 1 s, of all routes or one. A click on a row shows that request above |
| Where the time goes | The time of all requests per minute, by step, next to the time of the whole requests. The gap between the two is the app's own work. It ends 30 to 90 seconds ago: Tempo waits until a minute is complete |

Two other dashboards lead there:

- **A dot on a chart.** *Service* shows dots on "Duration of all requests" and "Duration p95, by route". Each one is a real request, and a click
  on it opens its steps. (OpenTelemetry and Prometheus call this an exemplar.)
- **A row in a table.** On *Errors*, a click on the request ID of a failed request does the same.

How a dot comes about:

```
app: a duration and its trace ID, on /metrics ──> Alloy ──> Prometheus (keeps both) ──> Grafana draws the dot
```

- **The app** names the trace next to the duration it has just counted. The older text format of `/metrics` has no place for that, so the app
  answers in the format that the reader asks for: Alloy asks for OpenMetrics, which has one. Everybody else gets the text as before.
- **Prometheus** keeps the IDs only with `--enable-feature=exemplar-storage`. It keeps the latest 100,000 in memory (its default), about 10 MB.
- **Grafana's data source** names the address that a click opens.
- **Limits:** a dot is there for one request per scrape (15 seconds) and step of the histogram, so not for every request, and only for the same
  day: Prometheus keeps them in memory, and after the evening stop at most the last hours' are left. The table finds requests of all 7 days.
- **Personal data:** a dot holds a random ID and nothing else.

### The store's limits and rights
- **The disk is watched from outside.** Tempo deletes by age and knows no limit by size, so an alarm in CloudWatch mails when the
  server's disk is more than 80 % full (`aws-datasite-obs-storage-low`, [ADR-0013](0013-database-alerts.md),
  [runbook](../runbooks/monitoring-storage-low.md)).

## Alternatives considered
| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| The steps as one more field in the app's log line | Nothing new to run | A list of numbers in a log line, no picture; CloudWatch charges for every byte that comes in | The log already has the totals; the order and the overlap of the steps are what is missing |
| AWS X-Ray | No server, no disk | 100,000 traces a month are free, and the background traffic makes about 14 times as many: keep one in fourteen, or pay; outside the VPC | The one slow request somebody asks about would usually be missing |
| Jaeger | Well known, simple | Needs a database of its own for more than a test (Cassandra, Elasticsearch), or keeps the traces in memory | Too large for this server |
| Tempo with its blocks in S3 | The recommended storage; survives the server | A bucket, a right for the server's role, and requests to pay; the containers would need the role's credentials | A week of traces isn't worth keeping longer than the server |
| Tempo on the app server | No new port | 2 GB shared with the app, k6 and Alloy; a load test would disturb what measures it | As for Prometheus ([ADR-0009](0009-metrics-prometheus-grafana.md)) |
| Through Alloy | The app would send to its own server; Alloy keeps traces while Tempo is away | Alloy would have to listen beyond localhost, where the app's container reaches it; one more program on the way | A trace that is lost while the monitoring restarts does no harm |
| Recording with FastAPI's own support for OpenTelemetry | Built in, only to be switched on | It writes the address and the query string into every trace, so `/customers?email=...` would store an email; it knows nothing of the pool, the statements or the transactions; it needs 13 more packages to send | Personal data in the traces |
| Recording with OpenTelemetry's library and own steps | The standard way, with many extras | The same 13 packages in the app's image, to be kept up to date, for one message format | About 100 lines do what is needed here. The format is the standard one, so the library can still take their place |
| Only a share of the requests | Less disk | The interesting request is usually not among them | All of them fit |
| For the way to a request: Grafana's *Explore* with the ID pasted in | Nothing to build | The ID has to be known first, and copied by hand; no list of slow requests without writing a query | It is still there for questions that the dashboard doesn't answer |
| For the time per step: figures that Tempo makes itself and sends to Prometheus (its metrics generator) | Quick over long periods, usable in an alert | One more part of Tempo to run and to limit, and more series in Prometheus | Tempo answers the same question from the traces, for up to 24 hours at a time |

## Consequences
- **Cost:** no new server and no paid service. The disk has 15 GB free, and Prometheus may take 7 GB more of it. A trace of 8 steps takes about
  1.1 KB (measured below), so a week of background traffic, about 330,000 traces, takes less than 1 GB.
- **Work for the app:** noting a request's steps takes a few millionths of a second (measured below); building the messages takes about 0.1 % of
  the processor at the heaviest load test.
- **Security:** a second port of the monitoring server that the app server reaches. Whoever takes over the app can write traces, but not read them.
- **Memory:** the containers of the monitoring server may take 1.4 of its 2 GB together, and a test keeps that sum below 1.5 GB.
- **A gap instead of a queue:** while the monitoring server restarts, no traces are kept. The shop counts the dropped ones, but no alert
  reports it; Docker starts Tempo again.
- **An app that is killed** loses the traces of its last 2 seconds; a deploy and the evening stop don't kill it.
- **Every stop is a hard one:** Tempo doesn't end within the 10 seconds that Docker gives it. That costs only the traces of the last seconds,
  because everything older is already on the disk.
- **About two lines a minute in its log say "no jobs found",** one of them as an error: its worker asks for work, and there is none. That is normal.
- **An apply that changes a file restarts all containers of the monitoring server,** Tempo too.
- **PostgreSQL adds no steps of its own.** What happens inside a statement is still read from its plan in the database's log.

## Validation
- Offline tests ([module](../../terraform/modules/observability/tests/observability.tftest.hcl),
  [files](../../scripts/tests/test_observability_files.py)): who may reach which port, the limits, the rights, the volume, both retention
  times, the address the app gets, and that every dot and link opens the dashboard *Request* with the right field. 37 of 37 deliberate mistakes
  in the store and 29 of 29 in the way to a request were caught, some of them in the live tests' own scripts.
- The workflow [`traces`](../../.github/workflows/traces.yml) starts the containers with the servers' files, images and limits, on the same kind of
  processor (ARM), and sends traces over the network ([`ci_test_traces.py`](../../scripts/ci_test_traces.py)). The run of 28 December:

  | What it checks | Result |
  |---|---|
  | Ports open beyond the machine | 4318 and 9090 only |
  | A trace is found by its ID through Grafana, directly and with the question a panel asks | at once, with the request and its 8 steps |
  | 50 traces a second for a minute, the most a load test can cause | at most 90 MB of memory (limit 300 MB); the first, the middle and the last trace are found |
  | The dashboard's table, asked right after that | 50 requests with their time and status; the first row opens the request with its 8 steps; both filters leave the others out |
  | `docker stop` (the evening stop) and `docker kill` (a crash), 15 seconds after the last trace | ready again after 1 s, no trace lost |
  | The dashboard's time per step, after the stop and the crash | 126.1 s shown, 126.1 s sent; each step within 10 % of its time, none counted twice |
  | On the disk after 3,000 traces | 3.5 MB |
  | Old traces leave the disk: a second Tempo with the same settings keeps them for 20 seconds instead of a week | gone 28 s after they were written |

- The workflow [`alerts`](../../.github/workflows/alerts.yml) follows the dots with the servers' settings, from the app through Alloy and Prometheus to
  Grafana: both charts of *Service* named the traces of single requests, 3 seconds after the first look.
- The shop's part ([unit tests](../../app/tests/unit/test_traces.py), [tests on PostgreSQL](../../app/tests/integration/test_request_steps.py)):

  | What is checked | Result |
  |---|---|
  | 23 tests with stand-ins for Tempo and the database's connections: every step in its order and inside its request, the failed one marked, requests at the same time kept apart, no value and no address in any message, IDs of another form, refused traces dropped and the next ones sent, a full list, a stop sends the rest; a duration names its trace, and only in the format that has a place for it | Pass |
  | 20 requests while Tempo hangs for 3 s per message | All answered within 2 s together |
  | 3 tests on PostgreSQL 18: every statement of an order and its commit, a rollback, a request that waits 0.5 s for a locked row | Pass; the wait is in the one step that stood in the queue |
  | Noting six steps, on a laptop | 3 millionths of a second per request |
  | Building the message of 100 requests, which the heaviest load test makes in 2 s | 2 ms |
  | 40 deliberate mistakes in the code ([list](../../app/tests/break_it.py)), among them a value, an address or the database's message kept in a trace | 40 of 40 caught |

- The live test above sends with the shop's own code, so a format that this version of Tempo doesn't take fails there.
- In the account, the first 11 minutes with the background traffic against the 3 hours before:

  | What is checked | Result |
  |---|---|
  | Traces on their way | Accepted on port 4318 from the app server, without a gap (flow logs); no message refused |
  | Requests with a server error | 0 of 1,127 |
  | Median of the four most frequent requests | 4.2, 2.3, 4.7 and 4.4 ms; before 4.2, 2.8, 4.8 and 4.5 ms |
  | Processor of the app server | 1.8 %; before 1.7 % |
  | Free memory of the monitoring server | From 58 % to about 51 % within 20 minutes, then level for the 15 minutes watched |
  | One request, found by its ID | `/shop/products/1`, 15.0 ms: 0.5 waiting for a connection, 2.9 and 2.6 in its two statements, 7.9 making the page |
  | The first 11 minutes with dots on the charts | 65 requests on the two charts. Of the 40 slowest, 38 lead to a trace with the same time and route; the other two were answered while the apply restarted Tempo |
  | Traces lost in that restart | 28 within 12 seconds, counted by the shop; no request failed |
  | Free memory with the dots, half an hour before and 10 minutes after | about 50 % and 52 % |

- The same load test before and after the shop recorded its steps: `read-heavy`, 5 requests a second for 5 minutes, the same seed and so the
  same 1,501 requests ([ADR-0011](0011-load-tests-from-the-pipeline.md)), one run each:

  | | Before (25 December) | After (28 December) |
  |---|---|---|
  | Failed requests | 0 | 0 |
  | Median, 95th and 99th percentile | 5.1, 18.4 and 26.7 ms | 4.9, 19.9 and 27.2 ms |
  | Time outside the database's statements, median and average (the app's log) | 1.8 and 2.1 ms | 1.9 and 2.1 ms |
  | Processor of the app server, which also runs the load generator | 2.4 % | 2.6 % |
  | Free memory of the monitoring server | 59 %, without Tempo | 52 %, 50 % at the lowest |
  | Traces dropped | | 0 |

  The recording works outside the statements, and there the times are the same within 0.1 ms. Three routes were 1 to 2 ms slower and others were
  faster; those differences lie in the database's time.
- What the traces of that load test say: 82 % of the requests' time went into steps and 18 % into the app itself. The slowest request, 386 ms,
  was the one calculation of the event counts. The second, 116 ms, waited 70 ms for a free connection and then spent 45 ms in its two statements.

- The first run failed at its last check, by a mistake in the test: it also counted the copies of finished blocks that Tempo keeps for
  20 minutes for quick answers. The unit tests of the script now have such copies.
- The first run with the dashboard's questions failed too: it asked for the time per step right after the load, but a chart ends 30 to 90 seconds ago.
  It now waits for the last request, and the unit tests' Tempo leaves the newest seconds out as well.

## Outcome and further improvements
The shop sends the steps of every request to Tempo, which runs next to Prometheus. A request's ID, a dot on a chart and a row in a table lead to its
steps and its log lines, and a chart shows which steps take the time.

Possible improvements: an alert when the shop drops traces (`shop_traces_total` counts them).
