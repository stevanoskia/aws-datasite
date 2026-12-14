"""Makes every Grafana alert fire and recover for real, and reads the emails (pipeline only: it needs Docker and psql).

    python scripts/ci_test_alerts.py        (workflow "alerts"; prints a summary for the run's page)

Starts the database, the app, Alloy, the exporter, Prometheus and Grafana as on the servers, with the files of
terraform/modules/observability, and a stand-in for SNS that keeps what Grafana sends. Then it causes the real
failures: slow answers, no connection for the app, statements stopped by the time limit, an open transaction, a deadlock,
connections used up, a stopped database, and sources that stop reporting. Only times are shortened (shortened(), prometheus_config(),
alloy_config()), so that minutes become seconds; the limits, the queries, the texts and the routing are the servers' own.
"""

import copy
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "terraform/modules/observability"
RULES = json.loads((MODULE / "files/obs/alerting/rules.json").read_text(encoding="utf-8"))
NOTIFICATIONS = json.loads((MODULE / "files/obs/alerting/notifications.json").read_text(encoding="utf-8"))

TOPIC_PORT = 4566
TOPIC_ARN = "arn:aws:sns:eu-north-1:123456789012:test-alerts"
APP, FAST_APP = "http://127.0.0.1:8000", "http://127.0.0.1:8001"  # the second app has a time limit of 300 ms
WITH_THE_DATABASE_UP = {
    "app-slow", "app-errors", "app-no-connection", "db-statement-timeouts", "db-long-transaction", "db-connections-high", "db-deadlocks",
}  # fmt: skip
WITHOUT_THE_DATABASE = {"db-down"}
SOURCES = {"targets-down:shop", "targets-down:node"}  # the app stopped (Alloy reports it down), then Alloy itself


# --- The servers' files, with shorter times --------------------------------------------------


def replaced(text: str, pairs: dict[str, str]) -> str:
    for old, new in pairs.items():
        if old not in text:
            raise ValueError(f"{old!r} is not in {text[:200]!r}: this script and the alert files no longer fit together")
        text = text.replace(old, new)
    return text


def shortened(rules: dict, notifications: dict) -> tuple[dict, dict]:
    """The alert files for this test: the same rules and texts, with minutes turned into seconds."""
    rules, notifications = copy.deepcopy(rules), copy.deepcopy(notifications)
    answers = {"[5m]": "[30s]", "[10m]": "[1m]"}  # the window of the answers, and how long the database must have been up
    expressions = {"app-no-connection": {"[2m]": "[30s]"}, "db-statement-timeouts": {"offset 10m": "offset 1m"}, "db-deadlocks": {"[10m]": "[1m]"},
                   "app-slow": answers, "app-errors": answers, "targets-down": {"[1m]": "[20s]"}}  # fmt: skip
    for group in rules["groups"]:
        group["interval"] = "10s"  # Grafana's shortest
        for rule in group["rules"]:
            # Still longer than its 30 s window, as on the server: else old failures would count after the database is back
            rule["for"] = {"2m": "20s", "3m": "60s", "0s": "0s"}[rule["for"]]
            query, limit = rule["data"][0]["model"], rule["data"][1]["model"]["conditions"][0]["evaluator"]
            query["expr"] = replaced(query["expr"], expressions.get(rule["uid"], {}))
            if rule["uid"] == "db-long-transaction":
                limit["params"] = [10]
    # The run can be at night: a second time window that is always open. The real one is loaded too, so it is checked
    always = {"orgId": 1, "name": "always", "time_intervals": [{"times": [{"start_time": "00:00", "end_time": "24:00"}]}]}
    notifications["muteTimes"].append(always)
    for route in notifications["policies"][0]["routes"]:
        # Not shorter than a minute: Grafana repeats what is over every 30 s (fixed), and each email would hold another part of it
        route.update(active_time_intervals=["always"], group_wait="1s", group_interval="60s")
    notifications["contactPoints"][0]["receivers"][0]["settings"]["api_url"] = f"http://127.0.0.1:{TOPIC_PORT}"
    return rules, notifications


