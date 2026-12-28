# Deployment and recovery

How changes reach AWS, and how to go back. The reasons are in [ADR-0002](adr/0002-terraform-layout-and-state.md) (infrastructure) and
[ADR-0008](adr/0008-deployment.md) (app).

## What deploys what

| Change in | Pipeline | Approval | Result |
|---|---|---|---|
| `terraform/**` | [infra](../.github/workflows/infra.yml) | Every apply | The reviewed plan is applied |
| `app/**`, `db/**` | [app](../.github/workflows/app.yml) | Only if `db/migrations` changed | Test, build, (snapshot and migrate), deploy |
| `terraform/live/00-bootstrap` | None: applied by hand from the laptop | – | CI access itself |
| Any older version of the app | [deploy](../.github/workflows/deploy.yml), by hand | None | That version runs |
| The maintenance banner | [banner](../.github/workflows/banner.yml), by hand | None | Every page shows it, or the alerts decide again |

Nothing is deployed when a test fails: each job runs only if the one before it passed.

**Before a push:** the hook [`.githooks/pre-push`](../.githooks/pre-push) runs `scripts/check.ps1 -Quick`: the private-data scan
and the formatting checks, in seconds. The scan must run before the push, because the repository is public and only the
laptop has the real private values to look for. The pipeline runs all checks (`scripts/check.ps1`) after the push; a commit
that fails them is on `main` but is never applied or deployed, and the next commit fixes it. Running `scripts/check.ps1` by
hand gives the full result before a push (about 3 minutes on Windows).

**Following a push:** `python scripts/watch_runs.py` shows every run of the last commit with a progress bar, the time so far, the job
and step that runs, and when a job waits for an approval. The percentage compares each job with its median time in the last
5 successful runs of its workflow; the wait for an approval is not counted. It ends when the runs end (exit code 1 if one failed).

## The app

**Normal case:** push to `main`. About 3 minutes later the version runs, if the server is running (weekdays 07:00–19:00 Berlin time).

**What the deploy does on the server:** pull the image → check that the database has all migrations of this version → start it → check
`/health` (this version, database reachable) and a real query → on failure, start the previous version again.

**Results in the run's summary:**

| Exit code | Meaning | What to do |
|---|---|---|
| 0 | Deployed and healthy | – |
| 3 | The server is not running | Wait for its hours, or start it, then run the workflow again |
| 10 | The database lacks migrations of this version; nothing changed | Run the app workflow by hand with **migrate** |
| 11 | The database could not be checked; nothing changed | Check that the database is running |
| 12 | The server can't write the app's logs to CloudWatch; nothing changed | Check that the infrastructure apply made the log group `/datasite/app` and the server's right to write into it |
| 20 | The new version was unhealthy; the previous one runs again | Read the server's output (below), fix, push |
| 21 | Unhealthy, and no earlier version could be started: **the app is down** | Deploy a known good version by hand (below) |

**After the monitoring server was replaced:** deploy the running version again (below, with its own commit). The app gets the addresses of Prometheus
and of the trace store only when a version starts. Until then it shows no banner ([ADR-0014](adr/0014-banner.md)) and sends no traces
([ADR-0015](adr/0015-traces.md)).

### Announcing maintenance
```
gh workflow run banner.yml -f mode=maintenance
gh workflow run banner.yml -f mode=automatic
```
The first puts "The shop is under maintenance" on every page, for 12 hours at most; the second ends it, and the alerts decide again about
the banner ([ADR-0014](adr/0014-banner.md)). It is only a text: pages and orders go on working. Also in GitHub → Actions → **banner** → Run workflow,
where `automatic` is preselected. The name of each run says which of the two it was.

| Exit code | Meaning | What to do |
|---|---|---|
| 0 | Done; for `maintenance`: the bar was seen on a page | – |
| 3 | The server is not running | No visitor can load a page either |
| 15 | The running app doesn't show the bar; nothing changed | If it is up, its version is older than the switch, or was started before the switch existed: deploy it again |

