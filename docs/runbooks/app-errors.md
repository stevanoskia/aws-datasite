# Runbook: the app answers with server errors

- **Trigger:** Grafana rule `app-errors`: more than 2 % of the app's answers in the last 5 minutes were server errors (status 5xx), for
  2 minutes, while the database has answered for at least 10 minutes
- **Severity:** critical: these users get an error page or an error answer

## What it detects
The app fails requests, for any reason: an error in its code (500), no database connection (503), a statement stopped by the time
limit (504). The last two have their own alerts, [app-no-connection](app-no-connection.md) and
[db-statement-timeouts](db-statement-timeouts.md), which name the cause; this one also catches what they don't. `/health` and
`/metrics` don't count. Right after the database was away, [db-down](db-down.md) speaks and this alert stays quiet.

## Why this threshold
- Counted from the app's log from 2 to 14 December 2026: outside the morning starts and the three heavy load tests, not one 5xx answer.
  In the load tests there were 68 to 1,232 a window of 5 minutes.
- 2 % is 9 of the 450 answers that the background traffic gets in 5 minutes. A single failed request stays far below it.
- 10 minutes of a database that answers: every morning the app fails 160 to 250 requests while the database starts. That is the
  start, not a broken app.

## Investigation steps
1. Grafana (`.\scripts\tunnel.ps1 grafana`), dashboard *Errors*, "Error answers per minute, by kind". The kind names the cause:
   - `internal_error`: an error in the app's code. Step 2.
   - `database_unreachable`, `pool_exhausted`, `login_failed`, `connection_lost`, `connection_limit_*`: see
     [app-no-connection](app-no-connection.md).
   - `statement_timeout`: see [db-statement-timeouts](db-statement-timeouts.md).
   - `transaction_conflict`, `database_resources`: the database refused or ended a transaction; *Database log*, "Warnings and errors
     by code".
2. One failed request in detail: "Latest requests the app could not answer (5xx)", then a click on its request ID: its steps, the failed one
   marked, and everything the app wrote about it. For an `internal_error` that holds the exception with its traceback.
3. Did it start with a deploy? Latest runs of the `app` and `redeploy` workflows; the version is in every line of the app's log.

## Fix / mitigation
- **Since a deploy:** deploy the previous version ([deployment.md](../deployment.md)), then fix the code with a test that shows the error.
- **No connection, or statements stopped:** the runbook of that alert.
- **A load test:** it ends by itself (at most 50 minutes).

## Recovery check
"Server errors (5xx), share of all requests" on the dashboard *Service* is back at 0. The OK email comes once the errors have left the
5-minute window.

## Tested
The workflow `alerts` locks the app out of the database whenever the rules change, with shorter times, and reads the emails
([ADR-0013](../adr/0013-database-alerts.md)).

| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-14 | The rule replayed over the app's log since 2 December | | | Fires in each of the three heavy load tests, never on a normal day or after a morning start |
| 2026-12-14 | Workflow `alerts`, shortened times (a window of 30 s instead of 5 min): the app locked out of the database | within 83 s | 55 s | Mailed later than the alerts that began before the lockout. Quiet while the database was stopped later, although the app failed 2,146 requests |
