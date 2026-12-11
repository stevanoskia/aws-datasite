# ADR-0013: Alerts about the database instance

## Context
- The database restarted by itself 6 times between 27 November and 1 December 2026. Nobody was told; the crashes were found by
  reading the RDS events later.
- The same thing came before each of them: the disk's burst credit was used up, and reads became about 20 times slower. On 1 December the
  database log showed why: the background traffic read large tables in full ([ADR-0010](0010-traffic-generator.md)), and the waiting
  statements piled up in 1 GB of memory.
- The dashboards ([ADR-0009](0009-metrics-prometheus-grafana.md)) show all of this, but only to somebody who is looking.
- An alert is useful only if it comes early enough, stays quiet on healthy days, and says what to do.

## Decision
**CloudWatch and EventBridge watch the database instance and send an email through the existing SNS topic.**
Code: module [`db-alerts`](../../terraform/modules/db-alerts/main.tf), used by [`live/20-data`](../../terraform/live/20-data/main.tf).

| Alert | Fires | Runbook |
|---|---|---|
| `aws-datasite-db-disk-burst-low` | burst credit below 30 % for 10 minutes | [db-disk-burst-low](../runbooks/db-disk-burst-low.md) |
| `aws-datasite-db-reads-slow` | a read takes more than 10 ms on average for 10 minutes | [db-reads-slow](../runbooks/db-reads-slow.md) |
| `aws-datasite-db-storage-low` | less than 4 GB free for 10 minutes | [db-storage-low](../runbooks/db-storage-low.md) |
| `aws-datasite-db-memory-critical` | RDS reports "critically low on memory" (`RDS-EVENT-0404`) | [db-memory-critical](../runbooks/db-memory-critical.md) |

- **Evaluated by AWS, not by Grafana:** these are facts about the instance that CloudWatch has anyway, and the alerts work when the
  monitoring server is stopped or broken.
- **Two values of 5 minutes in a row:** RDS sends the burst credit only every 5 minutes, and one bad value is no trend.
- **Missing values keep the state** (`treat_missing_data = ignore`): the instance sends nothing at night and while it recovers from a
  crash. Counting that as healthy would mail "recovered" in the middle of a crash; counting it as bad would fire every evening. So there
  are also no emails outside the running hours.
- **Both directions are mailed,** the alarm and the recovery. The email says in one sentence what is wrong and links the runbook.
- **The RDS event is matched by its ID.** Its category also holds the stop and start of every day.
- **The rule has its own role,** which may send to this topic only and which only this rule may use. The topic keeps AWS's default policy.
- **A second source, `datasite.test`:** nobody but AWS can send events as `aws.rds`, so the rule also accepts this one. A test event with
  it takes the whole way to the email.

## Alternatives considered
| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Grafana alert rules for the same values | One place for all alerts, as files in Git | Silent when the monitoring server is down; reads the same values from CloudWatch, only later | Grafana is for what CloudWatch can't see: inside PostgreSQL, and the app |
| Free memory below 80 MB, or swap above 150 MB | The crashes are about memory | Replayed: free memory never fell below 80 MB, not before the crashes of 1 December either; swap was above 150 MB for 1.5 to 3 hours on three days since then, mostly while all was well | They don't tell a crash from a healthy day |
| RDS event subscription to the topic | No rule, no role | Subscribes to whole categories: the stop and start of every day, and the recovery that is part of every morning's start | Several useless emails a day |
| Opening the topic to `events.amazonaws.com` in its policy | No role | Lets a whole AWS service in, and the topic is applied by hand in `00-bootstrap` | The role is narrower and stays in one stack |
| CloudWatch anomaly detection | No fixed limit | Learns from two weeks of history, which here holds the crashes; costs three metrics per alarm | Two known limits are enough |

## Consequences
- **Cost:** 3 of the 10 free alarms; events of AWS services and the few emails are free.
- **An OK can follow a crash:** a restart fills the burst credit up and makes reads fast, so both alarms report a recovery. The runbooks say
  how to tell.
- **The slow reads alarm can be late:** it would have come 2 to 39 minutes before the crashes, before CloudWatch's own delay of a few minutes.
  The burst credit is the early one.
- **The limits fit this instance size and this disk.** A larger instance has another baseline and needs a new look.
- **Not seen by these alerts:** the database down for another reason, connections, long transactions, errors in the app.
- **The email comes from AWS** and names the account and the instance; it goes to one private address.

## Validation
- Module tests with a mocked provider, 9: every alarm watches this instance with two 5-minute values; the limits are in the units of
  the metrics (percent, seconds, bytes); alarm and recovery both go to the topic, with the right runbook; missing values change nothing;
  the rule matches this event of this instance only; the email's lines are quoted as EventBridge needs them; the role may send to the
  topic only; limits in the wrong unit are refused.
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
- The rule's pattern checked by EventBridge itself (`aws events test-event-pattern`): it matches the event and the test source, and not the
  daily stop and start, MySQL's version of the event (0403) or another database.
- In the account, after the apply: the three alarms read real values (burst credit 99 %, reads 0.7 to 1.0 ms, 12.7 GB free). Each was set to
  ALARM by hand and went back to OK on its own values after 9 to 72 seconds; a test event went through the rule, its role and the topic.
  Every email arrived, 7 of 7; the topic reports no failed delivery, the rule no failed call.
- The real limits were not crossed on purpose: that would mean driving the database close to a crash. The replay stands for them.

## Outcome and further improvements
The database instance reports by email before it crashes, with the steps to follow. Recommended next: alert rules in Grafana for what
CloudWatch can't see (the database unreachable, connection errors, statement timeouts, long transactions, connections near their limit),
and alarms on charged CPU credits.
