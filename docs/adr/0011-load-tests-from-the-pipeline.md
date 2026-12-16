# ADR-0011: Load tests started from the pipeline, run on the app server

## Context
The query investigations compare the same workload before and after a change. The traffic generator
([ADR-0010](0010-traffic-generator.md)) repeats a profile exactly when the seed is the same, but a measured run also needs the same
conditions: no other traffic, no deploy in the middle, a warm cache, a database that is not short of CPU credits, and a record of the
data volume. The app and the database can be reached only inside the VPC ([ADR-0003](0003-network-isolation-and-private-access.md)),
so k6 can't run on GitHub's runners. The pipeline's AWS sessions last one hour ([ADR-0001](0001-ci-access-without-oidc.md)), and its
log is public.

## Decision
**A `loadtest` workflow, started by hand, runs a fixed script on the app server through SSM Run Command** and shows the run's figures.

```
"Run workflow" (profile, endpoint, rate, peak, duration, warm-up, seed, min. CPU credits)
  └─► check inputs ─► database CPU credits ≥ minimum? ─► SSM "datasite-loadtest" on the app server:
        lock (the deploy's) ─► app healthy ─► row estimates ─► background traffic paused
        ─► warm-up (not measured) ─► measured run (k6 ─► Prometheus) ─► background traffic back
        ─► one line "RESULT {figures}"
  └─► figures checked ─► table in the run's summary ─► CPU credits after
```

