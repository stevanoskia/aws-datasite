# Runbook: the database ran critically low on memory

- **Trigger:** EventBridge rule `aws-datasite-db-memory-critical`: RDS event `RDS-EVENT-0404`, "A database workload is causing the system to run
  critically low on memory. ... RDS automatically set the value of shared_buffers"
- **Severity:** critical: the database has just restarted

## What it detects
The database crashed and came back, RDS saw that its memory had nearly run out, and halved PostgreSQL's cache (`shared_buffers`) to leave
more room. There is no recovery email: the event is a report, not a state.

## Why this event
- RDS wrote it 4 times between 27 November and 1 December 2026, each time in the same minute as the end of a crash recovery. Two more
  crashes in those days came without it, so it doesn't report every crash.
- It is matched by its ID. Its category ("notification") also holds the stop and start of every day, and the events "recovery" and
  "restarted" are part of every morning's start.

## Investigation steps
1. Is the database back? Grafana (`.\scripts\tunnel.ps1 grafana`), dashboard *Errors*: "Database reachable", and no new
   `database_unreachable`.
2. The hour before: dashboard *Database*, "Disk burst left" and "Memory of the database server". The emails of
   [db-disk-burst-low](db-disk-burst-low.md) and [db-reads-slow](db-reads-slow.md) should have come first; their steps find the statement.
   If they didn't come, the cause is another one: a single statement with large sorts or hashes ("Connections by state", plans in
   *Database log*).
3. What is the cache now?
   ```sql
   show shared_buffers;  -- normal: 183496kB; after this event about half
   ```

## Fix / mitigation
- Remove the cause first (the runbook of the disk burst credit).
- **The halved cache:** RDS sets it outside the parameter group, so Terraform shows no change. After the next restart it was back at its normal
  size (seen on 1 December 2026). Until then every measurement is made under other conditions: don't compare them.

## Recovery check
The app answers again, `show shared_buffers` is back at 183496kB after the next start, and no further event comes.

## Tested
| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-11 | The rule's pattern checked by EventBridge (`aws events test-event-pattern`) | | | Matches the event and the test source; not the daily stop and start, MySQL's event (0403) or another database |
| 2026-12-11 | A test event with the source `datasite.test` (`aws events put-events`) | at once | no recovery email by design | The email arrived as text, with the event's message and this runbook |
