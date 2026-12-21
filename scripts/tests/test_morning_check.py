"""The morning check with stand-in answers from AWS: what is normal passes, each fault is found by the check it belongs to,
and a check without an answer never ends in PASS.

The stand-in answers have the form of the real ones (read on 2026-12-15); whether AWS still does is seen when it runs.
"""

import copy
import re
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import morning_check as check  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
TUESDAY, MONDAY = datetime(2026, 12, 15, 8, 30, tzinfo=check.BERLIN), datetime(2026, 12, 14, 8, 30, tzinfo=check.BERLIN)
ACCOUNT = "123456789012"


def server(name: str, number: int) -> dict:
    return {
        "InstanceId": f"i-{number}",
        "Tags": [{"Key": "project", "Value": "aws-datasite"}, {"Key": "Name", "Value": f"aws-datasite-{name}"}],
    }


def event(date: str, message: str) -> dict:
    return {"Date": date, "Message": message, "EventCategories": ["notification"]}


def snapshot(at: str, status: str = "Success") -> dict:
    return {"DocumentName": check.SNAPSHOT, "Status": status, "RequestedDateTime": f"{at}:01.120000+01:00"}


def healthy() -> dict:
    """A normal morning. The log searches are named here by what they look for."""
    return {
        "sts get-caller-identity": {"Account": ACCOUNT},
        "ec2 describe-instances": {"Reservations": [{"Instances": [server(n, i)]} for i, n in enumerate(["nat", "app", "obs"])]},
        "ssm describe-instance-information": {
            "InstanceInformationList": [{"InstanceId": f"i-{i}", "PingStatus": "Online"} for i in range(3)]
        },
        "rds describe-db-instances": {
            "DBInstances": [
                {
                    "DBInstanceStatus": "available",
                    "EngineVersion": "18.7",
                    "PubliclyAccessible": False,
                    "PendingModifiedValues": {},
                }
            ]
        },
        "cloudwatch describe-alarms": {"MetricAlarms": [{"AlarmName": name, "StateValue": "OK"} for name in check.ALARMS]},
        "ssm list-associations": {
            "Associations": [{"AssociationName": n, "Overview": {"Status": "Success"}} for n in check.INSTALLS]
        },
        "ssm list-commands": {"Commands": [snapshot("2026-12-14T18:30"), snapshot("2026-12-11T18:30", "Failed")]},
        "rds describe-events": {
            "Events": [
                event("2026-12-14T15:11:05.870000+00:00", "Backing up DB instance"),
                event("2026-12-14T18:06:58.765000+00:00", "DB instance stopped"),
                event("2026-12-15T06:00:47.451000+00:00", "Recovery of the DB instance has started."),
                event("2026-12-15T06:03:50.430000+00:00", "DB instance shutdown"),
                event("2026-12-15T06:04:13.961000+00:00", "DB instance restarted"),
            ]
        },
        "requests": [
            {"n": "8000", "status": "200", "last": "2026-12-15 07:29:58.000"},
            {"n": "155", "status": "503", "error": "database_unreachable", "last": "2026-12-15 06:04:13.000"},
        ],
        "late errors": [],
        "database lines": [
            {"n": "700", "login": "shop_monitor", "first": "2026-12-15 06:06:10.000", "last": "2026-12-15 07:29:40.000"}
        ],
        "EBSByteBalance%": [99.0, 98.0],
        "SwapUsage": [5e6, 5e7],
        "CPUSurplusCreditBalance": [1.7, 0.0],
        "freetier get-account-plan-state": {"accountPlanStatus": "ACTIVE", "accountPlanRemainingCredits": {"amount": 189.4}},
    }


