# Runbook: the database doesn't answer

- **Trigger:** Grafana rule `db-down`: the database exporter can't reach the database (`pg_up` is 0), or sends nothing at all, for 2 minutes
- **Severity:** critical: the app answers 503 to everything

## What it detects
The monitoring server asks the database every 30 seconds. Either the database doesn't answer it, or the exporter or Prometheus doesn't run
and nobody knows. Both are worth an email: silence must not look like health.

While this alert fires, [app-no-connection](app-no-connection.md) stays quiet: the app's failures are the same problem.

## Why this threshold
- The two crashes of 1 December 2026 took the database away for a good 3 minutes each (07:07 and 10:42 UTC), so 2 minutes still catch
  one, though only just.
- One missed answer is no outage: a slow answer, or a restart of the exporter at an apply.
- Every morning the database needs up to 6 minutes after the servers' start. Emails therefore begin at 07:10 Berlin time.

## Investigation steps
1. Is it the database or the monitoring? Grafana (`.\scripts\tunnel.ps1 grafana`), dashboard *Errors*, "Database reachable":
   - **0, and "Error answers per minute, by kind" shows `database_unreachable` or `database_starting`:** the database is away. Go on with step 2.
   - **0, but the app answers:** only the exporter can't get in. Dashboard *Database log*, "Refused logins": `shop_monitor`?
   - **No data:** the exporter or Prometheus doesn't run. Their output is in the log group `/datasite/obs`.
2. What does AWS say? (Single-line commands; they only read.)
   ```powershell
   aws rds describe-db-instances --db-instance-identifier aws-datasite-db --query "DBInstances[0].DBInstanceStatus" --output text
   aws rds describe-events --source-type db-instance --source-identifier aws-datasite-db --duration 120 --query "Events[].[Date,Message]" --output table
   ```
   - `available` with "Recovery of the DB instance has started" in the events, later than the morning start (where it is normal): it crashed. Then
     [db-memory-critical](db-memory-critical.md) and [db-disk-burst-low](db-disk-burst-low.md) have the causes.
   - `stopped`, `stopping` or `starting` in working hours: somebody stopped it, or the schedule's start failed.
   - `storage-full`: [db-storage-low](db-storage-low.md).
   - `available` and no events: the way to it. Was a security group or a route changed? (last runs of the `infra` workflow)
3. Why did it go away? Dashboard *Database log*, the lines before the gap.

## Fix / mitigation
- **It crashed:** RDS restarts it by itself. Remove the cause, else it crashes again.
- **It is stopped:** start it (`aws rds start-db-instance --db-instance-identifier aws-datasite-db`), then look at its schedule
  ([ADR-0004](../adr/0004-servers-and-automatic-stop.md)).
- **The exporter's login is refused:** set its password again with `db/set_app_password.py --role shop_monitor`, then run the server's
  association once more ([ADR-0009](../adr/0009-metrics-prometheus-grafana.md)).
- **An infrastructure change:** revert the commit ([deployment.md](../deployment.md)).

The app needs no help: it keeps trying every 5 seconds and serves again by itself ([ADR-0007](../adr/0007-application.md)).

## Recovery check
"Database reachable" is 1, the app's error answers stop within seconds, and the OK email comes.

## Tested
The workflow `alerts` stops a real database whenever the rules change, with shorter times, and reads the emails
([ADR-0013](../adr/0013-database-alerts.md)).

| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-11 | Workflow `alerts`, shortened times: the database stopped | 60 s | 45 s | No other alert, although the app failed 2,146 requests |
| 2026-12-14 | The servers' morning start | at the first evaluation after Grafana's start, while the database was still starting | about 2 min, when the database answered | No email: the quiet hours last until 07:10 |
