"""Grafana's alert rules and where they go (terraform/modules/observability/files/obs/alerting), and the script that tries
them out in the pipeline (scripts/ci_test_alerts.py).

What would hurt: an alert that can never fire or reaches nobody, an email without instructions, emails every morning while
the servers start, the account's number in a file that goes through a public pipeline log, or a banner that never shows.
"""

import fnmatch
import json
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_deploy_scripts import shell_path
from test_infra_workflow import BASH
from test_observability_files import datasources, jobs_that_exist

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_test_alerts as live  # noqa: E402

MODULE = ROOT / "terraform/modules/observability"
RULES = {rule["uid"]: rule for group in live.RULES["groups"] for rule in group["rules"]}
TITLES = {rule["title"]: uid for uid, rule in RULES.items()}


def expression(uid: str) -> str:
    return RULES[uid]["data"][0]["model"]["expr"]


def seconds(duration: str) -> int:
    number, unit = re.fullmatch(r"(\d+)(s|m|h)", duration).groups()
    return int(number) * {"s": 1, "m": 60, "h": 3600}[unit]


# --- The rules -------------------------------------------------------------------------------


def test_every_rule_compares_its_query_with_its_limit():
    # Another reference, and Grafana would alert on the bare value: always, or never
    for uid, rule in RULES.items():
        query, limit = rule["data"]
        assert (query["refId"], query["model"]["refId"], query["datasourceUid"], query["model"]["instant"]) == ("A", "A", "prometheus", True), uid
        assert (limit["refId"], limit["model"]["refId"], limit["datasourceUid"]) == ("B", "B", "__expr__"), uid
        assert (rule["condition"], limit["model"]["type"], limit["model"]["expression"]) == ("B", "threshold", "A"), uid


def test_every_alert_has_the_runbook_its_email_links():
    for uid, rule in RULES.items():
        assert rule["annotations"]["runbook_url"] == f"{live.RUNBOOKS}{uid}.md", uid
        runbook = ROOT / f"docs/runbooks/{uid}.md"
        assert runbook.is_file(), f"{uid}: no runbook"
        assert f"`{uid}`" in runbook.read_text(encoding="utf-8"), f"{runbook.name} doesn't name its alert"
        assert len(rule["annotations"]["summary"]) > 40, f"{uid}: the email wouldn't say what happened"


APP = "".join((ROOT / f"app/shop/{name}.py").read_text(encoding="utf-8") for name in ("observe", "database"))


def test_the_rules_ask_for_things_that_exist():
    # A metric, a label or a job that doesn't exist gives no value, and the rule is quiet for good
    defined = set(re.findall(r'(?:Counter|Histogram|Gauge|GaugeMetricFamily)\(\s*"([a-z_]+)"', APP))
    labelled = {name: set(re.findall(r'"([a-z_]+)"', labels)) for name, labels in re.findall(r'(?:Counter|Histogram)\(\s*"([a-z_]+)",\s*"[^"]*",\s*\[([^\]]*)\]', APP)}
    assert {"shop_errors", "shop_http_request_duration_seconds"} <= labelled.keys(), "the app's metrics were not found in its code"
    for uid in RULES:
        for metric, selector in re.findall(r"\b(shop_[a-z_]+)(?:\{([^}]*)\})?", re.sub(r'"[^"]*"', '""', expression(uid))):
            base = re.sub(r"_(total|bucket|sum|count)$", "", metric)
            assert base in defined, f"{uid}: the app has no metric {metric}"
            allowed = labelled.get(base, set()) | {"job"} | ({"le"} if metric.endswith("_bucket") else set())
            assert set(re.findall(r"(\w+)\s*[=!]", selector)) <= allowed, f"{uid}: {metric} has no such label: {selector}"
        for job in re.findall(r'job="([^"]+)"', expression(uid)):
            assert job in jobs_that_exist(), f"{uid}: no job {job}"


