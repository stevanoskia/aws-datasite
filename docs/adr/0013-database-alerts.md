# ADR-0013: Alerts about the database and the app

## Context
- The database restarted by itself 6 times between 27 November and 1 December 2026. Nobody was told; the crashes were found by
  reading the RDS events later.
- The same thing came before each of them: the disk's burst credit was used up, and reads became about 20 times slower. On 1 December the
  database log showed why: the background traffic read large tables in full ([ADR-0010](0010-traffic-generator.md)), and the waiting
  statements piled up in 1 GB of memory.
- The dashboards ([ADR-0009](0009-metrics-prometheus-grafana.md)) show all of this, but only to somebody who is looking.
- CloudWatch knows the instance: disk, memory, storage. It doesn't know what happens inside PostgreSQL, or whether the app gets a
  connection. Prometheus does.
- A slow app that still answers, server errors that aren't about the database, and a collector or exporter that stopped showed only on
  a dashboard. A stopped exporter also silences every alert that reads its figures.
- Grafana's alerts are sent by the monitoring server. When that server, Grafana or Prometheus stops, or nothing gets out of the network,
  no alert comes, and that looks exactly like a healthy day.
- An alert is useful only if it comes early enough, stays quiet on healthy days, and says what to do.

## Decision
**CloudWatch and EventBridge watch the database instance, Grafana watches the inside of the database and the app's way to it. Both send
their emails through the existing SNS topic. And CloudWatch watches Grafana: it mails when Grafana's heartbeat stops.**

### The instance: CloudWatch and EventBridge
Code: module [`db-alerts`](../../terraform/modules/db-alerts/main.tf), used by [`live/20-data`](../../terraform/live/20-data/main.tf).

| Alert | Fires | Runbook |
|---|---|---|
| `aws-datasite-db-disk-burst-low` | burst credit below 30 % for 10 minutes | [db-disk-burst-low](../runbooks/db-disk-burst-low.md) |
| `aws-datasite-db-reads-slow` | a read takes more than 10 ms on average for 10 minutes | [db-reads-slow](../runbooks/db-reads-slow.md) |
| `aws-datasite-db-cpu-high` | the processors are more than 70 % busy on average for 10 minutes | [db-cpu-high](../runbooks/db-cpu-high.md) |
| `aws-datasite-db-storage-low` | less than 4 GB free for 10 minutes | [db-storage-low](../runbooks/db-storage-low.md) |
| `aws-datasite-db-memory-critical` | RDS reports "critically low on memory" (`RDS-EVENT-0404`) | [db-memory-critical](../runbooks/db-memory-critical.md) |
| `aws-datasite-db-logins-failed` | more than 5 logins refused within 5 minutes, counted in the database log | [db-logins-failed](../runbooks/db-logins-failed.md) |

- **Evaluated by AWS, not by Grafana:** these are facts about the instance that CloudWatch has anyway, and the alerts work when the
  monitoring server is stopped or broken.
- **Two values of 5 minutes in a row:** RDS sends the burst credit only every 5 minutes, and one bad value is no trend.
- **The average for the processors,** not the maximum: a single busy minute is no problem, and one statement can cause it.
- **Missing values keep the state** (`treat_missing_data = ignore`): the instance sends nothing at night and while it recovers from a
  crash. Counting that as healthy would mail "recovered" in the middle of a crash; counting it as bad would fire every evening. So there
  are also no emails outside the running hours.
- **Both directions are mailed,** the alarm and the recovery. The email says in one sentence what is wrong and links the runbook.
- **The RDS event is matched by its ID.** Its category also holds the stop and start of every day.
- **The rule has its own role,** which may send to this topic only and which only this rule may use. The topic keeps AWS's default policy.
- **A second source, `datasite.test`:** nobody but AWS can send events as `aws.rds`, so the rule also accepts this one. A test event with
  it takes the whole way to the email.
