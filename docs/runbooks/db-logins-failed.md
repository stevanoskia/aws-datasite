# Runbook: logins to the database are refused

- **Trigger:** CloudWatch alarm `aws-datasite-db-logins-failed`: more than 5 logins refused within one 5-minute period, counted in the
  PostgreSQL log (`FATAL` lines with an error code of class 28)
- **Severity:** warning; critical if the login or the address is unknown

## What it detects
PostgreSQL refused a login: a wrong password (`28P01`), a login that doesn't exist, or a connection without TLS (`28000`). Only machines
inside the VPC reach the database: the app server (the app, and people's tunnels) and the monitoring server (the exporter). So it is a
program or a person with an old password, or somebody inside the network trying passwords.

## Why this threshold
Since the log carries the error code (2 December), 7 logins were refused, all `dbadmin` from DBeaver right after the weekly change of the
master password: 4 within 83 seconds, and 3 within 35 seconds. More than 5 within 5 minutes is more than a person typing again. The app
with a wrong password tries every few seconds and crosses it within a minute, the exporter every 30 seconds within a few minutes; they
also fire
[app-no-connection](app-no-connection.md) or [db-down](db-down.md), and this alarm names the cause.

An upgrade of the database can come close: after the restart to 18.7, RDS refused the app 5 times within 6 seconds (`28000`, "no
pg_hba.conf entry"), most likely until it had loaded its own configuration. That is one short of the alarm. If it fires right after an
upgrade and goes back to OK by itself, this is the likely cause.

## Investigation steps
1. Which login, from which address (single-line commands; they only read):
   ```powershell
   aws logs tail /aws/rds/instance/aws-datasite-db/postgresql --since 30m --filter-pattern "%:28[0-9A-Z]{3}:.*:FATAL:%"
   aws ec2 describe-instances --filters Name=private-ip-address,Values=<address> --query "Reservations[].Instances[].Tags[?Key=='Name'].Value" --output text
   ```
   Each line has the client's address and port, then `login@database`, the error code and the message. Or Grafana
   (`.\scripts\tunnel.ps1 grafana`), dashboard *Database log*, "Refused logins".
2. Sort it by login:
   - **`dbadmin`:** the master password changes every 7 days (secret managed by RDS); a tool still has the old one.
   - **`shop_app` or `shop_monitor`:** the password in the program's secret no longer matches the login's.
   - **Another login, or an address that is no server of the project:** nobody in this project uses it.

## Fix / mitigation
- **`dbadmin` from a tool:** copy the current password from the secret again, and paste it into the tool.
- **`shop_app` or `shop_monitor`:** set the password again with `db/set_app_password.py` (`--role shop_monitor` for the exporter), as in
  [ADR-0006](../adr/0006-application-database-login.md) and [db-down](db-down.md).
- **Unknown:** treat it as an attack from inside. Who had sessions on the servers (`StartSession` in CloudTrail); change the master password
  (`aws secretsmanager rotate-secret` on the RDS-managed secret); look at the security groups of the database.

## Recovery check
No new lines. The alarm goes back to OK within about a minute after the 5-minute period with the refused logins has ended, and the OK
email comes.

## Tested
| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-14 | The filter replayed over the log since 1 December | not at all | | 7 refused logins, at most 4 within 5 minutes, so no alarm is right |
| 2026-12-14 | The filter tried by CloudWatch on one line of each kind (`aws logs test-metric-filter`) | | | Counts a wrong password, an unknown login and no TLS; not the `DETAIL` line, a client port 28000 or a statement's text |
| 2026-12-14 | 7 logins with a wrong password through the tunnel, within 89 seconds | 66 s after the 6th | 4 min 30 s after the last | One email when it fired, one when it was over. CloudWatch didn't wait for the end of the 5 minutes: it fired while they were still running |
