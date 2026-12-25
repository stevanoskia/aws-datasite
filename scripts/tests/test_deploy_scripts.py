"""Runs the server scripts of terraform/modules/app-deploy as SSM would, with stand-ins for docker, aws and curl."""

import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_infra_workflow import BASH

MODULE = Path(__file__).resolve().parents[2] / "terraform/modules/app-deploy"
TAG, OLD = "a" * 40, "b" * 40
REPOSITORY = "123456789012.dkr.ecr.eu-north-1.amazonaws.com/test/app"
PASSWORD = "pw-only-for-this-test"

DOCKER = r"""
echo "$*" >> "$FAKE/docker.log"
image="${@: -1}"
case "$1" in
  # Like docker, login reads the password to the end: else "aws ... | docker login" can end with a broken pipe (141)
  login) cat > /dev/null; [ -e "$FAKE/registry_down" ] && exit 1; exit 0 ;;
  pull | logs) [ -e "$FAKE/registry_down" ] && exit 1; exit 0 ;;
  stop | start) exit 0 ;;
  ps) case "$*" in
      *"--quiet --filter label=com.docker.compose.project=test-agents --filter label=com.docker.compose.service=traffic")
        if [ -e "$FAKE/traffic" ]; then cat "$FAKE/traffic"; fi ;;
    esac
    exit 0 ;;
  rm) rm -f "$FAKE/running"; exit 0 ;;
  image)
    if [ "$2" = ls ]; then for t in $(cat "$FAKE/images"); do echo "{\"ID\":\"id-$t\",\"Tag\":\"$t\"}"; done; fi
    if [ "$2" = rm ]; then shift 2; echo "$*" >> "$FAKE/removed"; fi
    exit 0 ;;
  run)
    case "$*" in
      *shop.schema_check*) exit "$(cat "$FAKE/schema_code")" ;;
      *migrate.sh*)
        for argument in "$@"; do
          case "$argument" in *:/run/secrets/pgpass:ro) cp "${argument%:/run/secrets/pgpass:ro}" "$FAKE/passfile_seen" ;; esac
        done
        exit "$(cat "$FAKE/migrate_code")" ;;
      *take_size_snapshot*)
        for argument in "$@"; do
          case "$argument" in *:/run/secrets/pgpass:ro) cp "${argument%:/run/secrets/pgpass:ro}" "$FAKE/passfile_seen" ;; esac
        done
        [ -e "$FAKE/database_away" ] && exit 2; echo "size snapshot: 34 rows"; exit 0 ;;
      *PGAPPNAME=daily-upkeep*)
        for argument in "$@"; do
          case "$argument" in *:/run/secrets/pgpass:ro) cp "${argument%:/run/secrets/pgpass:ro}" "$FAKE/passfile_seen" ;; esac
        done
        if [ -e "$FAKE/step_fails" ] && [[ "$image" == *"$(cat "$FAKE/step_fails")"* ]]; then exit 3; fi  # $image: the statement
        case "$image" in select*) echo 300 ;; esac
        exit 0 ;;
      # Can the server write to its log group? (a container with the awslogs driver can't start otherwise)
      *awslogs-stream=preflight*) [ -e "$FAKE/logs_down" ] && exit 1; exit 0 ;;
      *" -d "*)
        tag="${image##*:}"
        if ! [[ "$tag" =~ ^[0-9a-f]{40}$ ]]; then echo "invalid reference format" >&2; exit 125; fi  # like docker
        echo "$tag" > "$FAKE/running"; exit 0 ;;
    esac ;;
esac
exit 99
"""
# The app as seen through its port. "stale" = an old container still answers; "no_data" = /health works, queries don't
CURL = r"""
running="$(cat "$FAKE/running" 2> /dev/null)" || exit 7
grep -qx "$running" "$FAKE/healthy" || exit 22
answering="$running"
if [ -e "$FAKE/stale" ]; then answering="$(cat "$FAKE/stale")"; fi
case "$*" in
  *"/health"*) echo "{\"status\":\"ok\",\"version\":\"$answering\"}" ;;
  *"/customers/1"*) [ -e "$FAKE/no_data" ] && exit 22; exit 0 ;;
  # A version that knows the switch shows the banner while the file is there
  *"/shop/order"*) [ -e "$FAKE/no_switch" ] || [ ! -s "$FAKE/../etc/shop/banner/maintenance-until" ] || echo '<p class="banner maintenance" role="status">'; exit 0 ;;
esac
"""
AWS = f"""
case "$*" in
  *get-login-password*) echo token ;;
  *get-secret-value*) [ -e "$FAKE/secret_down" ] && exit 255; echo '{{"username":"x","password":"{PASSWORD}"}}' ;;
  *"get-parameter "*"--name /test/db/address "*) echo db.internal.example ;;
  *"get-parameter "*"--name /test/obs/prometheus "*)
    [ -e "$FAKE/no_prometheus" ] && {{ echo "ParameterNotFound" >&2; exit 254; }}; echo 10.0.0.9:9090 ;;
  *"get-parameter "*"--name /test/obs/traces "*)
    [ -e "$FAKE/no_traces" ] && {{ echo "ParameterNotFound" >&2; exit 254; }}; echo 10.0.0.9:4318 ;;
  *) exit 99 ;;
esac
"""