- **Refused logins are counted in the exported log:** a metric filter counts each `FATAL` line with an error code of class 28 (`28P01`
  wrong password, `28000` unknown login or no TLS); the `DETAIL` line that follows has the same code and isn't counted. Here no value means no
  refused login, so this alarm counts missing values as healthy and recovers by itself. Only machines inside the network reach the
  database: more than a person typing again is an old password in a program, or somebody guessing.

### Inside the database, the app, and the monitoring's sources: Grafana
Files: [`alerting/rules.json`](../../terraform/modules/observability/files/obs/alerting/rules.json) and
[`notifications.json`](../../terraform/modules/observability/files/obs/alerting/notifications.json), applied with Grafana's other files
([ADR-0009](0009-metrics-prometheus-grafana.md)).

| Alert | Fires | Runbook |
|---|---|---|
| `db-down` | the exporter doesn't reach the database, or sends nothing, for 2 minutes | [db-down](../runbooks/db-down.md) |
| `app-no-connection` | more than 5 requests a minute fail for want of a connection for 3 minutes, while the database answers | [app-no-connection](../runbooks/app-no-connection.md) |
| `db-statement-timeouts` | more than 5 statements stopped by the app's 30-second limit within 10 minutes | [db-statement-timeouts](../runbooks/db-statement-timeouts.md) |
| `db-long-transaction` | a client's transaction open for more than 5 minutes | [db-long-transaction](../runbooks/db-long-transaction.md) |
| `db-connections-high` | more than 80 % of the connections that logins may open are in use for 2 minutes | [db-connections-high](../runbooks/db-connections-high.md) |
| `db-deadlocks` | any deadlock within 10 minutes (`pg_stat_database_deadlocks`) | [db-deadlocks](../runbooks/db-deadlocks.md) |
| `app-slow` | more than 5 % of the app's answers in 5 minutes took longer than 0.5 s, for 2 minutes | [app-slow](../runbooks/app-slow.md) |
| `app-errors` | more than 2 % of the app's answers in 5 minutes were server errors (5xx), for 2 minutes | [app-errors](../runbooks/app-errors.md) |
| `targets-down` | no figures from the app, the app server or the database exporter for 2 minutes; one alert for each | [targets-down](../runbooks/targets-down.md) |

- **One failure, one alert:** without the database every request fails, so `app-no-connection` is quiet while `db-down` can speak. Only
  `db-down` fires when there is no data at all. Alerts that start together come in one email.
- **Emails on weekdays from 07:10 to 19:00 Berlin time.** The servers start at 07:00 and the database needs up to 6 minutes; an email every
  morning would teach everybody to ignore them. The rules are evaluated at any time; only the sending pauses.
- **The server's role sends,** with the right to publish to this one topic. No key and no mail server.
- **The server finds out the topic's address itself** ([`alerts_topic.sh`](../../terraform/modules/observability/scripts/alerts_topic.sh)). The
  address holds the account's number, and Terraform's plan, with the compressed files in it, is printed in a public log. Without the
  address Grafana is not started: it would evaluate, and every alert would go nowhere.
- **The errors are counted as a difference, not with `increase()`:** the app creates a counter with its first error, and `increase()` doesn't
  see that first step. 8 timeouts in one moment would have counted as 0.
- **The app's answers are judged by shares, measured by the app:** the share of answers over 0.5 s and the share of 5xx answers, both
  without `/health` and `/metrics`. 0.5 s is a step of the app's histogram, so the share is counted, not estimated between steps. Without
  answers there is no share, and no alert.
- **The app's answers wait for 10 minutes of a database that answers.** That is longer than their 5-minute window plus the app's time to
  find the database again: the morning start and a crash are `db-down`'s, and leave no second alert behind.
- **A source that stops** is noticed in two ways: it doesn't answer its collector (`up` is 0), or nothing about it arrives for a minute
  (Alloy stopped, the app server off). The second needs each source named in the rule, because a source that sends nothing has no
  series to compare. Prometheus itself isn't one: without it no rule gets an answer, and `db-down` speaks. The email's line names the
  source ("Monitoring lost a source: node").
