"""Makes every Grafana alert fire and recover for real, and reads the emails (pipeline only: it needs Docker and psql).

    python scripts/ci_test_alerts.py        (workflow "alerts"; prints a summary for the run's page)

Starts the database, the app, Alloy, the exporter, Prometheus and Grafana as on the servers, with the files of
terraform/modules/observability, and a stand-in for SNS that keeps what Grafana sends. Then it causes the real
failures: slow answers, no connection for the app, statements stopped by the time limit, an open transaction, a deadlock,
connections used up, a stopped database, and sources that stop reporting. Only times are shortened (shortened(), prometheus_config(),
alloy_config(), banner_rules()), so that minutes become seconds; the limits, the queries, the texts and the routing are the servers' own.

The same alerts decide the shop's banner. Its rules are tried twice: unchanged, on made-up alerts (BANNER_CASES: an hour of them in a
second), and on the real ones above, whose states Grafana writes to Prometheus. The app asks for the level there as on its server
(every 30 s, not shortened), and the test reads the bar on its page.

The way from a chart of the durations to one request leads through the same programs, so it is tried here too (try_the_dots): the app
names the trace of a duration, Alloy passes it on, Prometheus keeps it, and Grafana gets it with the chart's own question.

One more rule always fires, the heartbeat, and nobody gets it as an email. An alarm in CloudWatch, which this test doesn't have, counts its
messages. So the test measures how often they come, at the servers' own times, and sees them stop without Prometheus.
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
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "terraform/modules/observability"
RULES = json.loads((MODULE / "files/obs/alerting/rules.json").read_text(encoding="utf-8"))
NOTIFICATIONS = json.loads((MODULE / "files/obs/alerting/notifications.json").read_text(encoding="utf-8"))
BANNER = (MODULE / "files/obs/alerting/banner.yaml").read_text(encoding="utf-8")
CHARTS = json.loads((MODULE / "files/obs/grafana/service.json").read_text(encoding="utf-8"))["panels"]

TOPIC_PORT, TRACES_PORT = 4566, 4318
A_CLICK_ON_A_DOT = "/d/request?var-request_id=${__value.raw}&${__url_time_range}"  # as Grafana must have it, after reading its file
TOPIC_ARN = "arn:aws:sns:eu-north-1:123456789012:test-alerts"
HEARTBEAT, HEARTBEAT_ARN = "heartbeat", "arn:aws:sns:eu-north-1:123456789012:test-heartbeat"  # the rule, and the topic of its own
APP, FAST_APP = "http://127.0.0.1:8000", "http://127.0.0.1:8001"  # the second app has a time limit of 300 ms
WITH_THE_DATABASE_UP = {
    "app-slow", "app-errors", "app-no-connection", "db-statement-timeouts", "db-long-transaction", "db-connections-high", "db-deadlocks",
}  # fmt: skip
WITHOUT_THE_DATABASE = {"db-down"}
SOURCES = {"targets-down:shop", "targets-down:node"}  # the app stopped (Alloy reports it down), then Alloy itself
LABELS = {rule["uid"]: rule.get("labels", {}) for group in RULES["groups"] for rule in group["rules"]}
BANNER_ALERTS = {uid for uid, labels in LABELS.items() if labels.get("banner") == "degraded"}


# --- The servers' files, with shorter times --------------------------------------------------


def replaced(text: str, pairs: dict[str, str]) -> str:
    for old, new in pairs.items():
        if old not in text:
            raise ValueError(f"{old!r} is not in {text[:200]!r}: this script and the alert files no longer fit together")
        text = text.replace(old, new)
    return text


def shortened(rules: dict, notifications: dict) -> tuple[dict, dict]:
    """The alert files for this test: the same rules and texts, with minutes turned into seconds. The heartbeat keeps its times."""
    rules, notifications = copy.deepcopy(rules), copy.deepcopy(notifications)
    answers = {"[5m]": "[30s]", "[10m]": "[1m]"}  # the window of the answers, and how long the database must have been up
    expressions = {"app-no-connection": {"[2m]": "[30s]"}, "db-statement-timeouts": {"offset 10m": "offset 1m"}, "db-deadlocks": {"[10m]": "[1m]"},
                   "app-slow": answers, "app-errors": answers, "targets-down": {"[1m]": "[20s]"}}  # fmt: skip
    for group in rules["groups"]:
        if group["folder"] == "Heartbeat":
            continue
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
        if route["receiver"] == "alerts-topic":
            # Not shorter than a minute: Grafana repeats what is over every 30 s (fixed), and each email would hold another part of it
            route.update(active_time_intervals=["always"], group_wait="1s", group_interval="60s")
    for contact in notifications["contactPoints"]:
        contact["receivers"][0]["settings"]["api_url"] = f"http://127.0.0.1:{TOPIC_PORT}"
    return rules, notifications


def prometheus_config(text: str) -> str:
    """The monitoring server's Prometheus, scraping every 5 s. The second app, which the servers don't have, it scrapes itself."""
    text = replaced(text, {"scrape_interval: 15s": "scrape_interval: 5s", "scrape_interval: 30s": "scrape_interval: 5s",
                           "scrape_timeout: 15s": "scrape_timeout: 5s"})  # fmt: skip
    return text.rstrip("\n") + '\n  - job_name: shop\n    static_configs:\n      - targets: ["127.0.0.1:8001"]\n'


def banner_rules(text: str) -> str:
    """The banner's rules, worked out as often as this test's Grafana needs it."""
    return replaced(text, {"interval: 30s": "interval: 5s", "offset 30s": "offset 5s"})


def alloy_config(text: str) -> str:
    """The app server's Alloy: it scrapes the first app and the runner, every 5 s, and pushes to Prometheus. Each scrape gets a
    time limit below that: Alloy's own, 10 s, would be longer, and Alloy then starts nothing."""
    return replaced(text, {"${app_port}": "8000", "${remote_write_url}": "http://127.0.0.1:9090/api/v1/write",
                           'scrape_interval = "15s"': 'scrape_interval = "5s"\n  scrape_timeout  = "4s"'})  # fmt: skip