def test_the_slow_answers_are_counted_at_a_bucket_edge():
    # The limit is read from the app's histogram: without a bucket at 0.5 s, the series le="0.5" doesn't exist
    buckets = re.search(r"^BUCKETS = \(([^)]*)\)", APP, re.MULTILINE).group(1)
    assert "0.5" in [value.strip() for value in buckets.split(",")]
    assert 'le="0.5"' in expression("app-slow") and RULES["app-slow"]["data"][1]["model"]["conditions"][0]["evaluator"]["params"] == [5]


def test_every_source_is_watched():
    # A source that sends nothing has no up series at all: each one needs its own absent_over_time(). Prometheus itself
    # isn't one: when it is gone, no rule gets an answer, and db-down says so
    watched = set(re.search(r'up\{job=~"([^"]+)"\}', expression("targets-down")).group(1).split("|"))
    missing = set(re.findall(r'absent_over_time\(up\{job="([^"]+)"\}', expression("targets-down")))
    assert watched == missing == jobs_that_exist() - {"prometheus"}


def test_the_connection_alert_counts_every_way_to_get_no_connection():
    source = (ROOT / "app/shop/errors.py").read_text(encoding="utf-8")
    no_use_of_the_database = re.search(r"# The database can't be used.*?\n(.*?)# The request doesn't fit", source, re.DOTALL).group(1)
    kinds = set(re.findall(r'Kind\("([a-z_]+)", 503', no_use_of_the_database)) - {"transaction_conflict", "database_resources"}
    assert set(re.search(r'kind=~"([^"]+)"', expression("app-no-connection")).group(1).split("|")) == kinds
    assert 'Kind("statement_timeout", 504' in source and 'kind="statement_timeout"' in expression("db-statement-timeouts")


def test_only_the_database_alert_speaks_when_nothing_is_known():
    # No data or no Prometheus: one email, not five
    for uid, rule in RULES.items():
        wanted = "Alerting" if uid == "db-down" else "OK"
        assert (rule["noDataState"], rule["execErrState"]) == (wanted, wanted), uid


def test_one_failure_gives_one_alert():
    # While the database is down, the app's failures are no second problem. And once it is back, the failures of the last
    # minutes are still in the window: the alert must wait longer than that
    assert ' and on() (min(pg_up{job="postgres"}) == 1)' in expression("app-no-connection")
    window = re.search(r"\[(\d+[sm])\]", expression("app-no-connection")).group(1)
    assert seconds(RULES["app-no-connection"]["for"]) > seconds(window) + 30
    # The answers' alerts wait until the database has been up for longer than their window, plus a minute for the app to
    # find it again: else every morning start would end in an email at 07:10
    for rules in (live.RULES, live.shortened(live.RULES, live.NOTIFICATIONS)[0]):
        for uid in ("app-slow", "app-errors"):
            (query,) = [rule["data"][0]["model"]["expr"] for group in rules["groups"] for rule in group["rules"] if rule["uid"] == uid]
            gate = re.search(r' and on\(\) \(min\(min_over_time\(pg_up\{job="postgres"\}\[(\d+[sm])\]\)\) == 1\) or vector\(0\)$', query)
            assert gate, uid
            windows = {seconds(found) for found in re.findall(r"\[(\d+[sm])\]", query[: gate.start()])}
            assert len(windows) == 1 and seconds(gate.group(1)) >= windows.pop() + 30, uid


# --- The banner ------------------------------------------------------------------------------


def test_the_banner_counts_what_a_visitor_notices():
    # Not db-down: the app has a page of its own for that, and the database is away at every morning's start
    assert live.BANNER_ALERTS == {"app-no-connection", "db-statement-timeouts", "app-slow", "app-errors"}
    assert all(labels in ({}, {"banner": "degraded"}) for labels in live.LABELS.values()), live.LABELS