def shell_path(path: Path) -> str:
    """C:\\x becomes /c/x: in a PATH the colon of C: would split the entry."""
    return f"/{path.drive[0].lower()}{path.as_posix()[2:]}" if path.drive else path.as_posix()


def settings() -> dict[str, str]:
    """The setting names as Terraform defines them, with values for the test."""
    main = (MODULE / "main.tf").read_text()
    locals_ = re.search(r"settings = \{.*?\n  scripts = \{.*?\n  snapshot_settings = \{.*?\n  banner_settings = \{.*?\n  \}", main, re.DOTALL).group(0)
    names = re.findall(r"\b([A-Z_]{4,})\s+= ", locals_)
    return {name: "" for name in names}


class Server:
    def __init__(self, folder: Path) -> None:
        self.fake, self.bin = folder / "fake", folder / "bin"
        self.state, self.run_dir = folder / "etc/shop", folder / "run"
        for path in (self.fake, self.bin, self.run_dir):
            path.mkdir(parents=True)
        python = sys.executable  # "python3" on Windows can be a shortcut to the Microsoft Store
        programs = {"docker": DOCKER, "curl": CURL, "aws": AWS, "sleep": "", "flock": "", "chown": "",
                    # The upkeep asks for the weekday, everything else for the real time
                    "date": 'if [ "$*" = "-u +%u" ]; then cat "$FAKE/weekday"; else exec /usr/bin/date "$@"; fi',
                    "install": 'mkdir -p "${@: -1}"', "python3": f'"{Path(python).as_posix()}" "$@"'}  # fmt: skip
        for name, body in programs.items():
            (self.bin / name).write_text(f"#!/usr/bin/env bash\n{body}\n", newline="\n")
            (self.bin / name).chmod(0o755)  # Linux runs only executable files (Windows doesn't check)
        self.values = {**settings(), "REPOSITORY": REPOSITORY, "REGION": "eu-north-1", "DB_ADDRESS_PARAMETER": "/test/db/address",
                       "STATE": self.state.as_posix(), "RUN_DIR": self.run_dir.as_posix(), "APP_UID": "10001", "CONTAINER": "test-app",
                       "PROMETHEUS_ADDRESS_PARAMETER": "/test/obs/prometheus", "TRACES_ADDRESS_PARAMETER": "/test/obs/traces", "PORT": "8000", "APP_SECRET": "test/app-db", "MIGRATE_SECRET": "test/migrate-db",
                       "AGENTS_PROJECT": "test-agents", "DATA_END": "2026-11-01", "LOCK_WAIT": "600", "STEP_TIMEOUT": "300",
                       "LOG_GROUP": "/test/app"}  # fmt: skip
        self.set(schema_code="0", migrate_code="0", weekday="2", healthy=TAG, images=f"{TAG} {OLD} {'c' * 40}")

    def set(self, **files: str) -> None:
        for name, text in files.items():
            (self.fake / name).write_text(text + "\n", newline="\n")

    def deployed_before(self, tag: str) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "current").write_text(tag + "\n")
        self.set(running=tag)

    def run(self, script: str, tag: str = TAG, mode: str = "") -> tuple[int, str]:
        text = "\n".join(
            [
                "#!/bin/bash",
                f'PATH="{shell_path(self.bin)}:$PATH"',  # Git Bash on Windows puts its own tools first
                *[f"{name}='{value}'" for name, value in self.values.items()],
                (MODULE / f"scripts/{script}.sh").read_text(),
            ]
        ).replace("{{ ImageTag }}", tag).replace("{{ Mode }}", mode)
        (self.fake / "script.sh").write_text(text, newline="\n")
        env = {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "FAKE": self.fake.as_posix()}
        done = subprocess.run([BASH, (self.fake / "script.sh").as_posix()], env=env, capture_output=True, text=True, check=False)
        return done.returncode, done.stdout + done.stderr

    def read(self, name: str) -> str:
        path = self.fake / name
        return path.read_text().strip() if path.exists() else ""

    @property
    def current(self) -> str:
        path = self.state / "current"
        return path.read_text().strip() if path.exists() else ""