def prometheus_options(compose: str) -> list[str]:
    """Prometheus' options on the server: what it accepts and what it keeps."""
    service = compose.split("\n  prometheus:\n", 1)[1].split("\n    volumes:\n", 1)[0]
    return re.findall(r"^      - (--\S+)", service, re.MULTILINE)


def grafana_settings(compose: str) -> dict[str, str]:
    """Grafana's environment on the server."""
    service = compose.split("\n  grafana:\n", 1)[1].split("\n  postgres-exporter:\n", 1)[0]
    found = dict(re.findall(r"^      (GF_[A-Z_]+): (.+)$", service, re.MULTILINE))
    return {name: value.strip('"').replace("${grafana_port}", "3000") for name, value in found.items()}


def images() -> dict[str, str]:
    """The servers' images, pinned in the module."""
    text = (MODULE / "variables.tf").read_text(encoding="utf-8")
    return dict(re.findall(r'^    ([a-z_]+)\s+= "([^"]+@sha256:[0-9a-f]{64})"$', text, re.MULTILINE))


# --- The banner's level, on made-up alerts ----------------------------------------------------

# What happens | alerts that fire, each from one minute to another | the level at some minutes
BANNER_CASES: list[tuple[str, list[tuple[str, float, float]], dict[float, int]]] = [
    ("no alert", [], {1: 0, 30: 0}),
    ("one alert", [("app-slow", 5, 10)], {4: 0, 6: 1, 9: 1, 11: 0, 30: 0}),
    (
        "one failure fires every banner alert, one after the other",
        [("app-no-connection", 5, 9), ("app-errors", 6, 12), ("app-slow", 14, 18), ("db-statement-timeouts", 22, 27)],
        {6: 1, 13: 0, 15: 1, 23: 1, 26: 1, 28: 0},
    ),
    ("the same alert, again and again within 5 minutes", [("app-slow", at, at + 2) for at in range(5, 40, 5)], {6: 1, 16: 1, 26: 1, 36: 1, 38: 0}),
    ("3 incidents within an hour", [("app-slow", 5, 8), ("app-errors", 20, 23), ("app-slow", 40, 43)], {21: 1, 39: 0, 41: 2, 44: 2, 64: 2, 67: 0}),
    ("3 incidents in more than an hour", [("app-slow", 5, 8), ("app-slow", 40, 43), ("app-slow", 70, 73)], {41: 1, 71: 1, 74: 0}),
    ("one long incident", [("app-slow", 5, 100)], {6: 1, 60: 1, 99: 1, 101: 0}),
    ("alerts a visitor doesn't notice", [(uid, 5, 10) for uid in sorted(set(LABELS) - BANNER_ALERTS)], {6: 0, 9: 0}),
]