def prometheus_config(text: str) -> str:
    """The monitoring server's Prometheus, scraping every 5 s. The second app, which the servers don't have, it scrapes itself."""
    text = replaced(text, {"scrape_interval: 15s": "scrape_interval: 5s", "scrape_interval: 30s": "scrape_interval: 5s",
                           "scrape_timeout: 15s": "scrape_timeout: 5s"})  # fmt: skip
    return text.rstrip("\n") + '\n  - job_name: shop\n    static_configs:\n      - targets: ["127.0.0.1:8001"]\n'


def alloy_config(text: str) -> str:
    """The app server's Alloy: it scrapes the first app and the runner, every 5 s, and pushes to Prometheus. Each scrape gets a
    time limit below that: Alloy's own, 10 s, would be longer, and Alloy then starts nothing."""
    return replaced(text, {"${app_port}": "8000", "${remote_write_url}": "http://127.0.0.1:9090/api/v1/write",
                           'scrape_interval = "15s"': 'scrape_interval = "5s"\n  scrape_timeout  = "4s"'})  # fmt: skip


def grafana_settings(compose: str) -> dict[str, str]:
    """Grafana's environment on the server."""
    service = compose.split("\n  grafana:\n", 1)[1].split("\n  postgres-exporter:\n", 1)[0]
    found = dict(re.findall(r"^      (GF_[A-Z_]+): (.+)$", service, re.MULTILINE))
    return {name: value.strip('"').replace("${grafana_port}", "3000") for name, value in found.items()}


def images() -> dict[str, str]:
    """The servers' images, pinned in the module."""
    text = (MODULE / "variables.tf").read_text(encoding="utf-8")
    return dict(re.findall(r'^    ([a-z_]+)\s+= "([^"]+@sha256:[0-9a-f]{64})"$', text, re.MULTILINE))


# --- The emails ------------------------------------------------------------------------------

# An alert about one of several sources names it after the title ("Monitoring lost a source: node")
ALARM = re.compile(r"^ALARM: (.+?)(?:: ([a-z_]+))? \(since (\d{1,2} [A-Z][a-z]{2} \d\d:\d\d)\)$")
OK = re.compile(r"^OK again: (.+?)(?:: ([a-z_]+))? \(from \d{1,2} [A-Z][a-z]{2} \d\d:\d\d to \d\d:\d\d\)$")
RUNBOOKS = "https://github.com/stevanoskia/aws-datasite/blob/main/docs/runbooks/"