@pytest.fixture
def server(tmp_path):
    return Server(tmp_path)


def test_every_setting_the_scripts_use_is_defined_by_terraform():
    defined = set(settings())
    for script in ("deploy", "migrate", "banner", "snapshot", "upkeep"):
        used = set(re.findall(r"\$\{?([A-Z][A-Z_]+)", (MODULE / f"scripts/{script}.sh").read_text())) - {"SECONDS"}  # bash's own clock
        assert used <= defined, f"{script}.sh uses undefined settings: {used - defined}"


def test_a_healthy_version_is_deployed(server):
    server.deployed_before(OLD)
    code, output = server.run("deploy")
    assert (code, server.current, server.read("running")) == (0, TAG, TAG)
    assert (server.state / "db-password").read_text().strip() == PASSWORD
    assert PASSWORD not in output
    started = [line for line in server.read("docker.log").splitlines() if line.startswith("run -d")][-1]
    for safe in ("--read-only", "--cap-drop ALL", "--security-opt no-new-privileges", "-p 127.0.0.1:8000:8000", f"APP_VERSION={TAG}"):
        assert safe in started
    assert "--network host" not in server.read("docker.log")  # the container must not reach the server's credentials
    assert server.read("removed") == "id-" + "c" * 40  # only images that are neither current nor previous


def test_the_app_gets_the_address_of_prometheus_for_its_banner(server):
    code, output = server.run("deploy")
    started = [line for line in server.read("docker.log").splitlines() if line.startswith("run -d")][-1]
    assert code == 0 and "-e PROMETHEUS_ADDRESS=10.0.0.9:9090 " in started and "-e DB_HOST=db.internal.example " in started
    assert "banner: on" in output


def test_without_an_address_of_prometheus_the_app_is_deployed_without_a_banner(server):
    server.set(no_prometheus="yes")
    code, output = server.run("deploy")
    started = [line for line in server.read("docker.log").splitlines() if line.startswith("run -d")][-1]
    assert code == 0 and "-e PROMETHEUS_ADDRESS= " in started
    assert "banner: off" in output


def test_the_app_gets_the_address_for_its_traces(server):
    code, output = server.run("deploy")
    started = [line for line in server.read("docker.log").splitlines() if line.startswith("run -d")][-1]
    assert code == 0 and "-e TRACES_ADDRESS=10.0.0.9:4318 " in started and "-e PROMETHEUS_ADDRESS=10.0.0.9:9090 " in started
    assert "traces: on" in output


def test_without_an_address_for_traces_the_app_is_deployed_without_them(server):
    server.set(no_traces="yes")
    code, output = server.run("deploy")
    started = [line for line in server.read("docker.log").splitlines() if line.startswith("run -d")][-1]
    assert code == 0 and "-e TRACES_ADDRESS= " in started and "-e PROMETHEUS_ADDRESS=10.0.0.9:9090 " in started
    assert "traces: off" in output


def test_the_app_sees_the_switch_of_the_banner_and_cannot_change_it(server):
    code, _ = server.run("deploy")
    started = [line for line in server.read("docker.log").splitlines() if line.startswith("run -d")][-1]
    folder = f"{server.state.as_posix()}/banner"
    assert code == 0 and f"-v {folder}:/run/banner:ro " in started and "-e BANNER_SWITCH=/run/banner/maintenance-until " in started
    assert Path(folder).is_dir()  # made before the start: docker would make it too, but only by accident with the right owner