- **The alerts' states go to two places:** Grafana's own history, which an alert's page shows, and Prometheus. There every alert that isn't
  normal is written as `GRAFANA_ALERTS` at each evaluation and kept for 30 days like every other figure, so other programs can read it.
- **Four alerts also describe what a visitor notices** (`app-no-connection`, `db-statement-timeouts`, `app-slow`, `app-errors`); they carry
  the label `banner`. Prometheus makes one number of them with [`banner.yaml`](../../terraform/modules/observability/files/obs/alerting/banner.yaml):
  `shop:banner_level` is 1 while one of them fires, 2 after three incidents within an hour, otherwise 0. Incidents are counted, not alerts:
  one failure often fires several of them, so what fires again within 5 minutes belongs to the same incident.

### The monitoring itself: a heartbeat, and its disk
Code: the rule, its topic and the two alarms are in the module [`observability`](../../terraform/modules/observability/main.tf).

| Alert | Fires | Runbook |
|---|---|---|
| `aws-datasite-obs-silent` | no heartbeat from Grafana for 15 minutes, on working days between 07:00 and 19:00 | [monitoring-silent](../runbooks/monitoring-silent.md) |
| `aws-datasite-obs-storage-low` | the monitoring server's disk is more than 80 % full for 10 minutes | [monitoring-storage-low](../runbooks/monitoring-storage-low.md) |

- **One Grafana rule always fires** (`heartbeat`). It goes the way of every alert: Prometheus answers its query, Grafana works it out, and the
  message leaves with the server's role through the NAT server. Whatever stops the alerts on that way stops the heartbeat too.
- **It has a topic of its own,** `aws-datasite-heartbeat`, to which nobody subscribes: one message a minute, and no email. SNS counts the messages
  of every topic in CloudWatch by itself.
- **The alarm fires after three periods of 5 minutes without a single message.** A changed file restarts Grafana for about a minute, which
  leaves no period empty for long.
- **No figures count as no message** (`FILL`). A topic that gets nothing has no figures at all, and that is what a stopped server looks like.
- **Outside the working hours there is no value** (the formula divides by 0), and the alarm keeps its state: the evening stop mails nothing,
  and a failure in the afternoon isn't reported as over at 19:00.
- **Without Prometheus the heartbeat stops as well:** the rule then counts as OK, which sends nothing. `db-down` fires at the same time, so
  both emails together mean the monitoring, not the database.
- **The heartbeat's end is not sent** (`disableResolveMessage`): that message would count as one more sign of life.
- **What no route takes is mailed:** an alert in a new folder reaches the emails, not the silent topic.
- **The disk has an alarm of its own** because the heartbeat speaks only after the disk is full. The figure comes from the server's CloudWatch agent
  ([ADR-0009](0009-metrics-prometheus-grafana.md)), not from Grafana, which needs that disk itself. While the server is off, the alarm
  keeps its state.