def states_of(uid: str, state: str, spans: list[tuple[float, float]], until: float) -> dict[str, str]:
    """The states of one alert as Grafana writes them, every 30 s: 1 while it lasts, and at its end the mark that it is over."""
    values = ["_"] * int(until * 2 + 1)
    for start, end in spans:
        values[int(start * 2) : int(end * 2)] = ["1"] * int((end - start) * 2)
        if end <= until:
            values[int(end * 2)] = "stale"
    labels = {"alertname": uid, "alertstate": state, "grafana_folder": "Alerts", "grafana_rule_uid": uid, **LABELS[uid]}
    return {"series": "GRAFANA_ALERTS{" + ", ".join(f'{name}="{value}"' for name, value in labels.items()) + "}", "values": " ".join(values)}


def banner_tests(rules_file: str) -> dict:
    """BANNER_CASES as promtool reads them. Every case also has an alert that is only pending: it doesn't count yet."""
    tests = []
    for name, alerts, levels in BANNER_CASES:
        until = max(levels)
        spans = {uid: [(start, end) for other, start, end in alerts if other == uid] for uid, _, _ in alerts}
        series = [states_of(uid, "firing", found, until) for uid, found in spans.items()]
        series.append(states_of("app-errors", "pending", [(0, until)], until))
        asked = [
            {"expr": "shop:banner_level", "eval_time": f"{int(minute * 60)}s", "exp_samples": [{"labels": "shop:banner_level", "value": level}]}
            for minute, level in levels.items()
        ]
        tests.append({"name": name, "interval": "30s", "input_series": series, "promql_expr_test": asked})
    return {"rule_files": [rules_file], "evaluation_interval": "30s", "tests": tests}


# --- The emails ------------------------------------------------------------------------------

# An alert about one of several sources names it after the title ("Monitoring lost a source: node")
ALARM = re.compile(r"^ALARM: (.+?)(?:: ([a-z_]+))? \(since (\d{1,2} [A-Z][a-z]{2} \d\d:\d\d)\)$")
OK = re.compile(r"^OK again: (.+?)(?:: ([a-z_]+))? \(from \d{1,2} [A-Z][a-z]{2} \d\d:\d\d to \d\d:\d\d\)$")
RUNBOOKS = "https://github.com/stevanoskia/aws-datasite/blob/main/docs/runbooks/"


class Topic:
    """Stands in for SNS: takes Grafana's calls, keeps the emails, and notes when each heartbeat came."""

    def __init__(self, port: int = TOPIC_PORT) -> None:
        self.mails: list[dict[str, str]] = []
        self.beats: list[float] = []
        topic = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                form = {name: values[0] for name, values in urllib.parse.parse_qs(body).items()}
                if form.get("TopicArn") == HEARTBEAT_ARN:
                    topic.beats.append(time.monotonic())
                else:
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