def test_the_alerts_states_reach_the_banner_s_rules():
    # Any of these names wrong, and there is no error anywhere: only no banner
    compose = (MODULE / "files/obs/compose.yaml").read_text(encoding="utf-8")
    settings = live.grafana_settings(compose)
    # Both: "annotations" is what an alert's page in Grafana shows
    places = [settings[f"GF_UNIFIED_ALERTING_STATE_HISTORY_{name}"] for name in ("BACKEND", "PRIMARY", "SECONDARIES")]
    assert places == ["multiple", "annotations", "prometheus"]
    target = datasources()[settings["GF_UNIFIED_ALERTING_STATE_HISTORY_PROMETHEUS_TARGET_DATASOURCE_UID"]]
    assert re.search(r"^      prometheusType: Prometheus\b", target, re.MULTILINE), "Grafana would write to /api/v1/push, which Prometheus doesn't have"
    assert "GF_UNIFIED_ALERTING_STATE_HISTORY_PROMETHEUS_METRIC_NAME" not in settings and "max(GRAFANA_ALERTS{" in live.BANNER
    # The rules: loaded by Prometheus, from where the container gets them, from the file the server gets
    loaded = re.search(r"^rule_files: \[(\S+)\]$", (MODULE / "files/obs/prometheus.yml").read_text(encoding="utf-8"), re.MULTILINE).group(1)
    name = re.search(rf"^      - \./(\S+):{re.escape(loaded)}:ro$", compose, re.MULTILINE).group(1)
    main = (MODULE / "main.tf").read_text(encoding="utf-8")
    assert re.search(rf'^    "{re.escape(name)}"\s+= file\("\$\{{path\.module\}}/files/obs/alerting/banner\.yaml"\)$', main, re.MULTILINE)


def test_an_incident_starts_once():
    # "None before" must look back exactly one evaluation: from now on, the rule would see itself and never start anything;
    # from further back, a start would count at several evaluations
    for rules in (live.BANNER, live.banner_rules(live.BANNER)):
        assert re.search(r"^    interval: (\S+)$", rules, re.MULTILINE).group(1) == re.search(r"\] offset (\S+)\)", rules).group(1)


# --- Where they go ---------------------------------------------------------------------------


def test_every_rule_reaches_the_topic():
    (contact,), (policy,) = live.NOTIFICATIONS["contactPoints"], live.NOTIFICATIONS["policies"]
    (receiver,), (route,) = contact["receivers"], policy["routes"]
    assert policy["receiver"] == route["receiver"] == contact["name"]
    folders = {group["folder"] for group in live.RULES["groups"]}
    assert route["object_matchers"] == [["grafana_folder", "=", folder] for folder in folders]
    assert receiver["type"] == "sns" and receiver["disableResolveMessage"] is False  # the recovery is mailed too


def test_the_emails_keep_to_the_servers_hours():
    (hours,) = live.NOTIFICATIONS["muteTimes"]
    assert live.NOTIFICATIONS["policies"][0]["routes"][0]["active_time_intervals"] == [hours["name"]]
    ((interval,), (span,)) = hours["time_intervals"], hours["time_intervals"][0]["times"]
    scheduler = (ROOT / "terraform/modules/scheduler/variables.tf").read_text(encoding="utf-8")
    start, stop = (int(re.search(rf'cron\(0 (\d+) {rest}', scheduler).group(1)) for rest in (r"\? \* MON-FRI", r"\* \* \?"))
    assert f'"{interval["location"]}"' in scheduler and interval["weekdays"] == ["monday:friday"]
    # The database needs up to 6 minutes after the start, and the app fails until then
    assert f"{start:02}:07" <= span["start_time"] <= f"{start:02}:30" and span["end_time"] == f"{stop:02}:00"


def test_nobody_gets_the_same_email_again_and_again():
    # Grafana sends what is over again for 15 minutes, each rule every 30 to 60 s. Emails in shorter steps would each hold
    # another part of it, so each would count as news
    for notifications in (live.NOTIFICATIONS, live.shortened(live.RULES, live.NOTIFICATIONS)[1]):
        assert seconds(notifications["policies"][0]["routes"][0]["group_interval"]) >= 60