## Alternatives considered
| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Grafana alert rules for the same values | One place for all alerts, as files in Git | Silent when the monitoring server is down; reads the same values from CloudWatch, only later | Grafana is for what CloudWatch can't see: inside PostgreSQL, and the app |
| Free memory below 80 MB, or swap above 150 MB | The crashes are about memory | Replayed: free memory never fell below 80 MB, not before the crashes of 1 December either; swap was above 150 MB for 1.5 to 3 hours on three days since then, mostly while all was well | They don't tell a crash from a healthy day |
| RDS event subscription to the topic | No rule, no role | Subscribes to whole categories: the stop and start of every day, and the recovery that is part of every morning's start | Several useless emails a day |
| Opening the topic to `events.amazonaws.com` in its policy | No role | Lets a whole AWS service in, and the topic is applied by hand in `00-bootstrap` | The role is narrower and stays in one stack |
| CloudWatch anomaly detection | No fixed limit | Learns from two weeks of history, which here holds the crashes; costs three metrics per alarm | Known limits are enough |
| Prometheus' own rules with Alertmanager | Independent of Grafana | One more container on a 2 GB server and one more configuration | Grafana runs already, has the same data and the same files in Git |
| Alerts created in Grafana's interface | Quick | Not in Git, not reviewed, gone with the server's disk | Files are tested and come back with a new server |
| Grafana's emails over SMTP | No AWS topic | Needs a mail server and its password | The topic exists, its address is confirmed |
| An alarm on charged CPU credits | Says when the instance costs more than its price | 0 charged in 30 days; the most surplus credit, 40.7 on 30 November, was carried over the night stop and paid back, not charged; a charge would be cents | The heavy load that would cause it fires the burst credit and slow reads alarms first |
| An alert on sessions blocked for 2 minutes | Names the waiting session | The app's statements end after 30 s (`db-statement-timeouts`); what blocks for long is an open transaction (`db-long-transaction`); needs a query of its own, and the exporter's own queries are deprecated | Both causes are covered; no lock wait over 1 s in the log since 1 December |
| An alert when autovacuum hasn't run on a busy table | Shows maintenance falling behind | Its counters (`last_autovacuum`, `n_dead_tup`) start from zero every evening ([ADR-0005](0005-database.md)) | It would say nothing reliable; maintenance is a topic of the query investigations |
| Refused logins as a Grafana rule on the log | One place with the other rules | Silent when the monitoring server is down | CloudWatch counts the log itself, at no cost |
| The 95th percentile of the answers' time (`histogram_quantile`) | The usual measure | Estimated between the histogram's steps (0.25, 0.5, 1 s): a limit between them moves with the estimate | The share over a step says the same, exactly |
| A limit for each route | Fits routes with different normal times | Many limits to keep; on a normal day no route came near 0.5 s (the slowest 5 % at most 23 ms) | One limit fits all routes today |
| A number of 5xx answers instead of a share | Simple | Depends on the traffic: a load test sends 3 times as many requests as the background | The share is the same under any traffic |
| Only `up == 0` for the sources | One short query | A source that sends nothing at all (Alloy stopped, server off) has no `up` to compare | Each source is named once more, with `absent_over_time` |
| The alerts' states in Grafana's own history only (its default) | No setting | Kept in Grafana's own database: no figure, and out of reach for the app, which may reach Prometheus only | The banner's level needs them in Prometheus |
| The alerts' states in Prometheus only | One place | Grafana can't read them back: the history on an alert's page stays empty | Grafana can write to both |
| Counting each alert that starts for the banner's level | One rule less | One failure fires up to four alerts, so three incidents would be reached at the first one | Incidents are what a visitor notices |
| One notification policy per rule, inside the rule | No separate policy file | Grafana then always groups by alert name: one email per alert | The policy groups them into one email |
| For the monitoring server: an alarm on EC2's status checks | Built in, no heartbeat | Sees the machine only, not a stopped Grafana; a server that never started reports nothing | The heartbeat covers the machine and everything on it |
| An alarm on missing lines in Grafana's log | No second topic | Grafana goes on writing while its messages are refused | The heartbeat is sent the way an alert is |
| Switching the alarm off in the evening with a schedule | No clock in the formula | Two schedules and a role more; an alarm that already rings mails nothing when it is switched on again | The formula knows the hours |
| A composite alarm with the hours as a second alarm | Each part is easy to read | $0.50 a month, for the same emails | One alarm can do both |
| A service outside AWS that waits for the heartbeat | Also notices a failure of AWS itself | One more account and a secret address; data leaves the network | CloudWatch doesn't run on the server it watches, which is enough here |