class Aws:
    """Stands in for check.aws: answers from a table and keeps what was asked."""

    def __init__(self, answers: dict):
        self.answers, self.asked = answers, []

    def answer(self, key: str):
        if isinstance(self.answers[key], Exception):
            raise self.answers[key]
        return self.answers[key]

    def __call__(self, *args: str):
        self.asked.append(args)
        command = " ".join(args[:2])
        if command == "logs start-query":
            query = args[args.index("--query-string") + 1]
            return {
                "queryId": {check.REQUESTS: "requests", check.LATE_ERRORS: "late errors", check.DATABASE_LINES: "database lines"}[
                    query
                ]
            }
        if command == "logs get-query-results":
            rows = self.answer(args[args.index("--query-id") + 1])
            if isinstance(rows, str):
                return {"status": rows, "results": []}
            return {"status": "Complete", "results": [[{"field": k, "value": v} for k, v in row.items()] for row in rows]}
        if command == "cloudwatch get-metric-statistics":
            statistic = args[args.index("--statistics") + 1]
            return {"Datapoints": [{statistic: v} for v in self.answer(args[args.index("--metric-name") + 1])]}
        return self.answer(command)


@pytest.fixture
def morning(monkeypatch, capsys):
    """Runs the check on a normal morning with changed answers; returns the exit code, the output and what was asked."""
    monkeypatch.setenv("AWS_REGION", "eu-north-1")

    def run(changes: dict | None = None, now: datetime = TUESDAY):
        aws = Aws(copy.deepcopy(healthy()) | (changes or {}))
        monkeypatch.setattr(check, "aws", aws)
        code = check.main(now)
        return code, capsys.readouterr().out, aws.asked

    return run


def results(output: str) -> dict[str, str]:
    return {m[2].strip(): m[1].strip() for m in re.finditer(r"^(ok|note|FINDING|NOT CHECKED) +(.{24}) ", output, re.MULTILINE)}


def test_a_normal_morning_passes(morning):
    code, output, _ = morning()
    assert code == 0 and output.startswith("PASS")
    assert results(output) == dict.fromkeys(check.CHECKS, "ok")


def changed(key: str, change) -> dict:
    """The normal answer with one change made by a function."""
    answer = healthy()[key]
    change(answer)
    return {key: answer}


FIRST = {"first": "2026-12-15 07:00:00.000", "last": "2026-12-15 07:29:00.000"}
FAULTS = {
    "a server is stopped": ("Servers", changed("ec2 describe-instances", lambda a: a["Reservations"].pop())),
    "a server lost SSM": (
        "Servers",
        changed(
            "ssm describe-instance-information", lambda a: a["InstanceInformationList"][1].update(PingStatus="ConnectionLost")
        ),
    ),
    "the database is stopped": (
        "Database",
        changed("rds describe-db-instances", lambda a: a["DBInstances"][0].update(DBInstanceStatus="stopped")),
    ),
    "the database is public": (
        "Database",
        changed("rds describe-db-instances", lambda a: a["DBInstances"][0].update(PubliclyAccessible=True)),
    ),
    "an alarm rings": (
        "CloudWatch alarms",
        changed("cloudwatch describe-alarms", lambda a: a["MetricAlarms"][2].update(StateValue="ALARM")),
    ),
    "an alarm is gone": ("CloudWatch alarms", changed("cloudwatch describe-alarms", lambda a: a["MetricAlarms"].pop())),
    "an install failed": (
        "SSM associations",
        changed("ssm list-associations", lambda a: a["Associations"][0]["Overview"].update(Status="Failed")),
    ),
    "an install is gone": ("SSM associations", changed("ssm list-associations", lambda a: a["Associations"].pop())),
    "the size snapshot failed": (
        "Size snapshot",
        {"ssm list-commands": {"Commands": [snapshot("2026-12-11T18:30"), snapshot("2026-12-14T18:30", "Failed")]}},
    ),
    "no size snapshot yesterday": ("Size snapshot", {"ssm list-commands": {"Commands": [snapshot("2026-12-11T18:30")]}}),
    "a crash yesterday": (
        "Database events",
        changed(
            "rds describe-events",
            lambda a: a["Events"].append(event("2026-12-14T14:44:00+00:00", "Recovery of the DB instance has started.")),
        ),
    ),
    "low memory during the start": (
        "Database events",
        changed(
            "rds describe-events",
            lambda a: a["Events"].append(event("2026-12-15T06:03:00+00:00", f"Critically low on memory: {ACCOUNT}")),
        ),
    ),
    "no requests": ("App requests", {"requests": []}),
    "the traffic stopped": ("App requests", {"requests": [{"n": "90", "status": "200", "last": "2026-12-15 07:20:00.000"}]}),
    "5xx after the start": (
        "App 5xx after the start",
        {"late errors": [{"n": "3", "status": "500", "error": "internal"} | FIRST]},
    ),
    "the app has database errors": (
        "Database errors",
        {"database lines": [{"n": "2", "level": "ERROR", "login": "shop_app", "text": "canceling statement"} | FIRST]},
    ),
    "a panic without a login": (
        "Database errors",
        {"database lines": [{"n": "1", "level": "PANIC", "login": "", "text": "x"} | FIRST]},
    ),
    "a panic of the admin": (
        "Database errors",
        {"database lines": [{"n": "1", "level": "PANIC", "login": "dbadmin", "text": "x"} | FIRST]},
    ),
    "the disk burst was low for a while": ("Disk burst balance", {"EBSByteBalance%": [99.0, 12.0, 80.0]}),
    "few credits": (
        "AWS credits",
        {"freetier get-account-plan-state": {"accountPlanStatus": "ACTIVE", "accountPlanRemainingCredits": {"amount": 44.0}}},
    ),
}