def test_the_maintenance_banner_is_switched_on_for_half_a_day_and_off_again(server):
    server.deployed_before(TAG)
    switch = server.state / "banner/maintenance-until"
    code, output = server.run("banner", mode="maintenance")
    assert code == 0 and "maintenance until" in output
    assert 11.9 < (int(switch.read_text()) - time.time()) / 3600 < 12.1
    assert [path.name for path in switch.parent.iterdir()] == ["maintenance-until"]  # written at once, not bit by bit
    assert server.run("deploy")[0] == 0 and switch.exists()  # a new version doesn't end it
    code, _ = server.run("banner", mode="automatic")
    assert code == 0 and not switch.exists()
    assert server.run("banner", mode="automatic")[0] == 0  # already off


@pytest.mark.parametrize("problem", ["no_switch", "down"])
def test_a_banner_that_no_page_shows_is_reported_and_taken_back(server, problem):
    server.deployed_before(TAG)
    server.set(**({"no_switch": "yes"} if problem == "no_switch" else {"healthy": "nothing"}))
    code, output = server.run("banner", mode="maintenance")
    assert code == 15 and "doesn't show it" in output
    assert not (server.state / "banner/maintenance-until").exists()


def test_a_maintenance_banner_that_is_on_survives_a_failed_second_try(server):
    server.deployed_before(TAG)
    assert server.run("banner", mode="maintenance")[0] == 0
    switch = server.state / "banner/maintenance-until"
    switch.write_text("4102444800\n")  # another end than a new one would have
    server.set(healthy="nothing")
    assert server.run("banner", mode="maintenance")[0] == 15
    assert switch.read_text() == "4102444800\n"


def test_the_banner_takes_no_other_word(server):
    server.deployed_before(TAG)
    assert server.run("banner", mode="forever")[0] == 14
    assert not (server.state / "banner").exists()


@pytest.mark.parametrize("healthy, expected", [(TAG, 0), (OLD, 20), ("nothing", 21)])
def test_a_running_version_is_stopped_gracefully_before_it_is_removed(server, healthy, expected):
    server.deployed_before(OLD)
    server.set(healthy=healthy)
    code, _ = server.run("deploy")
    calls = server.read("docker.log").splitlines()
    removals = [n for n, line in enumerate(calls) if line == "rm -f test-app"]
    assert code == expected and removals
    for n in removals:  # a few seconds to finish its requests and close its database connections, then removed
        assert calls[n - 1] == "stop --time 15 test-app", f"removed without a stop: {calls[n - 1]!r}"


def test_the_app_s_output_goes_to_cloudwatch_without_ever_holding_it_up(server):
    server.deployed_before(OLD)
    code, _ = server.run("deploy")
    started = [line for line in server.read("docker.log").splitlines() if line.startswith("run -d")][-1]
    for option in ("--log-driver awslogs", "awslogs-group=/test/app", "awslogs-region=eu-north-1", "mode=non-blocking", "max-buffer-size=4m"):
        assert option in started, f"the app container lacks {option}"
    assert re.search(rf"awslogs-stream={TAG}/\d{{8}}T\d{{6}}Z ", started), "each start needs its own stream, named after the version"
    assert code == 0


def test_the_schema_check_keeps_its_output_in_the_deploy_output(server):
    server.run("deploy")
    check = [line for line in server.read("docker.log").splitlines() if "shop.schema_check" in line][0]
    assert "awslogs" not in check  # its "missing migrations" line must reach the SSM output


def test_nothing_changes_when_the_server_cannot_write_its_logs(server):
    server.deployed_before(OLD)
    server.set(logs_down="yes")
    code, output = server.run("deploy")
    assert (code, server.current, server.read("running")) == (12, OLD, OLD)
    assert "run -d" not in server.read("docker.log") and "logging not ready" in output
    preflight = [line for line in server.read("docker.log").splitlines() if "preflight" in line][0]
    # Blocking (the default): only then does a container that can't create its stream fail to start
    assert "--log-driver awslogs" in preflight and "non-blocking" not in preflight


@pytest.mark.parametrize("schema, expected", [("10", 10), ("1", 11)])
def test_nothing_changes_when_the_database_is_not_ready(server, schema, expected):
    server.deployed_before(OLD)
    server.set(schema_code=schema)
    code, _ = server.run("deploy")
    assert (code, server.current, server.read("running")) == (expected, OLD, OLD)
    assert "run -d" not in server.read("docker.log")


def test_an_unhealthy_version_is_replaced_by_the_previous_one(server):
    server.deployed_before(OLD)
    server.set(healthy=OLD)
    code, _ = server.run("deploy")
    assert (code, server.current, server.read("running")) == (20, OLD, OLD)