## Consequences
- **Cost:** 6 of the 10 free alarms and 1 metric of their own (10 are free, together with the servers' figures of [ADR-0009](0009-metrics-prometheus-grafana.md)); events of AWS services and the few emails are free. The
  heartbeat is about 16,000 messages a month, of 1 million free ones.
- **An OK can follow a crash:** a restart fills the burst credit up and makes reads fast, so both alarms report a recovery. The runbooks say
  how to tell.
- **The slow reads alarm can be late:** it would have come 2 to 39 minutes before the crashes, before CloudWatch's own delay of a few minutes.
  The burst credit is the early one.
- **The processor alarm says "slow", not "about to crash":** in the 6 crashes the processors were at most 40 % busy, waiting for the disk.
- **The limits fit this instance size and this disk.** A larger instance has another baseline and needs a new look.
- **Grafana's alerts depend on the monitoring server.** When it is down, they are silent; the CloudWatch alarms are not, and one of them
  reports the silence.
- **The heartbeat's hours are in UTC,** which CloudWatch counts in, and right in winter. From the change to summer time on, both must be one
  less (`heartbeat_hours`), else the alarm rings every evening at about 19:15.
- **The way from the topic to the mailbox isn't watched:** the alarm uses the same one as every alert.
- **One rule in Grafana always shows as firing.** Its text says that this is no problem.
- **No email outside the working hours,** not even a recovery: if an alert ends after 19:00, the email about its end may never come.
- **An email at most every 5 minutes,** holding everything that fires, and what ended in the last 15 minutes. An alert that begins shortly after
  another one is therefore mailed up to 5 minutes later.
- **Every change of the files restarts Grafana and Prometheus.** For about a minute nothing is evaluated.
- **Changed routes hold from the second minute after Grafana's start:** it begins with those it saved last. So the very first heartbeat, whose
  route was new, was mailed once.
- **Not seen by these alerts:** charged CPU credits, and maintenance falling behind. Slow means slow inside the app: the way to the user is
  not measured.
- **The app's alerts are quiet for 10 minutes after the database is back.** A new problem in those minutes is reported up to 10 minutes later.
- **A kind of answer the app hasn't given before counts from its second collection:** its counter starts with it, and `rate()` doesn't see
  that first step. A burst of errors shorter than 15 seconds is missed; errors that go on, which the alert is about, are not.
- **A stopped exporter gives two alerts:** `targets-down` names the exporter, `db-down` says that nothing is known about the database.
- **A refused login counts from 2 December on:** the log carries the error code only since then.
- **The email comes from AWS** and names the account and the instance; it goes to one private address.

## Validation
### The instance
- Module tests with a mocked provider, 13: every alarm watches this instance with two 5-minute values; the limits are in the units of
  the metrics (percent, seconds, bytes); alarm and recovery both go to the topic, with the right runbook; missing values change nothing;
  the rule matches this event of this instance only; the email's lines are quoted as EventBridge needs them; the role may send to the
  topic only; limits in the wrong unit are refused. Refused logins: the filter counts each `FATAL` line of class 28 in the PostgreSQL log
  once, the alarm watches the filter's own metric, more than 5 in one 5-minute period, no value counts as none, a limit of 0 is refused;
  the database module hands on the PostgreSQL log group, not the other one.
- Script tests ([`test_names_match.py`](../../scripts/tests/test_names_match.py)): the topic has the name that `00-bootstrap` gives it, and the
  runbook of every alert exists and names it.
- 28 deliberate mistakes, each planted alone in a copy, all caught: a wrong dimension or metric name, a limit in the wrong unit or
  direction, one value instead of two, the alarm or the recovery not sent, missing values counted as healthy, another event ID or any
  instance, the email's lines escaped, a role that may do more or that any rule may use, no boundary, another topic, a missing runbook.
- The alarms' rules replayed over the metrics of 24 November to 11 December (1,906 values), with CloudWatch's way of evaluating them:

  | | Alarms | Before a crash | On a healthy day |
  |---|---|---|---|
  | Burst credit | 7 | all 6 crashes, 17 to 62 minutes ahead; once the night stop came first | 0 |
  | Slow reads | 7 | all 6 crashes, 2 to 39 minutes ahead; once the night stop came first | 0 |
  | Free storage | 0 | | 0 |

  Each alarm recovered once; none flapped.
- The processor alarm's rule replayed over 24 November to 24 December (3,178 values): median 5 %, highest 55.8 % (the data load). No alarm with any
  limit from 50 to 80 %, one with 40 %. 7 deliberate mistakes in it, all caught.
- The alarm on the monitoring server's disk replayed over 24 and 25 December (165 values, 25.2 to 25.5 %): no alarm. Module test: it watches
  the root disk of this server only, two values above the limit, and missing values change nothing.
- In the account, the processor alarm caused on purpose: two sessions ran an empty loop, and the processors were 99 % busy. The alarm fired
  11 min 27 s after the start, on two values of 88 and 99 %. The load ended 16 s later, and the alarm was over 3 min 44 s after that, on a value
  of 67 %; the topic delivered both emails. Meanwhile the shop answered 1,220 requests without an error, with a median of 19 ms (4 ms
  before) and 222 ms for the slowest. No other alert fired. The test used up the 18 CPU credits that were left and borrowed about 3 more, of which
  none had been charged when it ended.
- The rule's pattern checked by EventBridge itself (`aws events test-event-pattern`): it matches the event and the test source, and not the
  daily stop and start, MySQL's version of the event (0403) or another database.
- In the account, after the apply: the three alarms read real values (burst credit 99 %, reads 0.7 to 1.0 ms, 12.7 GB free). Each was set to
  ALARM by hand and went back to OK on its own values after 9 to 72 seconds; a test event went through the rule, its role and the topic.
  Every email arrived, 7 of 7; the topic reports no failed delivery, the rule no failed call.
- The real limits of the disk's three alarms (burst credit, reads, storage) were not crossed on purpose: that would mean driving the database
  close to a crash. The replay stands for them.
- The refused logins' pattern tried by CloudWatch itself (`aws logs test-metric-filter`) on one line of each kind: it counts a wrong
  password, an unknown login and a connection without TLS, and not the `DETAIL` line, a client port 28000 or a statement's text.
  Replayed over the log since 1 December: 7 refused logins, at most 4 within 5 minutes, so no alarm.
- In the account, caused on purpose: 7 logins with a wrong password through the tunnel, within 89 seconds. The alarm fired 66 s after the
  6th, while its 5-minute period was still running, and was over 4 min 30 s after the last; the topic delivered both emails.
- 25 deliberate mistakes in this part (refused logins, deadlocks, autovacuum logging), each planted alone and restored, all caught: the
  `DETAIL` line counted, the other log group, two per line, another metric or an AWS namespace, average instead of sum, another limit or
  period, missing values keeping the state, no recovery email, another runbook, a limit of 0, the alarm not listed, autovacuum switched
  off, after a reboot or never logged, a deadlock rule with another runbook or job or speaking without data, a live test that causes no
  deadlock or changes its limit or window, runbooks that don't name their alert.

### The heartbeat
- Module tests with a mocked provider: the alarm counts the messages sent to the heartbeat's topic, per 5 minutes; it needs three empty
  periods; the formula gives 0 without messages in the working hours and no value at any other time; alarm and recovery go to the topic with
  the emails; the server's role may publish to these two topics only.
- Script tests ([`test_alerts.py`](../../scripts/tests/test_alerts.py)): the heartbeat always fires, reaches its own topic only, comes more
  than once in each of the alarm's periods, and doesn't report its end; every alert reaches the emails; the alarm's hours are the servers'
  schedule in UTC; nobody subscribes to the topic; Grafana gets every address its contact points name.
- The alarm's formula, taken from Terraform's plan, over real figures of 9 to 22 December that come once a minute while the server runs: 144
  values on every working day (07:00 to 18:55), none at night or on a weekend, and no alarm. Over a topic that has never sent anything: an
  alarm after 15 minutes.
- 64 deliberate mistakes in this part, each planted alone in a copy, all caught: a heartbeat with the alerts' folder or the banner's label, one
  that goes on without Prometheus, comes too rarely, is mailed, or reports its end; alerts sent to the silent topic; an address Grafana doesn't
  get; a subscriber; a right to any topic; delivered messages instead of sent ones, an average, a single empty period, a limit of 0, no figures
  not counted as silence; Berlin's hours, a Saturday, an evening counted as silence or as a heartbeat; no email, no link, another runbook; a
  morning check that doesn't know the alarm; a live test that shortens the heartbeat.
- The workflow [`alerts`](../../.github/workflows/alerts.yml) runs the heartbeat at the servers' own times. Its first run: 12 heartbeats, each
  60 s after the one before, while all nine alerts fired and recovered. Without Prometheus none came any more, and `db-down` was mailed. They
  were back 39 s after Prometheus' start, and 37 s after a restart of Grafana, which sent no email.
- After the apply, Grafana started with all 10 rules and a heartbeat arrived every 60 s. The alarm was OK a minute after it was made.
- In the account, caused on purpose on 22 December: Grafana stopped at 16:00:02, and the alarm fired at 16:15:21, 15 min 19 s later. It was
  started at 16:18:37; the first heartbeat came 33 s after that, and the alarm was over at 16:20:21. Both emails were delivered, and Grafana's
  start sent none.

### Inside the database, the app, and the monitoring's sources
- The limits replayed over the app's log of 1 to 11 December. After the morning starts, requests failed for want of a connection in the two
  heavy load tests only (up to 282 a minute), and so did statements at the time limit (19 and 10). `app-no-connection` and
  `db-statement-timeouts` would each have fired twice, and never on a normal day.
- The answers' limits replayed over the app's log of 2 to 14 December, outside the morning starts and the load tests: 533,188 answers in
  1,193 five-minute windows, at most 0.2 % of a window over 0.5 s (4 windows had one such answer), and not one 5xx answer. In the three
  heavy load tests 5 to 92 % of a window's answers were slow and 68 to 1,232 were server errors: `app-slow` and `app-errors` would have
  fired in each, and on no other day. After the morning starts of 2 to 4 December up to 72 % of the answers were slow, while requests
  waited 5 s for a connection to a database that was starting.
- Script tests ([`test_alerts.py`](../../scripts/tests/test_alerts.py)): every rule compares its own query with its limit and asks for a metric,
  its labels, a job and error kinds that exist; the slow answers are counted at a step of the app's histogram; every source that sends to
  Prometheus is watched, also when it sends nothing; the answers' alerts wait for the database longer than their window, on the servers
  and in the live test; the live test runs when a file it reads changes; every rule reaches the topic, firing and recovered; the quiet hours fit the servers' schedule; every
  runbook exists and names its alert; no account number and no key in the files; the server's script refuses an answer without an account.
- Module tests with a mocked provider: the role may publish to this topic only; both files and the script are in the monitoring server's
  document and not in the app server's; a full address is refused as the topic's name.
- 38 deliberate mistakes, each planted alone in a copy, all caught: a missing error kind, another metric or job, a limit on the wrong query,
  silence without data, no or wrong quiet hours, a recovery not sent, a file not shipped, a role that may do more, the address in the file,
  and a live test that would look away.
- 24 more for the app's answers and the sources, all caught: a histogram step the app doesn't have, or the app's histogram losing it; a
  label, a metric or a job renamed; an alert that doesn't wait for the database, or not long enough; a source not noticed when it answers
  0 or sends nothing; a new source nobody watches; another runbook, folder or condition; speaking without data; a live test that doesn't
  cause an alert, stops only one kind of source, changes a limit, waits too briefly for the database, collects as nobody does on the
  servers, or doesn't run when Alloy's file changes.
- The workflow [`alerts`](../../.github/workflows/alerts.yml) runs the servers' rules, images and settings with a real database at every change,
  and causes each failure: slow answers (a lock that holds the reads of a table for 2 s at a time), connections used up, the app locked
  out, statements stopped, a transaction left open, the database stopped, and the sources stopped: the app (Alloy reports it down) and
  Alloy itself (nothing arrives). Alloy runs with the app server's file, and sends to Prometheus as there.
  It reads the emails from a stand-in for the topic. Only times are shortened, never a limit (a script test checks that); the one
  limit that is itself a time is 10 seconds instead of 5 minutes. A deadlock is caused with two transactions that each wait for the other's
  advisory lock, so that no row is touched; a script test checks that the workflow causes every rule.
  Its first full run: the 5 rules quiet at the start; the four that need the database up fired after 119 s and came in one email, and were
  over 57 s later; `db-down` fired after 60 s and was over 45 s later, with no other alert, although the app failed 2,146 requests. 5 emails,
  none twice. With the deadlock added, 6 rules: the five that need the database up fired after 118 s in one email and were over 57 s
  later; `db-down` fired after 59 s and was over 45 s later; the app failed 2,164 requests; 5 emails, none twice.
  With the app's answers and the sources, 9 rules: all quiet at the start; `app-slow` fired after 35 s of slow answers; the seven that need
  the database up had all been mailed 83 s after the app was locked out, and were over 55 s later; `db-down` fired after 60 s and was over
  45 s later, with no other alert, although the app failed 2,146 requests; the app stopped: `targets-down` named `shop` after 44 s, over 59
  s after its start; Alloy stopped: it named `node` after 60 s, over 60 s after its start. 9 emails, none twice, none with a problem. The
  first try of this test stopped before any alert: Alloy refused a 5-second interval with its own time limit of 10 seconds and started
  nothing. It gets 4 seconds now, and a script test checks every scrape's limit against its interval.
- The banner's level: its rules are tried unchanged on 8 made-up courses of alerts, among them one failure that fires all four alerts (one
  incident), the same alert again and again within 5 minutes (one incident), three incidents within an hour (level 2) and three in more than
  an hour (level 1). 34 deliberate mistakes in the rules, the labels and the files that connect Grafana and Prometheus, all caught.
  In the live test the level was 1 while the alerts fired and 0 again with the last email; `db-down` reached Prometheus and gave no banner;
  the whole run counted as one incident, although all four alerts had fired; Grafana's own history showed `app-slow` too. 10 emails, none twice.
