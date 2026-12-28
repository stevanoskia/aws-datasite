"""The log searches of the dashboards (terraform/modules/observability/files/obs/grafana, CloudWatch Logs Insights).

What would hurt: a search that no longer fits the log lines. CloudWatch then answers with an empty panel, not with an
error, and an empty "failed logins" panel looks like good news. The database's lines are built here from the prefix that
Terraform sets (log_line_prefix), the app's fields are read from its code: a change on either side fails these tests.
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FILES = ROOT / "terraform/modules/observability/files/obs/grafana"
APP_GROUP = "/datasite/app"
DB_GROUP = "/aws/rds/instance/aws-datasite-db/postgresql"


def searches(group: str) -> list[tuple[str, dict]]:
    """Every log search of the dashboards in one group: where it is, and the query."""
    found = []
    for path in sorted(FILES.glob("*.json")):
        for panel in json.loads(path.read_text(encoding="utf-8"))["panels"]:
            for target in panel.get("targets", []):
                if target.get("queryMode") == "Logs" and target["logGroups"][0]["name"] == group:
                    found.append((f"{path.name}, {panel['title']}", target))
    assert found, f"no dashboard searches {group}"
    return found


def patterns(expression: str) -> list[str]:
    """The regular expressions of the search's parse steps, written for Python."""
    steps = re.findall(r"parse @message /((?:[^/\\]|\\.)*)/", expression)
    assert len(steps) == expression.count("parse "), f"a parse step could not be read: {expression}"
    return [re.sub(r"\(\?<(?=[a-z])", "(?P<", step.replace(r"\/", "/")) for step in steps]


# --- The database's lines ------------------------------------------------------------------

PREFIX = re.search(r'"log_line_prefix"\s*=\s*\{\s*value\s*=\s*"([^"]+)"', (ROOT / "terraform/modules/rds-postgres/main.tf").read_text()).group(1)


def line(text: str, login: str = "shop_app", app: str = "shop-app", sqlstate: str = "00000", session: bool = True) -> str:
    """A log line as PostgreSQL writes it with our prefix. %q ends the prefix for processes that serve no client."""
    values = {
        "%m": "2026-12-11 06:03:11.443 UTC",
        "%r": "10.0.0.5(37846)" if session else "",
        "%u": login if session else "",
        "%d": "shop" if session else "",
        "%p": "1353",
        "%l": "5",
        "%e": sqlstate,
        "%s": "2026-12-11 06:03:01 UTC",
        "%v": "1/11" if session else "",
        "%x": "0",
        "%c": "6b1b9215.549",
        "%a": app,
    }
    prefix = PREFIX.replace("%q", "") if session else PREFIX.split("%q")[0]
    for escape, value in values.items():
        prefix = prefix.replace(escape, value)
    assert "%" not in prefix, f"log_line_prefix has an escape this test does not know: {prefix}"
    return prefix + text


SLOW = line(
    "LOG:  duration: 509.877 ms  plan:\n\tQuery Text: select /* product_search */ p.id from shop.products p\n"
    "\tLimit  (cost=0.58..40.44 rows=20 width=123)\n\t  ->  Seq Scan on products p  (cost=0.29..6050.29 rows=5766 width=109)"
)
SLOW_OLDER = SLOW.replace("select /* product_search */", "/* product_search */ select")  # as written until 2026-12-21, kept 90 days
SLOW_WITHOUT_NAME = line("LOG:  duration: 7507.2 ms  plan:\n\tQuery Text: select count(*) from shop.orders", "dbadmin", "DBeaver 26.3.0 - Main <shop>")
READY = line("LOG:  connection ready: setup total=66.706 ms, fork=0.382 ms, authentication=2.630 ms", "shop_monitor", "obs-exporter")
TIMEOUT = line("STATEMENT:  with /* top_products */ bounds as materialized (select 1) select i.product_id from shop.orders o", sqlstate="57014")
REFUSED = line('FATAL:  password authentication failed for user "dbadmin"', "dbadmin", "[unknown]", "28P01")
CHECKPOINT = line("LOG:  checkpoint starting: time", session=False)
LINES = [SLOW, SLOW_WITHOUT_NAME, READY, TIMEOUT, REFUSED, CHECKPOINT]


def prefix_pattern() -> str:
    """The parse step that takes a line of the database apart: the first one of every search with such steps."""
    used = {patterns(target["expression"])[0] for _, target in searches(DB_GROUP) if "parse " in target["expression"]}
    assert len(used) == 1, f"the searches take the same line apart in {len(used)} ways"
    return used.pop()


def test_the_database_s_lines_are_taken_apart_as_they_are_written():
    def parts(text: str) -> tuple:
        match = re.search(prefix_pattern(), text)
        assert match, f"no match: {text}"
        return tuple(match.group(name) for name in ("login", "sqlstate", "app", "severity"))

    assert parts(SLOW) == ("shop_app", "00000", "shop-app", "LOG")
    assert parts(READY) == ("shop_monitor", "00000", "obs-exporter", "LOG")
    assert parts(TIMEOUT) == ("shop_app", "57014", "shop-app", "STATEMENT")
    assert parts(REFUSED) == ("dbadmin", "28P01", "[unknown]", "FATAL")
    assert parts(CHECKPOINT) == ("", "00000", "", "LOG")
    # A client chooses its application name: spaces, brackets and colons must not shift the fields behind it
    odd = line("ERROR:  syntax error", "dbadmin", "DBeaver 26.3.0 - SQLEditor <a: b.sql>", "42601")
    assert parts(odd) == ("dbadmin", "42601", "DBeaver 26.3.0 - SQLEditor <a: b.sql>", "ERROR")
    assert re.search(prefix_pattern(), REFUSED).group("text") == 'password authentication failed for user "dbadmin"'