@pytest.mark.parametrize("problem", ["stale", "no_data"])
def test_healthy_means_the_new_version_answers_and_reads_data(server, problem):
    server.deployed_before(OLD)
    server.set(healthy=f"{TAG}\n{OLD}", **{problem: OLD if problem == "stale" else "yes"})
    if problem == "no_data":
        server.set(healthy=TAG)  # the previous version can't read data either: no way back
    code, _ = server.run("deploy")
    assert server.current == OLD and code in (20, 21)


@pytest.mark.parametrize("before", [None, OLD])
def test_without_a_working_version_the_container_is_removed(server, before):
    if before:
        server.deployed_before(before)
    server.set(healthy="nothing")
    code, _ = server.run("deploy")
    assert (code, server.read("running")) == (21, "")
    assert server.current == (before or "")


@pytest.mark.parametrize("failure", ["registry_down", "secret_down"])
def test_a_failure_before_the_start_changes_nothing(server, failure):
    server.deployed_before(OLD)
    server.set(**{failure: "yes"})
    code, _ = server.run("deploy")
    assert code not in (0, 20) and (server.current, server.read("running")) == (OLD, OLD)
    assert "run -d" not in server.read("docker.log")


def test_migrations_run_as_the_migration_login_and_leave_no_password_behind(server):
    code, output = server.run("migrate")
    assert code == 0
    command = [line for line in server.read("docker.log").splitlines() if "migrate.sh" in line][0]
    for part in (f"{REPOSITORY}:migrate-{TAG}", "PGUSER=shop_migrate", "PGSSLMODE=verify-full", "--read-only", "--cap-drop ALL"):
        assert part in command
    assert server.read("passfile_seen") == f"*:*:*:*:{PASSWORD}"
    assert PASSWORD not in output and PASSWORD not in command
    assert list(server.run_dir.glob("shop-migrate.*")) == []


def test_a_failed_migration_is_reported_and_leaves_no_password_behind(server):
    server.set(migrate_code="3")
    code, _ = server.run("migrate")
    assert code == 30 and list(server.run_dir.glob("shop-migrate.*")) == []


@pytest.mark.parametrize("migrate_code", ["0", "3"])
def test_the_background_traffic_pauses_while_the_database_changes(server, migrate_code):
    server.set(traffic="c0ffee", migrate_code=migrate_code)
    server.run("migrate")
    log = server.read("docker.log").splitlines()
    migration = next(number for number, line in enumerate(log) if "migrate.sh" in line)
    assert log.count("stop c0ffee") == 1 and log.count("start c0ffee") == 1
    assert log.index("stop c0ffee") < migration < log.index("start c0ffee")  # also after a migration that failed


def test_a_migration_also_runs_without_background_traffic(server):
    code, _ = server.run("migrate")
    log = server.read("docker.log").splitlines()
    assert code == 0 and not [line for line in log if line.startswith(("stop", "start"))]




def test_the_size_snapshot_uses_the_running_version_and_leaves_no_password_behind(server):
    server.deployed_before(OLD)
    code, output = server.run("snapshot")
    assert code == 0 and "size snapshot: 34 rows" in output
    command = [line for line in server.read("docker.log").splitlines() if "take_size_snapshot" in line][0]
    for part in (f"{REPOSITORY}:migrate-{OLD} psql", "PGUSER=shop_migrate", "PGHOST=db.internal.example", "PGSSLMODE=verify-full", "lock_timeout=10s",
                 "ON_ERROR_STOP=1", "--read-only", "--cap-drop ALL"):  # fmt: skip
        assert part in command
    assert server.read("passfile_seen") == f"*:*:*:*:{PASSWORD}"
    assert PASSWORD not in output and PASSWORD not in command
    assert list(server.run_dir.glob("shop-snapshot.*")) == []


@pytest.mark.parametrize("problem", ["database_away", "registry_down", "secret_down", "nothing_deployed"])
def test_a_size_snapshot_that_was_not_saved_is_reported(server, problem):
    # The morning check only sees the result of the run: it must not be a success
    if problem != "nothing_deployed":
        server.deployed_before(OLD)
        server.set(**{problem: "yes"})
    code, output = server.run("snapshot")
    assert code != 0 and "rows" not in output
    assert list(server.run_dir.glob("shop-snapshot.*")) == []