@pytest.mark.parametrize("fault", FAULTS)
def test_each_fault_is_found_by_its_own_check(morning, fault):
    name, changes = FAULTS[fault]
    code, output, _ = morning(changes)
    assert code == 1 and output.startswith("FINDING")
    assert results(output) == dict.fromkeys(check.CHECKS, "ok") | {name: "FINDING"}
    assert ACCOUNT not in output  # it is in one of the faults


@pytest.mark.parametrize("key", [k for k in healthy() if k != "sts get-caller-identity"])
def test_a_refused_question_is_never_a_pass(morning, key):
    code, output, _ = morning({key: check.NoAnswer("refused")})
    assert code == 2 and output.startswith("NOT CHECKED")
    assert list(results(output).values()).count("NOT CHECKED") == 1


@pytest.mark.parametrize("key", [k for k in healthy() if k not in ("sts get-caller-identity", "late errors")])
def test_an_empty_answer_is_never_a_pass(morning, key):
    # "late errors" is the one search that should be empty; "requests" proves that its log has lines
    empty = {k: [] for k in healthy()[key]} if isinstance(healthy()[key], dict) else []
    code, _, _ = morning({key: empty})
    assert code != 0


@pytest.mark.parametrize("key", ["requests", "late errors", "database lines"])
def test_a_search_that_failed_is_not_an_empty_log(morning, key):
    assert morning({key: "Failed"})[0] == 2


def test_a_database_log_that_stopped_is_not_a_log_without_errors(morning):
    code, output, _ = morning(
        {"database lines": [{"n": "90", "login": "shop_monitor"} | FIRST | {"last": "2026-12-15 07:15:00.000"}]}
    )
    assert code == 2 and results(output)["Database errors"] == "NOT CHECKED"


def test_a_finding_is_not_hidden_by_a_check_without_an_answer(morning):
    assert morning({"late errors": [{"n": "3", "status": "500"} | FIRST], "SwapUsage": check.NoAnswer("refused")})[0] == 1


def test_a_typing_error_in_the_sql_tool_is_shown_but_no_finding(morning):
    code, output, _ = morning(
        {"database lines": [{"n": "1", "level": "ERROR", "login": "dbadmin", "text": "syntax error"} | FIRST]}
    )
    assert code == 0 and results(output)["Database errors"] == "note" and "syntax error" in output


def test_the_start_is_left_out_of_the_error_searches_in_winter_and_summer(morning):
    def starts(now: datetime) -> dict[str, str]:
        asked = [a for a in morning(now=now)[2] if a[1] == "start-query"]
        value = lambda a, name: a[a.index(name) + 1]  # noqa: E731
        return {
            value(a, "--query-string"): datetime.fromtimestamp(int(value(a, "--start-time")), check.UTC).strftime("%H:%M")
            for a in asked
        }

    assert starts(TUESDAY) == {check.REQUESTS: "06:00", check.LATE_ERRORS: "06:06", check.DATABASE_LINES: "06:06"}
    summer = datetime(2027, 4, 6, 8, 30, tzinfo=check.BERLIN)
    assert starts(summer) == {check.REQUESTS: "05:00", check.LATE_ERRORS: "05:06", check.DATABASE_LINES: "05:06"}