class TraceStore:
    """Stands in for Tempo: keeps the ID of every trace the app sends."""

    def __init__(self, port: int = TRACES_PORT) -> None:
        self.ids: set[str] = set()
        store = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                store.ids.update(re.findall(r'"traceId": ?"([0-9a-f]{32})"', self.rfile.read(int(self.headers["Content-Length"])).decode()))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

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


def ask_prometheus(query: str) -> list[dict]:
    """What Prometheus answers now; nothing if it doesn't answer."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:9090/api/v1/query?{urllib.parse.urlencode({'query': query})}", timeout=5) as answer:
            return json.load(answer)["data"]["result"]
    except (urllib.error.URLError, OSError, KeyError, ValueError):
        return []


def found(query: str) -> bool:
    """Whether Prometheus has a value for the query now."""
    return bool(ask_prometheus(query))


def fired(since: str) -> dict[str, str]:
    """The alerts that fired in this time, as Prometheus knows them from Grafana: uid, and the banner's label ("" without one)."""
    series = ask_prometheus(f'count by (grafana_rule_uid, banner) (max_over_time(GRAFANA_ALERTS{{alertstate="firing"}}[{since}]))')
    return {one["metric"]["grafana_rule_uid"]: one["metric"].get("banner", "") for one in series}


def dots(target: dict) -> set[str]:
    """The trace IDs next to the durations of a chart, by the question that Grafana's page asks for it."""
    question = {**target, "datasource": {"type": "prometheus", "uid": "prometheus"}, "range": True, "intervalMs": 5000, "maxDataPoints": 500}
    body = json.dumps({"queries": [question], "from": "now-5m", "to": "now"}).encode()
    request = urllib.request.Request("http://127.0.0.1:3000/api/ds/query", data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:
            frames = json.load(answer)["results"][target["refId"]].get("frames", [])
    except (urllib.error.URLError, OSError, LookupError, ValueError):
        return set()
    ids = set()
    for frame in frames:
        names = [field["name"] for field in frame["schema"]["fields"]]
        if "trace_id" in names:
            ids.update(frame["data"]["values"][names.index("trace_id")])
    return ids


def ask(url: str, headers: dict[str, str] | None = None) -> int:
    """Status of one request."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=40) as answer:
            return answer.status
    except urllib.error.HTTPError as error:
        return error.code
    except (urllib.error.URLError, OSError):
        return 0


def bar() -> str:
    """The kind of bar on a page of the app, "" without one. The order form: the only page with no statement, so it always answers."""
    try:
        with urllib.request.urlopen(f"{APP}/shop/order", timeout=10) as answer:
            page = answer.read().decode()
    except (urllib.error.URLError, OSError) as error:
        return f"no answer: {error}"
    return "".join(re.findall(r'<p class="banner ([a-z]+)"', page))


def history(uid: str) -> list[str]:
    """The states an alert went through, as its page in Grafana shows them."""
    asked = urllib.parse.urlencode({"ruleUID": uid, "from": int(time.time()) - 3600, "to": int(time.time()) + 60})
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:3000/api/v1/rules/history?{asked}", timeout=10) as answer:
            return json.load(answer)["data"]["values"][3]  # time, text, state before, state after, values
    except (urllib.error.URLError, OSError, LookupError, ValueError) as error:
        return [f"no answer: {error}"]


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
        self.folder, self.images, self.topic, self.traces = folder, images(), Topic(), TraceStore()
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
        self.start_app(8000, {"TRACES_ADDRESS": f"127.0.0.1:{TRACES_PORT}"})
        self.start_app(8001, {"DB_USER": "postgres", "STATEMENT_TIMEOUT_MS": "300"})
        self.start_monitoring()

    def start_app(self, port: int, extra: dict[str, str] | None = None) -> None:
        password = str(self.folder / "password")
        env = {**os.environ, "DB_HOST": "127.0.0.1", "DB_NAME": "alerts", "DB_PASSWORD_FILE": password, "DB_SSLMODE": "prefer",
               "PROMETHEUS_ADDRESS": "127.0.0.1:9090", **(extra or {})}  # fmt: skip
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
        (self.folder / "banner.yaml").write_text(banner_rules(BANNER))
        run("docker", "run", "-d", "--name", "prometheus", "--network", "host", "--add-host", "postgres-exporter:127.0.0.1",
            "-v", f"{self.folder}/prometheus.yml:/etc/prometheus/prometheus.yml:ro",
            "-v", f"{self.folder}/banner.yaml:/etc/prometheus/banner.yaml:ro", self.images["prometheus"],
            *prometheus_options((obs / "compose.yaml").read_text(encoding="utf-8")), "--web.listen-address=127.0.0.1:9090")  # fmt: skip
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
        places = {"${prometheus_port}": "9090", "${region}": "eu-north-1", "${monitor_login}": "shop_monitor", "${db_name}": "alerts"}
        sources = replaced((obs / "grafana/datasources.yaml").read_text(encoding="utf-8"), places)
        (provisioning / "datasources/files.yaml").write_text(sources)
        for name, content in zip(("rules", "notifications"), shortened(RULES, NOTIFICATIONS), strict=True):
            (provisioning / f"alerting/{name}.yaml").write_text(json.dumps(content))  # the same file names as on the server
        settings = grafana_settings((obs / "compose.yaml").read_text(encoding="utf-8"))
        settings |= {"ALERTS_TOPIC_ARN": TOPIC_ARN, "HEARTBEAT_TOPIC_ARN": HEARTBEAT_ARN}
        settings |= {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test"}  # there: the server's role
        options = [part for name, value in settings.items() for part in ("-e", f"{name}={value}")]
        # The login of its data source "Database", as on a server whose password is not set yet: empty files. The alerts must work all the same
        for name in ("db-address", "db-password", "rds-ca.pem"):
            (self.folder / name).touch()
            options += ["-v", f"{self.folder}/{name}:/run/secrets/{name}:ro"]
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
        return {uid for uid, state in self.states().items() if state in ("firing", "alerting")} - {HEARTBEAT}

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
    try_banner_cases(stack)
    stack.start()
    quiet = dict.fromkeys(everything, "inactive") | {HEARTBEAT: "firing"}
    took = wait_for("every rule evaluated and quiet, but the heartbeat", lambda: stack.states() == quiet, 120)
    say(f"{len(everything)} rules loaded, evaluated without error and quiet after {took:.0f} s, but the heartbeat")
    try_the_dots(stack)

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
    wait_for("the banner's level is 1 (degraded)", lambda: found("shop:banner_level == 1"), 30)
    wait_for("the pages show the bar", lambda: bar() == "degraded", 40)  # the app asks every 30 s
    wrong = {uid: label for uid, label in fired("15m").items() if label != LABELS[uid].get("banner", "")}
    if wrong or set(fired("15m")) != WITH_THE_DATABASE_UP | {HEARTBEAT}:
        raise SystemExit(f"::error::Prometheus knows other alerts than Grafana fired, or other labels: {fired('15m')}")

    held[2].execute("alter role shop_app connection limit 60")
    traffic.stop()
    for connection in held:
        connection.close()
    took = wait_for("all are over and mailed", lambda: not stack.firing() and stack.mails()[1] == WITH_THE_DATABASE_UP, 240)
    say(f"over and mailed after {took:.0f} s")
    # Within a minute: without Grafana's mark that an alert is over, Prometheus would show it for 5 minutes more
    took = wait_for("the banner is gone", lambda: found("shop:banner_level == 0"), 60)
    shown = wait_for("the pages show no bar", lambda: bar() == "", 40)
    say(f"the banner's level was 1 (degraded) and is 0 again, {took:.0f} s after the last email; the pages showed the bar, and {shown:.0f} s later no more")
    if not any(state.startswith("Alerting") for state in history("app-slow")):
        raise SystemExit(f"::error::Grafana's own history doesn't show that app-slow fired: {history('app-slow')}")

    # 2. The database stops: one alert says so, and the app's failures are not reported as a second problem
    before = len(stack.topic.mails)
    traffic = Traffic()
    run("docker", "stop", "database")
    took = wait_for("db-down fires and is mailed", lambda: stack.mails(before)[0] == WITHOUT_THE_DATABASE, 180)
    say(f"fired and mailed after {took:.0f} s without a database: db-down")
    time.sleep(75)  # longer than the app's alert would need
    if "db-down" not in fired("2m") or not found("shop:banner_level == 0") or bar():
        raise SystemExit(f"::error::the stopped database must be known to Prometheus, and is no banner: {fired('2m')}, {bar()}")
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

    # All of it was one incident for the banner, although every banner alert fired
    for what, query in (("level was above 1", "max_over_time(shop:banner_level[1h]) > 1"), ("counted no single incident", "(sum(count_over_time(shop:banner_incident_start[1h])) or vector(0)) != 1")):
        if found(query) or not found("shop:banner_level"):
            problems.append(f"the banner's {what}: {ask_prometheus(query)}")

    # 4. The heartbeat: often enough for the alarm all the time, gone without Prometheus, and back by itself
    before = len(stack.topic.mails)
    problems += try_the_heartbeat(stack)

    # db-down fired twice, so the second time may say what the first one said
    now = datetime.now(ZoneInfo("Europe/Berlin")).replace(tzinfo=None)
    problems += stack.mails()[2] + repeated(stack.topic.mails[:before], stack.titles, now) + repeated(stack.topic.mails[before:], stack.titles, now)
    print(f"- {len(stack.topic.mails)} emails, problems: {len(problems)}\n")
    for mail in (stack.topic.mails[0], stack.topic.mails[-1]):
        print("```\n" + mail["Subject"] + "\n\n" + mail["Message"].strip() + "\n```")
    for problem in sorted(set(problems)):
        print(f"::error::{problem}")
    if problems:
        raise SystemExit(1)


def try_the_dots(stack: Stack) -> None:
    """A duration on a chart of the dashboard "Service" leads to its request: the ID next to it is the one of a trace that the app sent."""
    with urllib.request.urlopen("http://127.0.0.1:3000/api/datasources/uid/prometheus", timeout=10) as answer:
        (leads,) = json.load(answer)["jsonData"]["exemplarTraceIdDestinations"]
    if (leads["name"], leads["url"]) != ("trace_id", A_CLICK_ON_A_DOT):
        raise SystemExit(f"::error::a click on a dot would lead to {leads}")
    marked = [target for panel in CHARTS for target in panel.get("targets", []) if target.get("exemplar")]
    ours = [uuid.uuid4().hex for _ in range(5)]
    for trace in ours:
        ask(f"{APP}/products/1", {"X-Request-ID": trace})
        time.sleep(1)
    seen: dict[str, set[str]] = {}

    def arrived() -> bool:
        seen.update({target["expr"]: dots(target) for target in marked})
        # Prometheus keeps the newest one of each scrape, and Grafana leaves some out: one of ours is enough, but none may be unknown
        return all(ids & set(ours) and ids <= stack.traces.ids for ids in seen.values())

    took = wait_for("the charts of the durations know the traces of our requests", arrived, 60)
    print(f"- {len(marked)} charts name the traces of single requests ({took:.0f} s later: {[len(ids) for ids in seen.values()]} dots)", flush=True)


def try_banner_cases(stack: Stack) -> None:
    """The servers' banner rules, unchanged, on made-up alerts."""
    folder = stack.folder / "cases"
    folder.mkdir()
    (folder / "banner.yaml").write_text(BANNER)
    (folder / "cases.yaml").write_text(json.dumps(banner_tests("banner.yaml"), indent=1))  # JSON is YAML
    run("docker", "run", "--rm", "--entrypoint", "promtool", "-v", f"{folder}:/cases:ro", stack.images["prometheus"], "test", "rules", "/cases/cases.yaml")
    print(f"- the banner's level is right in {len(BANNER_CASES)} made-up cases: {'; '.join(name for name, _, _ in BANNER_CASES)}", flush=True)


def lose(stack: Stack, source: str, stop: Callable[[], object], start: Callable[[], object]) -> None:
    """Stops a source: the alert about it, and no other, fires and is mailed; started again, it is over and mailed."""
    before = len(stack.topic.mails)
    stop()
    took = wait_for(f"{source} fires and is mailed", lambda: stack.mails(before)[0] == {source}, 180)
    print(f"- fired and mailed after {took:.0f} s: {source}", flush=True)
    start()
    took = wait_for(f"{source} is over and mailed", lambda: not stack.firing() and source in stack.mails(before)[1], 180)
    print(f"- over and mailed after {took:.0f} s", flush=True)


def try_the_heartbeat(stack: Stack) -> list[str]:
    """What is wrong with the heartbeat: its pace until now, its end without Prometheus, and its return, also after a restart of Grafana."""
    problems, beats = [], stack.topic.beats
    pauses = [later - earlier for earlier, later in zip(beats, beats[1:], strict=False)] or [float("inf")]
    print(f"- {len(beats)} heartbeats until now, {min(pauses):.0f} to {max(pauses):.0f} s apart", flush=True)
    if max(pauses) > 150:  # the alarm counts them in periods of 5 minutes: two in each
        problems.append(f"the heartbeats came too rarely for the alarm that counts them: {max(pauses):.0f} s apart")

    # Without Prometheus no rule gets an answer. db-down says so, and what can't work out alerts must not say that it can
    before, stopped = len(stack.topic.mails), time.monotonic()
    run("docker", "stop", "prometheus")
    wait_for("db-down fires and is mailed without Prometheus", lambda: stack.mails(before)[0] == WITHOUT_THE_DATABASE, 180)
    time.sleep(max(0.0, stopped + 170 - time.monotonic()))  # two or more beats would have come
    last = max(beats[-1] - stopped, 0)
    print(f"- without Prometheus: db-down was mailed, and the last heartbeat came after {last:.0f} s", flush=True)
    if last > 75:
        problems.append(f"the heartbeat went on for {last:.0f} s without Prometheus")
    counted, started = len(beats), time.monotonic()
    run("docker", "start", "prometheus")
    wait_for("the heartbeat is back with Prometheus", lambda: len(beats) > counted, 180)
    print(f"- back {beats[counted] - started:.0f} s after Prometheus' start", flush=True)
    wait_for("db-down is over and mailed", lambda: not stack.firing() and "db-down" in stack.mails(before)[1], 180)

    # As every evening and morning, and at every apply
    mails = len(stack.topic.mails)
    run("docker", "stop", "grafana")
    counted, started = len(beats), time.monotonic()
    run("docker", "start", "grafana")
    wait_for("the heartbeat is back after Grafana's start", lambda: len(beats) > counted, 180)
    print(f"- back {beats[counted] - started:.0f} s after Grafana's start", flush=True)
    if len(stack.topic.mails) > mails:
        problems.append(f"Grafana's start sent {len(stack.topic.mails) - mails} emails")
    return problems


def main() -> None:
    folder = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "alerts"  # noqa: S108
    folder.mkdir()
    stack = Stack(folder)
    try:
        scenario(stack)
    except BaseException:
        print("states:", stack.states(), "\nheartbeats:", len(stack.topic.beats), "\nemails:", json.dumps(stack.topic.mails, indent=1))
        raise
    finally:
        for app in stack.apps.values():
            app.terminate()


if __name__ == "__main__":
    main()
