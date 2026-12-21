# Runbook: the database's disk burst credit runs out

- **Trigger:** CloudWatch alarm `aws-datasite-db-disk-burst-low`: `EBSByteBalance%` (RDS) below 30 for two 5-minute values in a row
- **Severity:** critical: the early warning before a crash

## What it detects
The instance may read and write about 11 MB/s on its disk without limit (`t4g.micro` baseline). Anything above that uses up a credit.
When the credit is gone, the disk is held at the baseline, every read waits, and statements pile up until the database
crashes. The cause is almost always a query that reads a large table in full, again and again.

## Why this threshold
The alarm's rule was replayed over the values of 24 November to 11 December 2026. In that time the database restarted by itself
6 times; each time the credit had run out before:

| Day (UTC) | Credit below 30 % for 10 min | Database restarts by itself | Warning |
|---|---|---|---|
| 27 Nov | 15:30 | 16:03 | 33 min |
| 30 Nov | 06:50 | 07:29 | 39 min |
| 30 Nov | 11:55 | 12:47 | 52 min |
| 30 Nov | 13:50 | 14:44 | 54 min |
| 30 Nov | 17:10 | no: stopped for the night at 18:06 | |
| 1 Dec | 06:50 | 07:07 | 17 min |
| 1 Dec | 09:40 | 10:42 | 62 min |

Since the background traffic reads no large table any more (1 December, 11:14), the credit stayed at 99 %, and at 80 % in two load
tests: no alarm. A limit of 50 % would have warned 5 to 35 minutes earlier, but leaves a load test little room.

## Investigation steps
1. Grafana (`.\scripts\tunnel.ps1 grafana`), dashboard *Database*: "Disk burst left" (how fast it falls) and "Disk: read and written"
   (more than 11 MB/s?).
2. Dashboard *Database log*: "Slow statements, by name" and "Latest slow statements, with their plans". Look for `Seq Scan` on
   `orders`, `order_items`, `events`, `customers`, `payments` or `reviews`. Dashboard *Queries*, "Heaviest statements": sort by the pages
   read from disk.
3. In the database (`.\scripts\tunnel.ps1 db`):
   ```sql
   -- running now, longest first
   select pid, usename, application_name, now() - query_start as running, wait_event, left(query, 120) as query
   from pg_stat_activity
   where state <> 'idle' and backend_type = 'client backend' and pid <> pg_backend_pid()
   order by query_start;

   -- what read the most from disk since the statistics were reset
   select calls, shared_blks_read * 8 / 1024 as mb_read, shared_blks_read * 8 / 1024 / greatest(calls, 1) as mb_per_call,
          left(query, 120) as query
   from pg_stat_statements order by shared_blks_read desc limit 10;
   ```
4. Tell the causes apart: a load test is running (dashboard *Load test*; workflow `loadtest`), one long statement of a person
   or a tool (`application_name`), or the app itself after a deploy (the traffic's mix or a query changed).

## Fix / mitigation
- **One statement:** `select pg_cancel_backend(<pid>);`
- **Load test:** it ends by itself (at most 50 minutes). If the credit won't last, cancel its statements as above.
- **The app or the background traffic:** deploy the previous version ([deployment.md](../deployment.md)), then give the query an index
  or take it out of the background traffic ([ADR-0010](../adr/0010-traffic-generator.md)).
- Restarting the database fills the credit up, but cuts every connection; the cause starts again at once.

## Recovery check
Reads fall below 11 MB/s, "Disk burst left" rises, and the OK email comes with the first value at 30 % or more.

**An OK can also mean that the database crashed:** a restart fills the credit up. If "Disk burst left" jumps to 99 % instead of rising
slowly, look at "Database reachable" on the dashboard *Errors* and at the events of the instance in the RDS console.

## Tested
| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-11 | The rule replayed over the metric's history | 10 min below 30 % | first value above | 7 alarms and 7 recoveries, table above; never since 1 December |
| 2026-12-11 | Status set to ALARM by hand (`aws cloudwatch set-alarm-state`) | at once | 72 s, on real values | Both emails arrived. Tests the way to the email, not the limit |