def test_no_key_and_no_account_in_the_files():
    text = json.dumps([live.RULES, live.NOTIFICATIONS])
    assert "arn:" not in text and not re.search(r"\d{12}|access_key|secret_key", text)
    settings = live.NOTIFICATIONS["contactPoints"][0]["receivers"][0]["settings"]
    assert settings["topic_arn"] == "$ALERTS_TOPIC_ARN" and settings["sigv4"] == {"region": "eu-north-1"}
    # Grafana fills in $NAME from its environment there, and only there: any other $ would be emptied
    assert (settings["subject"] + settings["message"]).count("$") == 0


SERVER_SCRIPT = (MODULE / "scripts/alerts_topic.sh").read_text(encoding="utf-8")


def on_the_server(folder: Path, answer: str) -> tuple[int, str, Path]:
    (folder / "aws").write_text(f'#!/usr/bin/env bash\necho "$*" >> "{folder.as_posix()}/calls"\n{answer}\n', newline="\n")
    (folder / "aws").chmod(0o755)
    (folder / "new").mkdir()
    head = f"set -euo pipefail\nPATH=\"{shell_path(folder)}:$PATH\"\nnew='{(folder / 'new').as_posix()}'\nREGION=eu-north-1\nALERTS_TOPIC=test-alerts\n"
    (folder / "script.sh").write_text(head + SERVER_SCRIPT + "\necho went-on\n", newline="\n")
    done = subprocess.run([BASH, (folder / "script.sh").as_posix()], capture_output=True, text=True, check=False)
    return done.returncode, done.stdout + done.stderr, folder / "new/.env"