| Part | How | Code |
|---|---|---|
| Workflow | Inputs: profile (all but `background`), endpoint (`all`: the profile's mix, or one endpoint alone), rate (at most 50 per second), peak (spike only), duration, warm-up (together at most 50 minutes), seed, minimum CPU credits. Same concurrency group as the deploy job | [`loadtest.yml`](../../.github/workflows/loadtest.yml) |
| SSM document | `datasite-loadtest`: profile and endpoint are lists of allowed values, every other parameter a pattern from `^` to `$`; SSM refuses anything else before the script runs | [`modules/observability`](../../terraform/modules/observability/main.tf) |
| Server script | Refuses a run that would end after 19:00 Berlin (the servers stop), holds the deploy script's lock, pauses the `traffic` container and starts it again on every exit, runs k6 twice (warm-up without output, then the measured run with the OpenTelemetry output) | [`loadtest.sh`](../../terraform/modules/observability/scripts/loadtest.sh) |
| Figures | k6 writes requests, rate, unexpected answers, dropped requests and duration percentiles, overall and per endpoint (`handleSummary`). The script adds the app's version, the warm-up and PostgreSQL's row estimates (`pg_class.reltuples`, read through the app's login) | [`shop.js`](../../loadgen/shop.js) |
| Public log | The server's standard output holds only the `RESULT` line. The pipeline shows it only if every field has the expected form: numbers, known profile and endpoint names, a commit. Anything else is refused without being printed | [`loadtest_result.py`](../../scripts/loadtest_result.py) |
| CPU credits | `CPUCreditBalance` of the database before and after, 5-minute averages from CloudWatch. Below the minimum the run doesn't start | [`ci_db_credits.sh`](../../scripts/ci_db_credits.sh) |
| AWS access | The deploy user: may also run `datasite-loadtest` on the app server and read CloudWatch figures (`cloudwatch:GetMetricStatistics`) | [`ci-access/deploy.tf`](../../terraform/modules/ci-access/deploy.tf) |

## Alternatives considered
| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| k6 on GitHub's runners | No load on the app server | The app is not reachable from outside the VPC | Not possible without opening the network |
| Load tests by hand in an SSM session | No new rights | Not repeatable in the same way; results only in the terminal | The procedure would depend on who runs it |
| The apply role (after an approval) | No new rights for the deploy user | Every load test would wait for an approval | A load test changes no infrastructure; the deploy user already runs fixed scripts on the same server |
| Runs longer than 50 minutes (soak) through the workflow | The soak profile at its 2 hours | The pipeline's session ends after an hour, so the result could not be read; longer sessions would weaken every CI key | The soak profile runs at most 50 minutes from the pipeline |
| The full k6 summary in the log | More detail | Free text from the server in a public log | Only checked numbers; the detail is in Prometheus and Grafana |
| A profile of its own for every investigated statement | No new input | Each one is a change of `profiles.json` with an approved apply | One input works for every endpoint |
| Exact row counts | Exact | Reading all 41 million rows costs minutes and CPU credits before every run | Estimates, updated by `ANALYZE` and autovacuum |

## Consequences
- **The deploy user can put load on the app and the database** without an approval. The rate is limited to 50 requests per second and
  the duration to 50 minutes, and a run starts only above the CPU credit minimum. It can't run anything but the fixed script.
- **Deploys wait:** a deploy started during a run waits in GitHub's queue (same concurrency group), and on the server the lock refuses a
  second run. GitHub keeps only one waiting job per group: a newer one replaces an older one that is still waiting.
- **The warm-up sends the same requests** as the start of the measured run, so the measured run starts with a warm cache. Writes of the
  warm-up stay in the database (orders, events, reviews).
- **Not reset before a run:** the statement statistics (`pg_stat_statements`). The app's login may not reset them; the figures of the run
  come from k6 and Prometheus.
- **CPU credit figures** are 5-minute averages and arrive a few minutes late; the figure "after" can miss the end of the run.
- **One endpoint alone shows its own cost.** In a mix, the other statements hold the app's few connections and the figures are mostly the
  wait for one. The profile still gives the shape and the default rate. In Prometheus such a run has the label `profile="only-<endpoint>"`,
  so it is not mixed with the runs of the whole profile.
- **A run is green when its figures are complete**, whatever share of the answers was unexpected: the check tests the figures, not
  the app. The share is in the summary's table.
- **Cost:** no new resources. A run uses CPU credits of the database; in unlimited mode extra CPU is charged (watched in the budget).
- **SSM output** keeps only the first 2500 characters of standard output. The `RESULT` line of a profile with all 15 endpoints and
  the largest values the inputs allow has 1519.

## Validation
- 56 tests of the inputs, the figures check, the server script (with stand-ins for docker, curl, flock and date) and the workflow's
  messages ([`test_loadtest.py`](../../scripts/tests/test_loadtest.py)):
  - The inputs follow the same patterns as the SSM document (compared with the module's code), and the button's lists are the profiles and
    endpoints of `profiles.json`.
  - A refused answer is never printed, whatever field holds the unexpected text.
  - The script's standard output is exactly one `RESULT` line, even when k6 prints.
  - The background traffic is paused and started again, also when k6 fails, and stays off if it was off.
  - A run that is busy, too late, too long, too fast or meets an unhealthy app changes nothing.
- Send-script tests: the parameters file is passed as it is, and the server's output is saved but not printed.
- Module tests: every profile but `background` can be chosen, and every endpoint or `all`; the parameters of the document are exactly the `{{ }}` values of
  the script; the deploy lock; at most 50 minutes; no document without the traffic files; the deploy role runs only the deploy and
  load-test documents and reads CloudWatch, nothing more.
- 21 deliberate mistakes in the script, the checks, the send script, the workflow and both modules: all caught. 14 more for the endpoint input: all caught.
- The `loadgen` workflow runs k6 with the new summary against the app on PostgreSQL 18, passes its figures through the same check and
  requires figures for every endpoint of the profile. It also runs one endpoint alone: only that endpoint is called, and an unknown one is refused.
- In the account (times UTC):

| Run | Result |
|---|---|
| 2026-12-01, read-heavy | Refused at the credit check: the database had 0.0 CPU credits, the minimum was 10. Nothing reached the server |
| 2026-12-04, read-heavy, 5 per second for 300 s, warm-up 60 s, seed 1, 36.8 CPU credits before | Green. 1,475 requests, 4.74 per second, 90 % unexpected, 26 dropped, up to 36 virtual users; median 5,002 ms, p95 22.7 s, slowest 60 s |
| Same run, the app's log | 12:44:38-12:49:18 `pool_exhausted`: all 10 connections were held by statements without a fitting index that read whole tables, 20 to 26 s each (event counts, order history, customer by email, order payments, product reviews, product search, orders by status, top products); 19 statement timeouts. 12:49:19-12:50:53 `database_unreachable`, answered at once: new connections could not be opened within 5 s. Found again at 12:50:56, about half a minute after the measured run; no 5xx in the two hours after |
| Same run, the database | CPU at most 44 %, disk reads up to 114 MB/s, disk queue 8.7, disk burst balance 99 → 81 %, swap 118 MB, 14 connections, CPU credits 33.6 after. No RDS event, no restart |
| 2026-12-07, the same inputs, 34.2 CPU credits before; the app's pool of 4 connections instead of 10 (ADR-0007) | Green. 1,481 requests, 4.76 per second, 88 % unexpected, 20 dropped, up to 30 virtual users; median 5,002 ms, p95 10.9 s, slowest 41 s |
| Same run, the app's log | 12:11:33-12:17:37 `pool_exhausted` (1,513 answers): the 4 connections were held by the same statements; 10 statement timeouts. No `database_unreachable`: new connections could be opened throughout. Normal answers again from 12:17:38 |
| Same run, the database | CPU at most 40 %, disk reads up to 128 MB/s, disk queue 10.6, disk burst balance 99 → 86 %, swap 92 → 126 MB, freeable memory at least 87 MB (4 December: 91 MB), 4 connections, CPU credits 32.4 after. No RDS event, no restart |
| 2026-12-11 and 2026-12-15, the same inputs, 46.8 and 39.3 CPU credits before | Green. 1,481 requests each time, as on 7 December; 85 % and 86 % unexpected, p95 11.7 s and 11.6 s, slowest 36 s and 30 s. Over the three runs the p95 lies between 10.9 s and 11.7 s |

## Outcome and further improvements
A profile can be run with the same conditions from a button, and its figures are in the run's summary. The first measured run shows
the limit of the database without secondary indexes: at 5 requests per second the read-heavy mix holds all of the app's connections,
and the figures measure the 5-second wait for a connection, not the statements. Every profile on the button contains such statements,
so a comparison of two runs needs one endpoint alone at a rate the database can serve, or indexes. Three runs with the same inputs on
different days gave the same number of requests and nearly the same p95. Recommended: a warning in the summary when more than 5 %
of the answers are unexpected. Recommended next: a comparison
of two runs' figures (the log line `loadtest-result`), a reset of the statement statistics before a run (needs a grant), and the soak
profile with a longer duration outside the pipeline's session limit.
