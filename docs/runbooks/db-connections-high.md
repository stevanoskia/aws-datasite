# Runbook: the database's connections are nearly used up

- **Trigger:** Grafana rule `db-connections-high`: more than 80 % of the connections that logins may open are in use for 2 minutes (59 or
  more of 73)
- **Severity:** warning; at 100 % critical: nobody gets in any more

## What it detects
The database accepts 78 connections, 5 of them reserved ([ADR-0007](../adr/0007-application.md), "Connection budget"). Something opens more and
more of them, or doesn't close them. Each also takes memory, of which the instance has 1 GB.

## Why this threshold
Normal are fewer than 10: the app 2 to 4, the exporter 1 or 2, Grafana up to 2 while somebody looks at its database panels, AWS 2, and a person's tool a few. The most ever seen were 14, in a load test with
the app's earlier, larger pool. So 59 is no peak, it is a fault, and the remaining 14 leave time to look.

## Investigation steps
1. Grafana (`.\scripts\tunnel.ps1 grafana`), dashboard *Database*: "Connections by login" (whose?) and "Connections by state" (idle or busy?).
2. In the database (`.\scripts\tunnel.ps1 db`):
   ```sql
   select usename, application_name, client_addr, state, count(*), min(backend_start) as oldest, max(state_change) as last_active
   from pg_stat_activity where backend_type = 'client backend'
   group by usename, application_name, client_addr, state order by count(*) desc;
   ```
3. Tell the causes apart:
   - **`shop_app`, more than 4:** more than one app container runs, or the pool's size was changed (last deploys).
   - **`dbadmin`:** a person's tool or script. This login is the only one without a limit of its own.
   - **Many `idle in transaction`:** [db-long-transaction](db-long-transaction.md).

## Fix / mitigation
- End the idle ones of the login that has too many:
  ```sql
  select pg_terminate_backend(pid) from pg_stat_activity
  where usename = '<login>' and state = 'idle' and state_change < now() - interval '5 minutes';
  ```
- Then stop what opens them, else they come back: close the tool, or deploy the previous version ([deployment.md](../deployment.md)).
- **Nobody gets in at all:** stop the app's container or the tool; if that doesn't help, restart the instance. It cuts every connection.
- Don't raise `max_connections`: memory runs out first.

## Recovery check
"Connections in use" is back below 10, and the OK email comes.

## Tested
The workflow `alerts` uses up the connections of a real database whenever the rules change, with shorter times, and reads the emails
([ADR-0013](../adr/0013-database-alerts.md)).

| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-11 | Workflow `alerts`, shortened times: connections used up | 119 s, one email with three other alerts | 57 s | Not caused on the real database: 59 connections would strain its 1 GB of memory |
