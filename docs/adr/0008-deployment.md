# ADR-0008: Deployment of the app

## Context
Every change to the app should reach the private app server without a manual step, but only after its tests have passed. Changes to the
tables need a human look first. GitHub's runners can't reach the private network, and the pipeline log of this public repository is public.

## Decision
**GitHub Actions builds the images and runs fixed scripts on the server through SSM Run Command.** A third CI user, which needs no approval,
may do only that. Migrations need an approval and run with the apply role.

```
push to main ─► test ─► build (ARM) ─► new migrations? ──no──────────────────────────────► deploy
                         │                       └─yes─► approval ─► snapshot ─► migrate ─┘
                         └─► registry (ECR), tag = commit                                    │
                                                         app server ◄── SSM "datasite-deploy" ┘
```

| Part | How | Code |
|---|---|---|
| Images | One Dockerfile, two targets: the app (Python, 58 MB) and the migrations (`psql`, 155 MB). Base images pinned by digest, the database's certificate authorities by checksum | [`app/Dockerfile`](../../app/Dockerfile) |
| Registry | ECR, tags can't be replaced, scanned on push, newest 20 images kept | [`modules/app-deploy`](../../terraform/modules/app-deploy/main.tf) |
| Known vulnerabilities | The registry compares the system packages of an image with the public list of vulnerabilities once, right after the push. The morning check shows the critical and high ones of the running version every day. It asks for action only when Docker Hub has a newer build of a base image, and prints that build: [renewing it](../deployment.md#renewing-the-base-images) is an ordinary push | [`morning_check.py`](../../scripts/morning_check.py) |
| Server scripts | Two SSM documents: `datasite-deploy` and `datasite-migrate`. Their only input is a commit, accepted only as 40 hexadecimal characters. Two more run on a schedule and take no input: the size snapshot and the daily upkeep ([ADR-0005](0005-database.md#daily-upkeep)) | [`deploy.sh`](../../terraform/modules/app-deploy/scripts/deploy.sh), [`migrate.sh`](../../terraform/modules/app-deploy/scripts/migrate.sh) |
| Deploy | Pull, check that the database has every migration of the version, stop the running version gracefully (up to 15 s to finish its requests and close its database connections), start, check health and a real query, else start the previous version again | `deploy.sh` |
| Migrations | Only when a push changes `db/migrations` (or by hand): approval, database snapshot, then `migrate.sh` as `shop_migrate`, while the background traffic pauses. One transaction per file, except for files marked `-- no transaction` (index builds) | [`app.yml`](../../.github/workflows/app.yml), [`db/migrate.sh`](../../db/migrate.sh) |
| Deploy user | May push to this registry, run `datasite-deploy`, `datasite-loadtest` ([ADR-0011](0011-load-tests-from-the-pipeline.md)) and `datasite-banner` ([ADR-0014](0014-banner.md)) on the app server, and read CloudWatch figures. Nothing else: no migrate script, no shell, no secrets | [`ci-access/deploy.tf`](../../terraform/modules/ci-access/deploy.tf) |
| Container | Read-only file system, no capabilities, no new privileges, 512 MB, a user without rights, port on 127.0.0.1 only, no host network | `deploy.sh` |
| Logs | The pipeline prints fixed fields only: step, command ID, status, exit code, duration. The server's output stays in SSM | [`ci_send_command.sh`](../../scripts/ci_send_command.sh) |
| App output | CloudWatch Logs `/datasite/app`, one stream per start, never waited for. Before the running version is touched, the deploy proves that the server can write there, else exit code 12 and nothing changes ([ADR-0012](0012-central-logs.md)) | `deploy.sh` |

The server gets the app's password from Secrets Manager and the database address from an SSM parameter, with its own role. The
container can't reach that role: the metadata service answers only one network hop, and the container is one hop further.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Deploy with the apply role | Every deploy would wait for an approval |
| `AWS-RunShellScript` with the script in the pipeline | Whoever holds the deploy key could run any command as root on the server |
| SSH from the pipeline | Needs an open port and a key on the runner |
| A self-hosted runner in the network | Untrusted code from forks of a public repository could run on it |
| CodeDeploy | A second deployment system for one server; its agent needs extra rights |
| ECS or Fargate | About twice the cost, and a load balancer (ADR-0004) |
| Migrations at every app start | Every start would need the owner's rights; a failing migration would block the app |
| Migrations without an approval | Table changes would reach the database without a human look |
| Index builds in a transaction like every other change | A plain `create index` stops every write to the table until it is done: 45 s for `orders` |
| Index builds by hand, outside the migrations | The database would differ from what Git describes and the tests check |
| The paid image scan (Amazon Inspector) | It repeats its scans and covers the Python libraries too, but bills every new image: about $0.18 per version, for two images. GitHub already watches the libraries |
| Asking for action at every critical vulnerability | It would do so every day although often no fixed package exists yet, and the registry doesn't say which ones have one |
| Updating the packages in the Dockerfile (`apt-get upgrade`) | The same file would no longer always build the same image |
| Letting Dependabot renew the base images | It works through branches and pull requests; this project has only `main` |

## Consequences
- **Short downtime:** the old container is stopped before the new one starts, so a deploy takes the app away for a few seconds, longer
  while it finishes slow requests (at most 15 s, then it is killed).
- **Migrations are forward only.** A version is refused only when the database lacks one of its migrations. An older version must also work
  with newer tables. A change that can't be undone by a new migration needs the snapshot.
- **A migration without a transaction can stop halfway.** It isn't recorded then, and its file is written so that it can run again.
- **The background traffic pauses during a migration.** Building an index `concurrently` takes no lock that stops the app, but it needs
  memory and disk: in a trial next to the traffic (four builds and test queries in five minutes) about 8 % of the requests failed. Careful
  settings (one process, little memory) are not enough by themselves: with the traffic running, 14 requests failed during two such builds.
- **Migration detection compares the push with the previous one;** a run started by hand migrates only when asked to. Before the snapshot
  the pipeline waits until the database is available: during its daily backup it refuses snapshots.
- **The comparison doesn't notice a migration that failed earlier:** the deploy then refuses (exit 10), and the migration is started by hand.
- **The server must be running:** a deploy outside the server's hours is refused at once.
- **Any built version can be deployed** by the deploy user, older ones included. That is how a rollback works.
- **The registry login** is stored on the server for 12 hours in root's home folder, unencrypted (Docker's default).
- **Some known vulnerabilities stay open** until Debian has a fixed package. After the renewal of 22 December these are 2 critical and 5 high
  ones in the app's image (`perl`, `util-linux`), and 2 critical and 13 high ones in the migration image (also `libxml2`, `gnupg2`,
  `cyrus-sasl2`). Debian's security tracker lists all of them as open, 11 of the 15 as minor; both critical ones are in `perl`.
  The app starts none of these programs, and its container has a read-only file system, no privileges and no way in from the internet.
  The migration image runs only for a migration, for the daily size snapshot and for the daily upkeep, with the project's own files.
- **A scan result is as old as the push.** A vulnerability that becomes known later is counted with the next version. A newer base image
  is reported in any case.
- **Not scanned** are the images of Prometheus, Grafana, Alloy, k6 and the exporter, which the servers pull directly from Docker Hub.
- **The deploy key is long-lived,** like the other CI keys (ADR-0001), and is rotated the same way.
- **Cost:** ECR storage for about 20 images, a few cents per month; SSM Run Command is free.

## Validation

| Check | Result |
|---|---|
| Deploy and migrate scripts with stand-ins for `docker`, `aws` and `curl` | Pass; a version removed without a graceful stop (deploy, rollback, nothing working) is caught, and so are 8 mistakes in the migrate script (traffic not paused, not started again after a failure, ...) |
| Deliberate mistakes in the scripts and the module (no rollback, port open to the network, wrong login, password left behind, any input, ...) | 30 of 30 caught |
| Deliberate mistakes in the deploy user's rights | 12 of 12 caught |
| The pipeline's steps, run in GitHub's shell, with every exit code | Pass |
| Names that stacks and pipelines must agree on, and that AWS must accept | Pass |
| IAM policy simulator, deploy role (region given as context) | 11 of 11 cases as expected: deploy script on the app server allowed; migrate script, shell, NAT server, sessions, secrets, parameter, access keys denied |
| First deployment from a push | Test, build, deploy in about 3 minutes, no manual step |
| A version that can't start (start command broken on purpose) | Unhealthy after 74 s; the previous version runs again (exit 20) |
| Deploy of an older version by hand | Healthy after 15 s |
| Graceful stop on the server (the same version deployed again) | The old version finished in 0.1 s; the database logged its two connections as normal disconnections, without "Connection reset by peer" (2 at the deploy before, which removed the container at once); the app was away 2.4 s |
| Migration without a transaction on the real database (an index on 5 million orders) | Done in 22 s; the background traffic paused and came back; no request failed, no error in the database log; the deploy followed by itself |
| A second one (an index on 5 million payments) | Built in 19.7 s; no request failed, no error in the database log |
| The morning check while a version with old base images ran | FINDING, with the two builds to take. After their deployment: a note with the numbers that are left, and "the base images are the newest" |
| Renewed base images (builds of 24 November replaced by those of 19 December) | App: from 2 critical and 17 high ones to 2 and 5. Migrations: from 2 and 25 to 2 and 13. The tests passed on the new builds without a change; the images are as large as before |
| Deliberate mistakes in the check of the images and in the pinned builds (a failed scan counts as clean, the migration image forgotten, one workflow keeps the old build, ...) | 26 of 26 caught. The first try missed one: a test that didn't prove where the Dockerfile is read from |
| A commit that was never built; shell code as input | Both refused before anything reached the server |
| All public pipeline logs (43 runs) | No account ID, address, key or password |

Found while building: SSM parameter and document names that start with `aws` are reserved, and a test with plain `bash` missed that GitHub
stops a step at the first failing command. Both are covered by tests now.

## Outcome and further improvements
A push to `main` reaches the server tested and with a way back, and table changes need an approval. Recommended improvements: start the
new container before stopping the old one (no downtime), a credential helper for the registry login, a base image with fewer packages,
and an alarm when the deploy key is used outside a pipeline run.
