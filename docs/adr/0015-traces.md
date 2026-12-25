# ADR-0015: The steps of a request, as traces in Tempo

## Context
The metrics say that requests are slow, and the log says which ones: one line per request with its total time, the time in the database and the
number of queries. Neither says **where** in a request the time went: waiting for a free connection, in the second of four statements, or in
the app itself. In the load tests that question came up again and again, and the answer had to be put together from the app's log, the
database's log and the metrics.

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
  into its log. OpenTelemetry's trace IDs have the same form, so one ID leads to the log lines and to the trace.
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
| Only a share of the requests | Less disk | The interesting request is usually not among them | All of them fit |

## Consequences
- **Cost:** no new server and no paid service. The disk has 15 GB free, and Prometheus may take 7 GB more of it. A trace of 8 steps takes about
  1.1 KB (measured below), so a week of background traffic, about 330,000 traces, takes less than 1 GB.
- **Security:** a second port of the monitoring server that the app server reaches. Whoever takes over the app can write traces, but not read them.
- **Memory:** the containers of the monitoring server may take 1.4 of its 2 GB together, and a test keeps that sum below 1.5 GB.
- **A gap instead of a queue:** while the monitoring server restarts, no traces are kept. Nothing reports that Tempo has stopped; Docker
  starts it again.
- **Every stop is a hard one:** Tempo doesn't end within the 10 seconds that Docker gives it. That costs only the traces of the last seconds,
  because everything older is already on the disk.
- **About two lines a minute in its log say "no jobs found",** one of them as an error: its worker asks for work, and there is none. That is normal.
- **An apply that changes a file restarts all containers of the monitoring server,** Tempo too.
- **PostgreSQL adds no steps of its own.** What happens inside a statement is still read from its plan in the database's log.

## Validation
- Offline tests ([module](../../terraform/modules/observability/tests/observability.tftest.hcl),
  [files](../../scripts/tests/test_observability_files.py)): who may reach which port, the limits, the rights, the volume, both retention
  times, the address the app gets. 37 of 37 deliberate mistakes were caught, 7 of them in the live test's own script.
- The workflow [`traces`](../../.github/workflows/traces.yml) starts the containers with the servers' files, images and limits, on the same kind of
  processor (ARM), and sends traces over the network ([`ci_test_traces.py`](../../scripts/ci_test_traces.py)). The run of 25 December:

  | What it checks | Result |
  |---|---|
  | Ports open beyond the machine | 4318 and 9090 only |
  | A trace is found by its ID through Grafana, directly and with the question a panel asks | at once, all 8 steps |
  | 50 traces a second for a minute, the most a load test can cause | at most 82 MB of memory (limit 300 MB); the first, the middle and the last trace are found |
  | `docker stop` (the evening stop) and `docker kill` (a crash), 15 seconds after the last trace | ready again after 1 s, no trace lost |
  | On the disk after 3,000 traces | 3.2 MB |
  | Old traces leave the disk: a second Tempo with the same settings keeps them for 20 seconds instead of a week | gone 26 s after they were written |

- The first run failed at its last check, by a mistake in the test: it also counted the copies of finished blocks that Tempo keeps for
  20 minutes for quick answers. The unit tests of the script now have such copies.

## Outcome and further improvements
Tempo runs next to Prometheus and accepts traces from the app server on one port.

Possible improvements: an alert when Tempo refuses or drops traces (it counts them itself, and Prometheus could read that).
