"""Asks Grafana for every panel that reads the database itself, and checks what comes back.

A statement that fails, a column that is formatted under another name, or days that are added up wrongly show only when somebody
needs the dashboard. The loadgen workflow runs this after its traffic, against the pinned Grafana with the servers' files: Grafana logs in
to PostgreSQL 18 as shop_monitor, over TLS. psql (PG* variables) is the administrator: it adds a made-up earlier day to the size history.
"""

import json
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASHBOARDS = ROOT / "terraform/modules/observability/files/obs/grafana"
GRAFANA = "http://127.0.0.1:3000/api"

USED, UNUSED = "orders_customer_id_created_at_idx", "never_used_idx"
# Two days ago: two snapshots of one day (5, then 7 scans since that day's start), and sizes of 1000 bytes. Then a snapshot of today
PAST = f"""
create index {UNUSED} on shop.reviews (rating);
insert into ops.size_history (taken_at, kind, relation, table_name, bytes, index_scans, stats_since) values
  (now() - interval '49 hours', 'index', '{USED}', 'orders', 1000, 5, date_trunc('day', now()) - interval '3 days'),
  (now() - interval '48 hours', 'index', '{USED}', 'orders', 1000, 7, date_trunc('day', now()) - interval '3 days'),
  (now() - interval '48 hours', 'table', 'orders', 'orders', 1000, null, date_trunc('day', now()) - interval '3 days'),
  (now() - interval '48 hours', 'database', current_database(), '', 1000, null, null);
select ops.take_size_snapshot();
"""
# Grafana's connections: they give no name, the exporter's do
SESSIONS = """
select count(*), coalesce(bool_and(s.ssl), false)
from pg_stat_activity a join pg_stat_ssl s using (pid)
where a.usename = 'shop_monitor' and a.application_name <> 'obs-exporter'
"""

Answer = dict[str, list]  # the values of each column, by its name


def panels() -> list[dict]:
    """Every panel of the dashboards that asks the database itself."""
    found = [panel for path in sorted(DASHBOARDS.glob("*.json")) for panel in json.loads(path.read_text(encoding="utf-8"))["panels"]]
    return [panel for panel in found if panel.get("datasource", {}).get("uid") == "database"]


def ask(panel: dict) -> Answer | str:
    """What the panel gets for the last 90 days, or Grafana's error."""
    queries = [target | {"datasource": panel["datasource"], "intervalMs": 3600000, "maxDataPoints": 1000} for target in panel["targets"]]
    body = json.dumps({"queries": queries, "from": "now-90d", "to": "now"}).encode()
    request = urllib.request.Request(f"{GRAFANA}/ds/query", body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:
            result = json.load(answer)["results"]["A"]
    except urllib.error.HTTPError as error:
        return error.read().decode()[:400]
    if result.get("error"):
        return result["error"]
    [frame] = result["frames"]
    return dict(zip([field["name"] for field in frame["schema"]["fields"]], frame["data"]["values"], strict=True))


def rows(answer: Answer) -> list[dict]:
    return [dict(zip(answer, values, strict=True)) for values in zip(*answer.values(), strict=True)]


def problems_of(panel: dict, answer: Answer | str) -> list[str]:
    """Why this panel would show an error, nothing, or a figure without its unit."""
    if isinstance(answer, str):
        return [f"{panel['title']}: {answer}"]
    if not answer or not rows(answer):
        return [f"{panel['title']}: no rows"]
    formatted = [override["matcher"]["options"] for override in panel["fieldConfig"]["overrides"]]
    return [f"{panel['title']}: there is no column {name!r} to format" for name in formatted if name not in answer]


def wrong_figures(answers: dict[str, Answer]) -> list[str]:
    """What the tables say about the made-up day and about this run's traffic, against what they have to say."""
    index = {row["Index"]: row for row in rows(answers["Size and use of each index"])}
    growth = {(row["Name"], row["Kind"]): row for row in rows(answers["Growth of each table and index"])}
    statements = {row["Statement"]: row for row in rows(answers["Heaviest statements"])}
    logins = {row["Login"]: row for row in rows(answers["Who uses the database"])}
    upkeep = {row["Table"]: row for row in rows(answers["Upkeep of each table"])}
    orders = growth[("orders", "table")]
    checks = {
        "the scans of an earlier day count once, and today's are added": index[USED]["Scans"] == 7 + index[USED]["Since the last reset"],
        "two days were counted": index[USED]["Days counted"] == 2,
        "an index without a scan is marked": (index[UNUSED]["Scans"], index[UNUSED]["Purpose"]) == (0, "never used"),
        "a used index is not marked": index[USED]["Purpose"] == "used",
        "a primary key is named as such": index["orders_pkey"]["Purpose"] == "primary key",
        "growth is the newest size minus the first": orders["Growth"] == orders["Size"] - 1000 > 0,
        "growth per day is spread over two days": abs(orders["Growth per day"] * 2 - orders["Growth"]) < 0.01 * abs(orders["Growth"]),
        "the app's statements show their names": {"order_history", "product_search"} <= set(statements),
        "a statement's pages are counted": statements.get("order_history", {}).get("Pages per call", 0) >= 1,
        "the app and the monitoring are told apart": {"shop_app", "shop_monitor"} <= set(logins),
        "the shares add up to the whole": abs(sum(row["Share of the time"] for row in logins.values()) - 1) < 0.001,
        "the rows of a table are known": upkeep["orders"]["Rows"] > 0,
        "a table's own limit for VACUUM is shown": upkeep["orders"]["VACUUM starts at"] == 2000,
        "a table without one shows the server's": upkeep["products"]["VACUUM starts at"] == 50 + round(0.2 * upkeep["products"]["Rows"]),
    }
    return [f"not so: {name}" for name, right in checks.items() if not right]


def psql(statement: str) -> str:
    command = ["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-c", statement]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()


def main() -> int:
    psql(PAST)
    asked = panels()
    answers = {panel["title"]: ask(panel) for panel in asked}
    problems = [problem for panel in asked for problem in problems_of(panel, answers[panel["title"]])]
    if not problems:
        problems = wrong_figures(answers)
    connections, encrypted = psql(SESSIONS).split("|")
    if not 1 <= int(connections) <= 2 or encrypted != "t":
        problems.append(f"Grafana holds {connections} connections (1 or 2 are right), all encrypted: {encrypted}")
    print(f"- panels that ask the database itself: {len(asked)}, Grafana's connections: {connections}, problems: {len(problems)}")
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