class Topic:
    """Stands in for SNS: takes Grafana's calls and keeps the emails."""

    def __init__(self, port: int = TOPIC_PORT) -> None:
        self.mails: list[dict[str, str]] = []
        topic = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                form = {name: values[0] for name, values in urllib.parse.parse_qs(body).items()}
                topic.mails.append(form)
                answer = (
                    '<PublishResponse xmlns="http://sns.amazonaws.com/doc/2010-03-31/"><PublishResult><MessageId>1</MessageId>'
                    "</PublishResult><ResponseMetadata><RequestId>1</RequestId></ResponseMetadata></PublishResponse>"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/xml")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *_: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def read_mail(mail: dict[str, str], titles: dict[str, str], now: datetime) -> tuple[set[str], set[str], list[str]]:
    """The alerts an email reports as firing and as over (uid, or uid:source), and what is wrong with it. `titles`: uid of each title."""
    problems = []
    if mail.get("Action") != "Publish" or mail.get("TopicArn") != TOPIC_ARN:
        problems.append(f"not sent to the topic: {mail.get('Action')} {mail.get('TopicArn')}")
    subject, text = mail.get("Subject", ""), mail.get("Message", "")
    for sign in ("{{", "<no value>", "[no value]", "%!", "$"):
        if sign in subject + text:
            problems.append(f"an unfilled place in the text: {sign}")
    firing, over = set(), set()
    for block in filter(None, text.strip().split("\n\n")):
        lines = block.split("\n")
        alarm, ok = ALARM.match(lines[0]), OK.match(lines[0])
        uid = titles.get((alarm or ok).group(1)) if alarm or ok else None
        if uid is None:
            problems.append(f"a part nobody can read: {block!r}")
            continue
        named = f"{uid}:{(alarm or ok).group(2)}" if (alarm or ok).group(2) else uid
        if ok:
            over.add(named)
        else:
            firing.add(named)
            if len(lines) != 3 or len(lines[1]) < 40 or lines[2] != f"What to do: {RUNBOOKS}{uid}.md":
                problems.append(f"{named}: no explanation, or not its runbook: {lines[1:]}")
            since = datetime.strptime(f"{now.year} {alarm.group(3)}", "%Y %d %b %H:%M")
            if not timedelta(minutes=-1) < now - since < timedelta(minutes=30):
                problems.append(f"{named}: began at {since:%H:%M}, but it is {now:%H:%M}")
    word, named = ("ALARM:", firing) if firing else ("OK:", over)
    if not subject.startswith(word) or len(subject) > 100:
        problems.append(f"subject {subject!r} for {sorted(named)}")
    return firing, over, problems


def repeated(mails: list[dict[str, str]], titles: dict[str, str], now: datetime) -> list[str]:
    """Emails that say what an earlier one said already."""
    said = [(frozenset(firing), frozenset(over)) for firing, over, _ in (read_mail(mail, titles, now) for mail in mails)]
    return [f"the same email {said.count(one)} times: firing {sorted(one[0])}, over {sorted(one[1])}" for one in dict.fromkeys(said) if said.count(one) > 1]


# --- The test --------------------------------------------------------------------------------


def run(*command: str, env: dict[str, str] | None = None) -> str:
    done = subprocess.run(command, env={**os.environ, **(env or {})}, cwd=ROOT, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise SystemExit(f"::error::{' '.join(command[:4])} ended with {done.returncode}\n{done.stdout}{done.stderr}")
    return done.stdout


def wait_for(what: str, check: Callable[[], object], seconds: int) -> float:
    start = time.monotonic()
    while True:
        if check():
            return time.monotonic() - start
        if time.monotonic() - start > seconds:
            raise SystemExit(f"::error::after {seconds} s still not: {what}")
        time.sleep(1)


def answers(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=5) as answer:
            return answer.status == 200
    except (urllib.error.URLError, OSError):
        return False


def found(query: str) -> bool:
    """Whether Prometheus has a value for the query now."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:9090/api/v1/query?{urllib.parse.urlencode({'query': query})}", timeout=5) as answer:
            return bool(json.load(answer)["data"]["result"])
    except (urllib.error.URLError, OSError, KeyError, ValueError):
        return False


def ask(url: str) -> int:
    """Status of one request."""
    try:
        with urllib.request.urlopen(url, timeout=40) as answer:
            return answer.status
    except urllib.error.HTTPError as error:
        return error.code
    except (urllib.error.URLError, OSError):
        return 0


class Traffic:
    """Keeps asking the app, 8 requests at a time, until it is stopped."""

    def __init__(self) -> None:
        self.stopped, self.statuses = threading.Event(), []
        self.threads = [threading.Thread(target=self.send, daemon=True) for _ in range(8)]
        for thread in self.threads:
            thread.start()

    def send(self) -> None:
        while not self.stopped.is_set():
            self.statuses.append(ask(f"{APP}/products/1"))
            time.sleep(0.5)

    def stop(self) -> None:
        self.stopped.set()
        for thread in self.threads:
            thread.join()


class Stack:
    """Everything the alerts need, started as on the servers."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.images, self.topic = folder, images(), Topic()
        self.titles = {rule["title"]: rule["uid"] for group in RULES["groups"] for rule in group["rules"]}
        self.apps: dict[int, subprocess.Popen] = {}

    def start(self) -> None:
        database = {"PGHOST": "127.0.0.1", "PGUSER": "postgres", "PGPASSWORD": "throwaway"}
        os.environ.update(database)
        run("docker", "run", "-d", "--name", "database", "-p", "127.0.0.1:5432:5432", "-e", "POSTGRES_PASSWORD=throwaway", os.environ["POSTGRES_IMAGE"])
        # Over the network: the image first starts a server for its own setup, which doesn't listen there
        wait_for("the database accepts connections", lambda: subprocess.run(["pg_isready", "-q"], check=False).returncode == 0, 60)
        run("psql", "-X", "-q", "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-c", "create database alerts")
        run("bash", "db/migrate.sh", env={"PGDATABASE": "alerts"})
        for login in ("shop_app", "shop_monitor"):
            run("psql", "-X", "-q", "-d", "alerts", "-v", "ON_ERROR_STOP=1", "-c", f"alter role {login} password 'throwaway'")
        (self.folder / "password").write_text("throwaway")  # for both apps and the exporter
        (self.folder / "password").chmod(0o444)
        self.start_app(8000)
        self.start_app(8001, {"DB_USER": "postgres", "STATEMENT_TIMEOUT_MS": "300"})
        self.start_monitoring()

    def start_app(self, port: int, extra: dict[str, str] | None = None) -> None:
        password = str(self.folder / "password")
        env = {**os.environ, "DB_HOST": "127.0.0.1", "DB_NAME": "alerts", "DB_PASSWORD_FILE": password, "DB_SSLMODE": "prefer", **(extra or {})}
        command = [sys.executable, "-m", "uvicorn", "shop.main:create_app", "--factory", "--port", str(port), "--no-access-log"]
        log = (self.folder / f"app-{port}.log").open("a")
        self.apps[port] = subprocess.Popen(command, cwd=ROOT / "app", env=env, stdout=log, stderr=subprocess.STDOUT)
        wait_for(f"the app on port {port} answers", lambda: answers(f"http://127.0.0.1:{port}/health"), 30)

    def stop_app(self, port: int) -> None:
        self.apps[port].terminate()
        self.apps[port].wait(timeout=30)

    def start_monitoring(self) -> None:
        (self.folder / "uri").write_text("127.0.0.1:5432/alerts?sslmode=disable&application_name=obs-exporter&connect_timeout=5")
        (self.folder / "uri").chmod(0o444)
        run("docker", "run", "-d", "--name", "postgres-exporter", "--network", "host",
            "-v", f"{self.folder}/uri:/run/secrets/db-uri:ro", "-v", f"{self.folder}/password:/run/secrets/db-password:ro",
            "-e", "DATA_SOURCE_USER=shop_monitor", self.images["postgres_exporter"], "--datasource.uri-file=/run/secrets/db-uri",
            "--datasource.pass-file=/run/secrets/db-password", "--collection-timeout=10s", "--web.listen-address=127.0.0.1:9187")  # fmt: skip

        obs = MODULE / "files/obs"
        (self.folder / "prometheus.yml").write_text(prometheus_config((obs / "prometheus.yml").read_text(encoding="utf-8")))
        run("docker", "run", "-d", "--name", "prometheus", "--network", "host", "--add-host", "postgres-exporter:127.0.0.1",
            "-v", f"{self.folder}/prometheus.yml:/etc/prometheus/prometheus.yml:ro", self.images["prometheus"],
            "--config.file=/etc/prometheus/prometheus.yml", "--web.listen-address=127.0.0.1:9090", "--web.enable-remote-write-receiver")  # fmt: skip
        wait_for("Prometheus is ready", lambda: answers("http://127.0.0.1:9090/-/ready"), 30)

        # As on the app server (files/app/compose.yaml); before Grafana, so that no source is missing when the rules start
        (self.folder / "config.alloy").write_text(alloy_config((MODULE / "files/app/config.alloy").read_text(encoding="utf-8")))
        run("docker", "run", "-d", "--name", "alloy", "--network", "host", "--pid", "host",
            "-v", f"{self.folder}/config.alloy:/etc/alloy/config.alloy:ro", "-v", "/proc:/host/proc:ro", "-v", "/sys:/host/sys:ro",
            "-v", "/:/host/root:ro,rslave", self.images["alloy"], "run", "--server.http.listen-addr=127.0.0.1:12345",
            "--storage.path=/var/lib/alloy/data", "/etc/alloy/config.alloy")  # fmt: skip
        wait_for("Alloy's figures arrive", lambda: found('up{job="node"} == 1') and found('up{job="shop",instance="127.0.0.1:8000"} == 1'), 60)

        provisioning = self.folder / "provisioning"
        for name in ("datasources", "alerting"):
            (provisioning / name).mkdir(parents=True)
        sources = replaced((obs / "grafana/datasources.yaml").read_text(encoding="utf-8"), {"${prometheus_port}": "9090", "${region}": "eu-north-1"})
        (provisioning / "datasources/files.yaml").write_text(sources)
        for name, content in zip(("rules", "notifications"), shortened(RULES, NOTIFICATIONS), strict=True):
            (provisioning / f"alerting/{name}.yaml").write_text(json.dumps(content))  # the same file names as on the server
        settings = grafana_settings((obs / "compose.yaml").read_text(encoding="utf-8"))
        settings |= {"ALERTS_TOPIC_ARN": TOPIC_ARN, "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test"}  # there: the server's role
        options = [part for name, value in settings.items() for part in ("-e", f"{name}={value}")]
        run("docker", "run", "-d", "--name", "grafana", "--network", "host", *options, "-v", f"{provisioning}:/etc/grafana/provisioning:ro", self.images["grafana"])
        wait_for("Grafana answers", lambda: answers("http://127.0.0.1:3000/api/health"), 90)

    def states(self) -> dict[str, str]:
        """State of each rule (inactive, pending, firing), by uid; a rule Grafana can't evaluate shows its error."""
        try:
            with urllib.request.urlopen("http://127.0.0.1:3000/api/prometheus/grafana/api/v1/rules", timeout=10) as answer:
                groups = json.load(answer)["data"]["groups"]
        except (urllib.error.URLError, OSError) as error:
            return {"Grafana": str(error)}
        rules = [rule for group in groups for rule in group["rules"]]
        return {self.titles.get(r["name"], r["name"]): r["state"] if r["health"] == "ok" else f"{r['health']}: {r.get('lastError', '')}" for r in rules}

    def firing(self) -> set[str]:
        return {uid for uid, state in self.states().items() if state in ("firing", "alerting")}

    def mails(self, since: int = 0) -> tuple[set[str], set[str], list[str]]:
        """What the emails from number `since` on say: alerts that fire, alerts that are over, problems."""
        now = datetime.now(ZoneInfo("Europe/Berlin")).replace(tzinfo=None)  # the emails' times, like the working hours
        firing, over, problems = set(), set(), []
        for mail in self.topic.mails[since:]:
            fires, ends, wrong = read_mail(mail, self.titles, now)
            firing |= fires
            over |= ends
            problems += wrong
        return firing, over, problems


def scenario(stack: Stack) -> None:
    import psycopg  # the app's library; only the pipeline needs it here

    def say(text: str) -> None:
        print(f"- {text}", flush=True)

    everything = set(stack.titles.values())
    print("### The alerts fire, recover and are mailed", flush=True)
    stack.start()
    took = wait_for("every rule evaluated and quiet", lambda: stack.states() == dict.fromkeys(everything, "inactive"), 120)
    say(f"{len(everything)} rules loaded, evaluated without error and quiet after {took:.0f} s")

    # 1. The database is up, and everything else goes wrong
    held = [psycopg.connect(dbname="alerts", autocommit=True) for _ in range(84)]  # of 97
    held[0].execute("begin")
    held[0].execute("select 1")  # open, and idle from now on
    held[1].execute("begin")
    held[1].execute("lock table shop.products in access exclusive mode")
    stopped: list[int] = []
    waiting = [threading.Thread(target=lambda: stopped.append(ask(f"{FAST_APP}/products/1"))) for _ in range(8)]
    for thread in waiting:
        thread.start()
    for thread in waiting:
        thread.join()
    held[1].execute("rollback")  # at once: the exporter's own queries wait for this lock too
    if stopped.count(504) < 6:
        raise SystemExit(f"::error::the time limit stopped too few statements: {stopped}")
    # Two transactions that each wait for the other's lock: PostgreSQL ends one of them after deadlock_timeout. Advisory
    # locks, so that no row is touched
    both, ended = threading.Barrier(2), []

    def take(connection: psycopg.Connection, mine: int, theirs: int) -> None:
        connection.execute("begin")
        connection.execute("select pg_advisory_xact_lock(%s)", (mine,))
        both.wait()
        try:
            connection.execute("select pg_advisory_xact_lock(%s)", (theirs,))
        except psycopg.errors.DeadlockDetected:
            ended.append(mine)
        connection.execute("rollback")

    crosswise = [threading.Thread(target=take, args=(held[3 + i], 1 + i, 2 - i)) for i in range(2)]
    for thread in crosswise:
        thread.start()
    for thread in crosswise:
        thread.join()
    if len(ended) != 1:
        raise SystemExit(f"::error::not one deadlock, but transactions ended: {ended}")
    # Slow answers: a lock on the products holds every read of them for 2 s at a time, until the alert fires. Short enough for
    # the exporter's own queries, which wait for it too (time limit 5 s)
    traffic, start = Traffic(), time.monotonic()
    while "app-slow" not in stack.firing():
        if time.monotonic() - start > 150:
            raise SystemExit(f"::error::150 s of slow answers, and app-slow did not fire: {stack.states()}")
        held[5].execute("begin")
        held[5].execute("lock table shop.products in access exclusive mode")
        time.sleep(2)
        held[5].execute("rollback")
        time.sleep(0.2)
    say(f"app-slow fired after {time.monotonic() - start:.0f} s of slow answers")
    held[2].execute("alter role shop_app connection limit 0")
    held[2].execute("select pg_terminate_backend(pid) from pg_stat_activity where usename = 'shop_app'")
    # Counted in the emails, not at one moment: the time-limit alert is over before the connection alert begins
    took = wait_for(f"emails about {sorted(WITH_THE_DATABASE_UP)} and nothing else", lambda: stack.mails()[0] == WITH_THE_DATABASE_UP, 240)
    say(f"fired and mailed after {took:.0f} s with the database up: {', '.join(sorted(WITH_THE_DATABASE_UP))}")

    held[2].execute("alter role shop_app connection limit 60")
    traffic.stop()
    for connection in held:
        connection.close()
    took = wait_for("all are over and mailed", lambda: not stack.firing() and stack.mails()[1] == WITH_THE_DATABASE_UP, 240)
    say(f"over and mailed after {took:.0f} s")

    # 2. The database stops: one alert says so, and the app's failures are not reported as a second problem
    before = len(stack.topic.mails)
    traffic = Traffic()
    run("docker", "stop", "database")
    took = wait_for("db-down fires and is mailed", lambda: stack.mails(before)[0] == WITHOUT_THE_DATABASE, 180)
    say(f"fired and mailed after {took:.0f} s without a database: db-down")
    time.sleep(75)  # longer than the app's alert would need
    if traffic.statuses.count(503) < 20:
        raise SystemExit(f"::error::the app did not fail: {traffic.statuses}")
    run("docker", "start", "database")
    # The emails also name what ended in the 15 minutes before: the first part of this test
    took = wait_for("db-down is over and mailed", lambda: not stack.firing() and "db-down" in stack.mails(before)[1], 180)
    time.sleep(75)  # the app's old failures are still in its alert's window, and an email comes at most every minute
    traffic.stop()
    firing, _, problems = stack.mails(before)
    if firing != WITHOUT_THE_DATABASE:
        problems.append(f"emails about more than the database: {sorted(firing)}")
    say(f"over and mailed after {took:.0f} s; no other alert, although the app failed {traffic.statuses.count(503)} requests")

    # 3. Sources stop reporting: the app (Alloy reports it down), then Alloy itself (nothing arrives any more)
    lose(stack, "targets-down:shop", lambda: stack.stop_app(8000), lambda: stack.start_app(8000))
    lose(stack, "targets-down:node", lambda: run("docker", "stop", "alloy"), lambda: run("docker", "start", "alloy"))

    problems += stack.mails()[2] + repeated(stack.topic.mails, stack.titles, datetime.now(ZoneInfo("Europe/Berlin")).replace(tzinfo=None))
    print(f"- {len(stack.topic.mails)} emails, problems: {len(problems)}\n")
    for mail in (stack.topic.mails[0], stack.topic.mails[-1]):
        print("```\n" + mail["Subject"] + "\n\n" + mail["Message"].strip() + "\n```")
    for problem in sorted(set(problems)):
        print(f"::error::{problem}")
    if problems:
        raise SystemExit(1)


def lose(stack: Stack, source: str, stop: Callable[[], object], start: Callable[[], object]) -> None:
    """Stops a source: the alert about it, and no other, fires and is mailed; started again, it is over and mailed."""
    before = len(stack.topic.mails)
    stop()
    took = wait_for(f"{source} fires and is mailed", lambda: stack.mails(before)[0] == {source}, 180)
    print(f"- fired and mailed after {took:.0f} s: {source}", flush=True)
    start()
    took = wait_for(f"{source} is over and mailed", lambda: not stack.firing() and source in stack.mails(before)[1], 180)
    print(f"- over and mailed after {took:.0f} s", flush=True)


def main() -> None:
    folder = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "alerts"  # noqa: S108
    folder.mkdir()
    stack = Stack(folder)
    try:
        scenario(stack)
    except BaseException:
        print("states:", stack.states(), "\nemails:", json.dumps(stack.topic.mails, indent=1))
        raise
    finally:
        for app in stack.apps.values():
            app.terminate()


if __name__ == "__main__":
    main()