def test_every_further_parse_step_fits_a_line_the_database_writes():
    steps = 0
    for where, target in searches(DB_GROUP):
        for pattern in patterns(target["expression"])[1:] + re.findall(r"@message like /((?:[^/\\]|\\.)*)/", target["expression"]):
            steps += 1
            assert any(re.search(pattern, text) for text in LINES), f"{where}: nothing fits {pattern}"
    assert steps, "no search reads a duration out of a line"


def test_a_log_panel_shows_the_whole_line():
    # It shows the first text column: a parsed field (the login) would take the place of the line itself
    for path in sorted(FILES.glob("*.json")):
        for panel in json.loads(path.read_text(encoding="utf-8"))["panels"]:
            if panel["type"] == "logs":
                expression = panel["targets"][0]["expression"]
                assert "parse " not in expression and "| fields @timestamp, @message |" in expression, f"{path.name}, {panel['title']}"


def test_a_slow_statement_is_found_with_its_duration_and_name():
    [pattern] = {p for _, t in searches(DB_GROUP) for p in patterns(t["expression"])[1:] if "duration" in p}
    for text in (SLOW, SLOW_OLDER):
        named = re.search(pattern, text)
        assert (named.group("ms"), named.group("statement")) == ("509.877", "product_search")
    unnamed = re.search(pattern, SLOW_WITHOUT_NAME)
    # A statement typed by a person has no name comment: it must still be counted
    assert unnamed.group("ms") == "7507.2" and not unnamed.group("statement")


def test_failed_logins_and_timeouts_are_searched_by_their_code():
    # The codes, not the texts: those change with the server's language and version
    searched = " ".join(target["expression"] for _, target in searches(DB_GROUP))
    for code in ("28P01", "28000", "53300", "57014"):
        assert f'"{code}"' in searched, code


# --- The app's lines -----------------------------------------------------------------------

LANGUAGE = set(
    """fields filter sort limit stats by as desc asc and or not in like ispresent count bin max avg sum latest parse
    substr coalesce concat display dedup strlen""".split()
)


def app_fields() -> set[str]:
    """The names the app writes into its log lines."""
    observe = (ROOT / "app/shop/observe.py").read_text(encoding="utf-8")
    formatter = observe.split("class JsonFormatter", 1)[1].split("class StdoutHandler", 1)[0]
    request = observe.split("            fields = {", 1)[1].split("log.info(", 1)[0]
    names = set(re.findall(r'^\s+"([a-z_]+)": ', formatter + request, re.MULTILINE))
    names |= set(re.findall(r'(?:entry|fields)\["([a-z_]+)"\]', formatter + request))
    assert {"level", "message", "request_id", "status", "duration_ms", "error"} <= names, names
    return names


def test_searches_in_the_app_s_log_use_fields_the_app_writes():
    written = app_fields()
    for where, target in searches(APP_GROUP):
        text = re.sub(r'"[^"]*"', "", target["expression"])  # values
        text = re.sub(r"/(?:[^/\\]|\\.)*/", "", text)
        own = set(re.findall(r"\bas ([a-z_]+)", text))
        used = set(re.findall(r"(?<![@\w])[a-z_]{2,}\b(?!\()", text)) - LANGUAGE - own
        assert used, where
        assert used <= written, f"{where}: the app writes no {sorted(used - written)}"


# --- Rules of CloudWatch and of Grafana's plugin ------------------------------------------------


def test_every_search_names_one_group_and_stays_small():
    for where, target in searches(APP_GROUP) + searches(DB_GROUP):
        # One group per search, by name only: the plugin takes two groups without an ARN for the same one and drops
        # the second, and an ARN would put the account's number into the repository
        assert len(target["logGroups"]) == 1 and target["logGroups"][0]["arn"] == "", where
        assert target["region"] == "default" and target["logsMode"] == "Insights", where
        expression = target["expression"]
        assert re.search(r"\| (stats .+|limit (\d{1,2}|100|200))$", expression), f"{where}: ends without a limit: {expression}"


def test_no_search_declares_a_parsed_field_again():
    # CloudWatch refuses "fields login" after a parse step that made "login" (MalformedQueryException): "display" shows it
    for where, target in searches(DB_GROUP):
        parsed = {name for pattern in patterns(target["expression"]) for name in re.compile(pattern).groupindex}
        for step in re.findall(r"\| fields ([^|]+)", target["expression"]):
            again = parsed & {name.strip() for name in step.split(",")}
            assert not again, f"{where}: fields {sorted(again)} after the parse step that made them"


def test_a_search_that_counts_over_time_draws_one_line_per_group():
    for where, target in searches(APP_GROUP) + searches(DB_GROUP):
        over_time = re.search(r"\| stats .+ by (.+?), bin\((\d+)m\)$", target["expression"])
        assert bool(over_time) == ("bin(" in target["expression"]), f"{where}: group first, then bin(), at the end"
        # Without statsGroups the plugin returns all groups as one line that jumps between them
        groups = [name.strip() for name in over_time.group(1).split(",")] if over_time else []
        assert target.get("statsGroups", []) == groups, where


def test_the_request_search_finds_exactly_the_id_that_was_typed():
    dashboard = json.loads((FILES / "request.json").read_text(encoding="utf-8"))
    [box] = [variable for variable in dashboard["templating"]["list"] if variable["type"] == "textbox"]
    assert box["name"] == "request_id"
    # A request whose caller chose the ID has a trace with another one: its log line names both, and both find it
    [search] = [target["expression"] for where, target in searches(APP_GROUP) if where.startswith("request.json")]
    assert search.startswith('filter request_id = "$request_id" or trace_id = "$request_id" |')