def test_the_server_puts_the_topic_s_address_together(tmp_path):
    code, output, env = on_the_server(tmp_path, "echo 123456789012")
    assert code == 0, output
    assert env.read_text() == "ALERTS_TOPIC_ARN=arn:aws:sns:eu-north-1:123456789012:test-alerts\n"
    assert "ALERTS_TOPIC_ARN: " in (MODULE / "files/obs/compose.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize("answer", ["echo None", "echo", "echo denied >&2; exit 254"])
def test_without_its_topic_grafana_is_not_started(tmp_path, answer):
    # It would start and evaluate, and every alert would go nowhere
    code, output, env = on_the_server(tmp_path, answer)
    assert code != 0 and not env.exists() and "went-on" not in output


# --- The live test ---------------------------------------------------------------------------


def test_the_live_test_changes_only_times():
    rules, notifications = live.shortened(live.RULES, live.NOTIFICATIONS)
    for group in rules["groups"]:
        for short in group["rules"]:
            real = RULES[short["uid"]]
            for key in ("title", "condition", "noDataState", "execErrState", "annotations"):
                assert short[key] == real[key], short["uid"]
            if short["uid"] != "db-long-transaction":  # its limit is a time
                assert short["data"][1] == real["data"][1], short["uid"]
            without_times = [re.sub(r"\d+[sm]\b", "", text) for text in (short["data"][0]["model"]["expr"], expression(short["uid"]))]
            assert without_times[0] == without_times[1], short["uid"]
    settings, real = (n["contactPoints"][0]["receivers"][0]["settings"] for n in (notifications, live.NOTIFICATIONS))
    assert {name: value for name, value in settings.items() if name != "api_url"} == real
    assert notifications["muteTimes"][0] == live.NOTIFICATIONS["muteTimes"][0]  # loaded, so Grafana checks it
    assert live.NOTIFICATIONS["policies"][0]["routes"][0]["group_wait"] == "30s", "the original was changed"


def test_the_live_test_changes_only_times_of_the_banner_s_rules():
    short = live.banner_rules(live.BANNER)
    assert short != live.BANNER
    assert re.sub(r"\b\d+[smh]\b", "", short) == re.sub(r"\b\d+[smh]\b", "", live.BANNER)


def test_the_made_up_alerts_show_every_level_and_every_alert(tmp_path):
    assert {level for _, _, levels in live.BANNER_CASES for level in levels.values()} == {0, 1, 2}
    assert {uid for _, alerts, _ in live.BANNER_CASES for uid, _, _ in alerts} == set(RULES)
    # An alert's states as Grafana writes them: with its labels, and with a mark at its end
    states = live.states_of("app-slow", "firing", [(1, 2)], 3)
    assert states["values"] == "_ _ 1 1 stale _ _" and 'grafana_rule_uid="app-slow", banner="degraded"' in states["series"]


def test_the_live_test_causes_every_alert():
    # A rule it doesn't cause would reach the servers untried: its query, its metric and its email never seen working
    caused = live.WITH_THE_DATABASE_UP | live.WITHOUT_THE_DATABASE | live.SOURCES
    assert {uid.split(":")[0] for uid in caused} == set(RULES)
    # A source that answers 0, and one that sends nothing at all, are two different parts of the query
    assert {uid.split(":")[1] for uid in live.SOURCES} == {"shop", "node"}


def test_the_live_test_runs_when_a_file_it_reads_changes():
    script = (ROOT / "scripts/ci_test_alerts.py").read_text(encoding="utf-8")
    read = [f"terraform/modules/observability/{path}" for path in re.findall(r'MODULE / "([^"]+)"', script)]
    read += [f"terraform/modules/observability/files/obs/{path}" for path in re.findall(r'obs / "([^"]+)"', script)]
    triggers = re.findall(r'^      - "([^"]+)"', (ROOT / ".github/workflows/alerts.yml").read_text(encoding="utf-8"), re.MULTILINE)
    read = [path for path in read if "." in path.rsplit("/", 1)[1]]  # files, not the folder they are in
    assert len(read) >= 7  # rules, notifications, prometheus.yml, Alloy, data sources, compose (Grafana), images
    read += ["app/shop/errors.py", "app/shop/observe.py", "app/shop/banner.py", "app/shop/templates/base.html"]  # the app as it runs there
    for path in read:
        assert any(fnmatch.fnmatch(path, trigger.replace("**", "*")) for trigger in triggers), f"{path} changes untried"


def test_the_live_test_prepares_every_file_its_containers_get(tmp_path, monkeypatch):
    # Its whole start, without Docker: the first real run is in the pipeline, minutes after a push
    commands = []
    monkeypatch.setattr(live, "run", lambda *command, env=None: commands.append(command) or "")
    monkeypatch.setattr(live, "wait_for", lambda *_: 0.0)
    monkeypatch.setattr(live, "Topic", lambda: SimpleNamespace(mails=[]))
    monkeypatch.setattr(live.subprocess, "Popen", lambda command, **_: commands.append(tuple(command)))
    for name in ("PGHOST", "PGUSER", "PGPASSWORD", "POSTGRES_IMAGE"):  # the start sets them: put back afterwards
        monkeypatch.setenv(name, "postgres")
    live.Stack(tmp_path).start()

    assert [c[c.index("--port") + 1] for c in commands if "--port" in c] == ["8000", "8001"]
    started = [c[c.index("--name") + 1] for c in commands if c[:2] == ("docker", "run")]
    assert started == ["database", "postgres-exporter", "prometheus", "alloy", "grafana"]
    (prometheus,) = [c for c in commands if c[:2] == ("docker", "run") and "prometheus" in c]
    assert "--web.enable-remote-write-receiver" in prometheus  # else nothing Alloy sends arrives, as on the server
    mounted = [c[i + 1].rsplit(":", 2)[0] for c in commands for i, part in enumerate(c) if part == "-v" and c[0] == "docker"]
    written = [path for path in mounted if path.startswith(str(tmp_path))]  # the others are the runner's own (/proc, /sys)
    assert len(written) == 9 and all(Path(path).exists() for path in written), mounted
    for name in ("rules", "notifications"):
        assert json.loads((tmp_path / f"provisioning/alerting/{name}.yaml").read_text())["apiVersion"] == 1
    assert "${" not in (tmp_path / "provisioning/datasources/files.yaml").read_text()

    # The made-up alerts go to the servers' rules, unchanged, with the servers' version of Prometheus
    live.try_banner_cases(SimpleNamespace(folder=tmp_path, images=live.images()))
    assert live.images()["prometheus"] in commands[-1] and commands[-1][-1] == "/cases/cases.yaml"
    cases = json.loads((tmp_path / "cases/cases.yaml").read_text())
    assert [(tmp_path / "cases" / name).read_text() for name in cases["rule_files"]] == [live.BANNER]
    assert len(cases["tests"]) == len(live.BANNER_CASES)


def test_the_live_test_reads_the_bar_as_the_page_draws_it(tmp_path, monkeypatch):
    # Drawn and read in two places: a change of one would be noticed only in the pipeline
    template = (ROOT / "app/shop/templates/base.html").read_text(encoding="utf-8")
    drawn = re.search(r"{% if bar %}(<p .*?</p>){% endif %}", template).group(1)
    page = {"text": drawn.replace("{{ bar.name }}", "degraded").replace("{{ bar.text }}", "slow")}
    monkeypatch.setattr(live.urllib.request, "urlopen", lambda *_, **__: nullcontext(SimpleNamespace(read=lambda: page["text"].encode())))
    assert live.bar() == "degraded"
    page["text"] = "<main></main>"
    assert live.bar() == ""
    # ... and both apps get the address of Prometheus, under the name that the app reads
    started = []
    monkeypatch.setattr(live.subprocess, "Popen", lambda command, env, **_: started.append(env))
    monkeypatch.setattr(live, "wait_for", lambda *_: 0.0)
    live.Stack.start_app(SimpleNamespace(folder=tmp_path, apps={}), 8000)
    assert started[0]["PROMETHEUS_ADDRESS"] == "127.0.0.1:9090"
    assert 'env.get("PROMETHEUS_ADDRESS", "")' in (ROOT / "app/shop/settings.py").read_text(encoding="utf-8")


def test_the_live_test_uses_the_servers_prometheus_and_grafana():
    config = live.prometheus_config((MODULE / "files/obs/prometheus.yml").read_text(encoding="utf-8"))
    assert "postgres-exporter:9187" in config and "job_name: shop" in config and "30s" not in config
    assert "127.0.0.1:8000" not in config  # the first app reaches Prometheus as on the server: through Alloy
    alloy = live.alloy_config((MODULE / "files/app/config.alloy").read_text(encoding="utf-8"))
    assert "${" not in alloy and '"http://127.0.0.1:9090/api/v1/write"' in alloy and '"15s"' not in alloy
    # Alloy refuses a scrape whose time limit (10 s unless set) is longer than its interval, and starts nothing at all
    for block in re.findall(r'^prometheus\.scrape "[^"]+" \{\n(.*?)^\}', alloy, re.MULTILINE | re.DOTALL):
        interval = seconds(re.search(r'scrape_interval\s*=\s*"(\d+[sm])"', block).group(1))
        timeout = re.search(r'scrape_timeout\s*=\s*"(\d+[sm])"', block)
        assert (seconds(timeout.group(1)) if timeout else 10) <= interval, block
    settings = live.grafana_settings((MODULE / "files/obs/compose.yaml").read_text(encoding="utf-8"))
    assert settings["GF_SERVER_HTTP_ADDR"] == "127.0.0.1" and settings["GF_SERVER_HTTP_PORT"] == "3000"
    assert {"grafana", "prometheus", "postgres_exporter", "alloy"} <= set(live.images())


def test_the_live_test_s_database_is_the_pipeline_s():
    images = [re.search(r"postgres@sha256:[0-9a-f]{64}", (ROOT / f".github/workflows/{name}.yml").read_text()).group(0) for name in ("alerts", "loadgen")]
    assert images[0] == images[1]


NOW = datetime(2026, 12, 11, 14, 30)
ALARM_TEXT = f"ALARM: Database down (since 11 Dec 14:28)\n{RULES['db-down']['annotations']['summary']}\nWhat to do: {live.RUNBOOKS}db-down.md\n\n"
OK_TEXT = "OK again: Long transaction (from 11 Dec 14:10 to 14:25)\n\n"


def mail(subject: str, message: str, **more: str) -> dict[str, str]:
    return {"Action": "Publish", "TopicArn": live.TOPIC_ARN, "Subject": subject, "Message": message, **more}


def test_an_email_is_read():
    assert live.read_mail(mail("ALARM: Database down.", ALARM_TEXT + OK_TEXT), TITLES, NOW) == ({"db-down"}, {"db-long-transaction"}, [])
    assert live.read_mail(mail("OK: Long transaction.", OK_TEXT), TITLES, NOW) == (set(), {"db-long-transaction"}, [])
    source = f"ALARM: Monitoring lost a source: node (since 11 Dec 14:29)\n{'x' * 40}\nWhat to do: {live.RUNBOOKS}targets-down.md\n\n"
    over = "OK again: Monitoring lost a source: shop (from 11 Dec 14:10 to 14:25)\n\n"
    assert live.read_mail(mail("ALARM: Monitoring lost a source.", source + over), TITLES, NOW) == ({"targets-down:node"}, {"targets-down:shop"}, [])


@pytest.mark.parametrize(
    "bad",
    [
        mail("ALARM: Database down.", ALARM_TEXT.replace("db-down.md", "db-up.md")),
        mail("ALARM: Database down.", ALARM_TEXT.replace(RULES["db-down"]["annotations"]["summary"], "")),
        mail("ALARM: Database down.", ALARM_TEXT.replace("has not answered", "<no value>")),
        mail("ALARM: Database down.", ALARM_TEXT.replace("14:28", "12:28")),  # the server's time instead of Berlin's
        mail("ALARM: Database down.", "[FIRING:1] Database down"),  # Grafana's own text
        mail("OK: Database down.", ALARM_TEXT),
        mail("ALARM: Database down.", ALARM_TEXT, TopicArn="arn:aws:sns:eu-north-1:123456789012:other"),
    ],
    ids=["other runbook", "no summary", "unfilled", "wrong time zone", "not our text", "says OK", "other topic"],
)
def test_a_bad_email_is_noticed(bad):
    assert live.read_mail(bad, TITLES, NOW)[2]


def test_emails_that_say_the_same_are_noticed():
    alarm, with_an_end, over = mail("ALARM: Database down.", ALARM_TEXT), mail("ALARM: Database down.", ALARM_TEXT + OK_TEXT), mail("OK: Long transaction.", OK_TEXT)
    assert live.repeated([alarm, with_an_end, over], TITLES, NOW) == []
    (problem,) = live.repeated([alarm, with_an_end, over, alarm], TITLES, NOW)  # not only right after each other
    assert "db-down" in problem


def test_the_stand_in_for_sns_keeps_what_it_gets():
    topic = live.Topic(port=0)
    body = urllib.parse.urlencode(mail("ALARM: Database down.", ALARM_TEXT)).encode()
    with urllib.request.urlopen(f"http://127.0.0.1:{topic.server.server_address[1]}/", data=body, timeout=5) as answer:
        assert answer.status == 200 and b"<MessageId>" in answer.read()
    assert topic.mails == [mail("ALARM: Database down.", ALARM_TEXT)]


def test_files_that_changed_are_noticed_by_the_live_test():
    with pytest.raises(ValueError, match="no longer fit together"):
        live.replaced("rate(x[5m])", {"[2m]": "[30s]"})
