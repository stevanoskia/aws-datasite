# Runbook: monitoring lost a source

- **Trigger:** Grafana rule `targets-down`: Prometheus has had no figures from a source for 2 minutes. One alert for each source; the
  email names it:
  - `shop`: the app, collected by Alloy on the app server
  - `node`: the app server itself (CPU, memory, disk), collected by Alloy
  - `postgres`: the database exporter on the monitoring server
- **Severity:** warning: the shop may be fine, but the dashboards and the alerts about this source are blind

## What it detects
Either the source doesn't answer the one who collects it (`up` is 0), or nothing about it arrives at all for a minute: Alloy has
stopped, or the app server is off or out of reach. Prometheus itself isn't watched by this rule: when it is gone, no rule gets an
answer, and [db-down](db-down.md) says so.

## Why this threshold
Each source is collected every 15 or 30 seconds. A deploy stops the app for about 2.4 seconds, a changed file restarts a container for a
few seconds: at most one collection is missed. 2 minutes are longer than any of that, and short enough to know before somebody needs
the figures. In the first minutes after the morning start the sources come up one after the other; no email is sent before 07:10.

## Investigation steps
1. Which source: the email's line names it.
2. Is the server running and reachable? (single-line commands; they only read)
   ```powershell
   aws ssm describe-instance-information --query "InstanceInformationList[].[ComputerName,PingStatus,LastPingDateTime]" --output table
   ```
3. By source:
   - **`shop`:** is the app running? The latest runs of the `app` and `redeploy` workflows; its log:
     `aws logs tail /datasite/app --since 30m`. If the app answers users but not Alloy, look at Alloy (next point).
   - **`node`** (and `shop` with it): Alloy's log: `aws logs tail /datasite/agents --since 30m --log-stream-names alloy`.
   - **`postgres`:** the exporter's log: `aws logs tail /datasite/obs --since 30m --log-stream-names postgres-exporter`. Without the
     exporter nothing is known about the database, so [db-down](db-down.md) fires too.

## Fix / mitigation
- **The app:** deploy it again with the `redeploy` workflow ([deployment.md](../deployment.md)).
- **A container on a server (Alloy, the exporter):** run the server's association once more, which starts its containers again
  (with an administrator's login; the association is `datasite-app-stack` or `datasite-obs-stack`):
  ```powershell
  aws ssm start-associations-once --association-ids (aws ssm list-associations --association-filter-list key=AssociationName,value=datasite-obs-stack --query "Associations[0].AssociationId" --output text)
  ```
- **The server is off in working hours:** start it, then look at its schedule ([ADR-0004](../adr/0004-servers-and-automatic-stop.md)).

## Recovery check
The source's figures arrive again (dashboard *Servers* or *Service* shows new values), and the OK email comes about 2 minutes later.

## Tested
The workflow `alerts` stops the app, and then Alloy, whenever the rules change, with shorter times, and reads the emails
([ADR-0013](../adr/0013-database-alerts.md)).

| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-14 | Workflow `alerts`, shortened times: the app stopped, so Alloy reports it down | 44 s | 59 s after the app's start | The email's line named `shop` |
| 2026-12-14 | Workflow `alerts`, shortened times: Alloy stopped, so nothing arrives from the app server | 60 s | 60 s after Alloy's start | The email's line named `node`; `shop` stayed quiet, the second app still reported |
| 2026-12-14 | The apply to the servers | | | Not fired in the minutes after Grafana's start: the app, the app server and the exporter all report |