### Going back to an older version
1. Find the commit of a version that worked (the app workflow's history, or `git log`).
2. GitHub → Actions → **deploy** → Run workflow → enter the full commit (40 characters).

Or from the command line:
```
gh workflow run deploy.yml -f tag=<commit>
```
Only commits that the app workflow has built can be deployed. The newest 20 images are kept.

### Renewing the base images
Both images start from a public one, `python` and `postgres`, pinned to one build. When Docker Hub has a newer build, the
[morning check](../scripts/morning_check.py) says `FINDING  Image scan` and prints it, for example `python:3.14-slim@sha256:…`.

1. Put the new digest into [`app/Dockerfile`](../app/Dockerfile). The one of `postgres` also stands in the four workflows that test against
   PostgreSQL; a test fails if a place is forgotten.
2. Push. The images are tested, built, scanned and deployed like any change.
3. Run the morning check again. It shows what is left: a note as long as no fixed package exists.

The version `postgres:18.7` is the database's and changes only together with it.

### Seeing what the server printed
The pipeline log shows only the SSM command ID. The full output is in AWS Systems Manager → Run Command → Command history, or:
```
aws ssm list-command-invocations --command-id <command ID> --details --query "CommandInvocations[0].CommandPlugins[0].Output" --output text
```

## The database

**Migrations** are numbered files in [`db/migrations`](../db/migrations). A file that was applied must never change: a fix is a new file.
When a push adds one, the app workflow waits for an approval in `production`, takes a snapshot (`aws-datasite-db-before-<commit>-<run>`, the
newest two are kept), then migrates as `shop_migrate`. Each file runs in one transaction, so a failed file leaves nothing behind.
The background traffic pauses meanwhile and starts again afterwards, also after a failure.

**An index on a table in use** is built with `create index concurrently`, which doesn't stop the shop's writes but refuses to run in a
transaction. Such a file starts with the line `-- no transaction`. It removes the index first (`drop index concurrently if exists`),
because a failed build leaves an unusable one behind; so it can simply run again. Example:
[`0008`](../db/migrations/0008_order_history_index.sql).

**When a push changes the server's scripts as well as a migration,** approve the `infra` run first and the migration after it has
finished. Otherwise the migration still runs with the old script.

**Changes that create roles** (like `0005`, `0006` and `0007`) need the administrator: run them through the tunnel with
`bash db/migrate.sh` as `dbadmin` before the push that needs them, or before approving its migration (the migration login can't create
roles: its transaction fails and leaves nothing behind). The same goes for a change of a role. `0014` only checks the connection limit of
`shop_monitor` when it is already right, so there one statement as `dbadmin` is enough: `alter role shop_monitor connection limit 4;`.

**Going back after a migration:**

| Situation | Way back |
|---|---|
| The migration failed | Nothing to undo. If the cause was outside (the database was away, a transaction was left open), run the app workflow by hand with **migrate**. If it was the file, correct that file and push: it doesn't count as applied |
| It worked, but the change is wrong | A new migration that reverses it |
| Data was lost (a dropped column or table) | Restore the snapshot taken before it as a new database instance, then switch the app to it |
| Anything else | Point-in-time restore within the backup retention (1 day) |

**Changing a database password:**
```
python db/set_app_password.py                      # the app's login
python db/set_app_password.py --role shop_migrate  # the migration login
python db/set_app_password.py --role shop_monitor  # the login of the database exporter and of Grafana
```
Then deploy again, so that the server writes the new password for the app. The migration login reads its password at every migration.
The exporter and Grafana read theirs when they start: run the monitoring server's association (`datasite-obs-stack`) once more.

## The infrastructure

**Normal case:** push to `main`, read the plan in the run's summary, approve the `apply` job in the `production` environment.
The `infra` workflow runs all checks on every push that changes Terraform code, a script or a workflow. It plans only when the push
changes something that Terraform reads: `terraform/` (except module tests), the infra workflow, `safe_log.py` or `ci_private_values.sh`.
Other pushes, such as laptop scripts, tests or the other workflows, end after the checks. **Run workflow** on `infra` always plans.

**Going back:** `git revert` the commit and push: the plan shows the way back, which is approved like any change. Resources that can't
come back, such as a deleted database, need their snapshot (the database has deletion protection and a final snapshot).

**State:** the state files are versioned in the S3 bucket. An older version can be restored there if a state file is damaged.

**An apply that was cut off** (its run was cancelled, for example): Terraform is stopped at once. It leaves its lock behind, and the state doesn't know
what was being created at that moment. The next plan waits five minutes for the lock and fails; nothing is changed until it is released.

1. Check that no run is active. In the log of the cut-off apply, look for a "Creating..." without its "Creation complete".
2. Release the lock, with an administrator's login: `terraform "-chdir=terraform/live/<stack>" force-unlock <lock ID>`. The ID is in the failed
   plan's error, and in `<stack>/terraform.tfstate.tflock` in the state bucket.
3. Look in AWS for what step 1 found. If it is there, delete it, or import it if it holds data. Otherwise the next apply makes a second one: two
   associations of the same document, for example, would install the containers at the same time.
4. Start the failed plan again (**Re-run failed jobs**), read it and approve it. The plan after that shows no changes.

So an `infra` run is cancelled only while its `apply` still waits for approval, never once it has started.

## A run that stops because of hidden lines
`line(s) were hidden because they looked private` at the end of a build or a plan: the [filter](../scripts/safe_log.py) for the public logs
found something with the shape of a private value ([ADR-0001](adr/0001-ci-access-without-oidc.md)). Nothing was applied or deployed. The lines
around it show what was printed at that moment. If the value is private, stop it from being printed. If it is harmless, give the rule an
exception together with a test, and push.

## Keys and secrets

| What | Where | Change it |
|---|---|---|
| CI keys (plan, apply, deploy) | GitHub secrets | Every 30 days, see [ADR-0001](adr/0001-ci-access-without-oidc.md): create a new key, set the secret, delete the old key |
| Database administrator | Secrets Manager, managed by RDS | Rotated by RDS |
| App and migration logins | Secrets Manager | `db/set_app_password.py` (above) |