def test_monday_looks_back_to_friday_morning(morning):
    hours = lambda now: [int(a[-1]) / 60 for a in morning(now=now)[2] if a[1] == "describe-events"]  # noqa: E731
    assert (hours(TUESDAY), hours(MONDAY)) == ([24], [72])


@pytest.mark.parametrize(
    "now, last, result",
    [
        ("2026-12-14T08:30", "2026-12-11T18:30", "ok"),  # Monday: Friday evening's
        ("2026-12-14T08:30", "2026-12-10T18:30", "FINDING"),
        ("2026-12-15T18:35", "2026-12-14T18:30", "ok"),  # today's may still be running
        ("2026-12-15T18:45", "2026-12-14T18:30", "FINDING"),
    ],
)
def test_the_size_snapshot_is_expected_from_the_last_weekday_evening(monkeypatch, now, last, result):
    monkeypatch.setattr(check, "aws", lambda *_: {"Commands": [snapshot(last)]})
    assert check.size_snapshot(datetime.fromisoformat(now).replace(tzinfo=check.BERLIN)).result == result


@pytest.mark.parametrize("now", ["2026-12-19T09:00", "2026-12-15T07:05", "2026-12-15T19:00"])
def test_outside_the_running_hours_nothing_is_asked(morning, now):
    code, output, asked = morning(now=datetime.fromisoformat(now).replace(tzinfo=check.BERLIN))
    assert code == 2 and output.startswith("NOT CHECKED") and not asked


def test_without_a_login_it_says_so_once(morning):
    code, output, asked = morning({"sts get-caller-identity": check.NoAnswer("expired")})
    assert code == 2 and "no AWS login" in output and len(asked) == 1


def test_a_refusal_of_the_real_command_is_no_answer_and_shows_no_account(monkeypatch):
    refusal = f"import sys; sys.exit('An error occurred (AccessDeniedException): arn:aws:iam::{ACCOUNT}:role/x')"
    monkeypatch.setattr(check, "AWS", [sys.executable, "-c", refusal])
    with pytest.raises(check.NoAnswer) as problem:
        check.aws("rds", "describe-events")
    assert str(problem.value) == "aws rds describe-events failed: AccessDeniedException"


def test_it_expects_every_alarm_that_terraform_makes():
    text = (ROOT / "terraform/modules/db-alerts/main.tf").read_text(encoding="utf-8")
    made = re.findall(r'^    "([a-z-]+)" = \{', text, re.MULTILINE) + re.findall(
        r'logins_failed = "\$\{local.full_name\}-([a-z-]+)"', text
    )
    assert sorted(check.ALARMS) == sorted(f"{check.DATABASE}-{name}" for name in made)


def test_it_looks_for_the_size_snapshot_that_30_app_schedules_before_the_evening_stop():
    stack = (ROOT / "terraform/live/30-app/main.tf").read_text(encoding="utf-8")
    prefix = re.search(r'document_prefix\s*=\s*"([^"]+)"', stack).group(1)
    snapshot_name = re.search(r'resource "aws_ssm_document" "snapshot" \{\s*name\s*=\s*"([^"]+)"', (ROOT / "terraform/modules/app-deploy/main.tf").read_text(encoding="utf-8")).group(1)  # fmt: skip
    assert check.SNAPSHOT == snapshot_name.replace("${var.document_prefix}", prefix)

    minute, hour = re.search(r'cron\s*=\s*"cron\((\d+) (\d+) \? \* MON-FRI \*\)"', stack).groups()
    assert check.SNAPSHOT_AT == check.time(int(hour), int(minute))
    stop_hour = re.search(r'variable "stop_cron" \{.*?cron\(0 (\d+) ', (ROOT / "terraform/modules/scheduler/variables.tf").read_text(encoding="utf-8"), re.DOTALL).group(1)  # fmt: skip
    assert check.SNAPSHOT_AT < check.time(int(stop_hour)) == check.STOP