- In the account, caused on purpose:

  | Cause | Alert | Fired | Over |
  |---|---|---|---|
  | One transaction of 10 minutes (`select pg_sleep(600)` from DBeaver) | `db-long-transaction` | 5 min 29 s after it began | 29 s after it ended |
  | A load test, read-heavy, 5 requests a second for 5 minutes: 200 to 270 requests a minute refused | `app-no-connection` | about 4 min after the first refusal | about 2 min after the load |
  | Two sessions taking the advisory locks 101 and 102 in opposite order: PostgreSQL ended one (`40P01`) | `db-deadlocks` | 46 s after the deadlock | about 11 min after it (the rule looks back 10 minutes) |

  Each was mailed once when it fired and once when it was over; the topic delivered 6 of 6. In the same load test
  `db-statement-timeouts` stayed quiet, rightly: 5 statements were stopped, and the rule wants more than 5. `db-down` stayed quiet too: some
  of the exporter's extra connections timed out, its kept connection, which `pg_up` reports, did not.
- After the apply that brought the app's and the sources' rules, Grafana started with all 9 and sent nothing: the app, the app server and
  the exporter all report.
- After the apply that brought the banner's level, Grafana started with both places for its states (`multi-backend mode`) and all 9 rules;
  Prometheus worked out the three figures without an error, and the level was 0. No email was sent.
- On the first morning start with the rules, `db-down` fired while the database was still starting and was over when it answered, about
  2 minutes later. No email: the quiet hours held. Nothing was mailed in the days after the tests.
- Not caused on the real database: `db-connections-high` (59 connections would strain its 1 GB of memory) and a stopped database in
  working hours (a reboot is over in 20 to 24 seconds, too short for the rule; a stop takes the app away for longer). The workflow
  stands for them.

## Outcome and further improvements
The database instance reports by email before it crashes, and Grafana reports when the database or the app's way to it fails, each with the
steps to follow; so do refused logins and deadlocks, slow answers, server errors, and a source of the monitoring that stops. When Grafana
itself falls silent, CloudWatch says so. Recommended next: alerts on the memory and the disk of the monitoring and the NAT server, whose figures
are in CloudWatch ([ADR-0009](0009-metrics-prometheus-grafana.md)), and on the maintenance of the large tables once it is scheduled.