STEPS = [
    "refresh materialized view concurrently shop.mv_product_rating",
    "select ops.refresh_daily_sales()",
    "select ops.refresh_top_products((now() at time zone 'UTC')::date)",
    "select ops.refresh_top_products('2026-11-01')",
]


def steps_of(server) -> list[str]:
    """The statements of the upkeep, and what happened to the background traffic around them."""
    log = [line for line in server.read("docker.log").splitlines() if line.startswith(("stop", "start")) or "daily-upkeep" in line]
    return [line.split("ON_ERROR_STOP=1 -c ")[-1] for line in log]


@pytest.mark.parametrize("weekday", ["1", "2", "5"])
def test_the_upkeep_runs_its_steps_while_the_background_traffic_pauses(server, weekday):
    server.deployed_before(OLD)
    server.set(traffic="4f5e6d", weekday=weekday)
    code, output = server.run("upkeep")
    assert code == 0 and "upkeep done" in output
    assert "done    top products until yesterday: 300 rows" in output
    steps = steps_of(server)
    statistics = [step for step in steps if step.startswith("analyze ")]
    assert [step for step in steps if step not in statistics] == ["stop 4f5e6d", *STEPS, "start 4f5e6d"]
    assert len(statistics) == (1 if weekday == "1" else 0)  # reads more than all other steps together: once a week
    command = [line for line in server.read("docker.log").splitlines() if "refresh_daily_sales" in line][0]
    for part in (f"{REPOSITORY}:migrate-{OLD} psql", "PGUSER=shop_migrate", "PGHOST=db.internal.example", "PGSSLMODE=verify-full", "lock_timeout=10s",
                 "statement_timeout=300s", "--read-only", "--cap-drop ALL"):  # fmt: skip
        assert part in command
    assert server.read("passfile_seen") == f"*:*:*:*:{PASSWORD}"
    assert PASSWORD not in output and PASSWORD not in server.read("docker.log")
    assert list(server.run_dir.glob("shop-upkeep.*")) == []


@pytest.mark.parametrize("fails", ["mv_product_rating", "refresh_daily_sales", "UTC", "2026-11-01", "analyze"])
def test_a_step_of_the_upkeep_that_fails_is_reported_and_the_others_still_run(server, fails):
    server.deployed_before(OLD)
    server.set(traffic="4f5e6d", weekday="1", step_fails=fails)
    code, output = server.run("upkeep")
    assert (code, output.count("FAILED  "), output.count("done    ")) == (40, 1, 4)
    assert "upkeep done" not in output
    steps = steps_of(server)
    assert len(steps) == 7 and (steps[0], steps[-1]) == ("stop 4f5e6d", "start 4f5e6d")
    assert list(server.run_dir.glob("shop-upkeep.*")) == []


@pytest.mark.parametrize("problem", ["registry_down", "secret_down", "nothing_deployed"])
def test_an_upkeep_that_cannot_start_leaves_the_traffic_alone_and_is_reported(server, problem):
    server.set(traffic="4f5e6d")
    if problem != "nothing_deployed":
        server.deployed_before(OLD)
        server.set(**{problem: "yes"})
    code, _ = server.run("upkeep")
    assert code not in (0, 40) and steps_of(server) == []


def test_the_upkeep_knows_every_table_and_ends_before_ssm_would_end_it():
    script, main = (MODULE / "scripts/upkeep.sh").read_text(), (MODULE / "main.tf").read_text()
    migrations = "".join(path.read_text(encoding="utf-8") for path in sorted((MODULE.parents[2] / "db/migrations").glob("*.sql")))
    tables = set(re.findall(r"^create table shop\.(\w+)", migrations, re.MULTILINE))
    assert set(re.findall(r"shop\.(\w+)", script.split('step "statistics"')[1])) == tables - {"categories", "top_products_lists"}  # tiny
    # Ended by SSM, the script could not start the background traffic again
    lock, step = map(int, re.search(r"upkeep_waits = \{ lock = (\d+), step = (\d+) \}", main).groups())
    longest = int(re.search(r'"upkeep"\n\s*inputs = \{\n\s*timeoutSeconds = "(\d+)"', main).group(1))
    assert lock + len(re.findall(r"^ *step \"", script, re.MULTILINE)) * (step + 10) + 120 <= longest
    # One lock for everything that must not meet
    for name in ("deploy", "migrate", "upkeep"):
        assert 'exec 9> "$RUN_DIR/shop-deploy.lock"' in (MODULE / f"scripts/{name}.sh").read_text()
