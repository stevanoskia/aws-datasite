"""The morning check with stand-in answers from AWS and Docker Hub: what is normal passes, each fault is found by the check it
belongs to, and a check without an answer never ends in PASS.

The stand-in answers have the form of the real ones (read on 2026-12-15 and 22); whether they still do is seen when it runs.
"""

import copy
import io
import re
import subprocess
import sys
import urllib.error
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import morning_check as check  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
TUESDAY, MONDAY = datetime(2026, 12, 15, 8, 30, tzinfo=check.BERLIN), datetime(2026, 12, 14, 8, 30, tzinfo=check.BERLIN)
ACCOUNT = "123456789012"
VERSION = "c0ffee" + "1" * 34
OLD, NEW = "sha256:" + "a" * 64, "sha256:" + "b" * 64


def server(name: str, number: int) -> dict:
    return {
        "InstanceId": f"i-{number}",
        "Tags": [{"Key": "project", "Value": "aws-datasite"}, {"Key": "Name", "Value": f"aws-datasite-{name}"}],
    }


def event(date: str, message: str) -> dict:
    return {"Date": date, "Message": message, "EventCategories": ["notification"]}


def ran(at: str, status: str = "Success") -> dict:
    return {"CommandId": f"run {at}", "Status": status, "RequestedDateTime": f"{at}:01.120000+01:00"}


SNAPSHOTS, UPKEEPS = f"ssm list-commands {check.SNAPSHOT}", f"ssm list-commands {check.UPKEEP}"


def scan(critical: int = 0, high: int = 0, status: str = "COMPLETE") -> dict:
    counts = {name: n for name, n in (("CRITICAL", critical), ("HIGH", high), ("MEDIUM", 4)) if n}  # AWS leaves out the zeros
    return {
        "imageScanStatus": {"status": status},
        "imageScanFindings": {"imageScanCompletedAt": "2026-12-14T11:05:40+01:00", "findingSeverityCounts": counts},
    }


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
        SNAPSHOTS: {"Commands": [ran("2026-12-14T18:30"), ran("2026-12-11T18:30", "Failed")]},
        UPKEEPS: {"Commands": [ran("2026-12-15T07:20"), ran("2026-12-14T07:20", "Failed")]},
        "running version": [{"running": VERSION}],
        "dockerfile": f"# Two images\nFROM python:3.14-slim@{OLD} AS app\nRUN x\n\nFROM postgres:18.7@{OLD} AS migrate\n",
        "ecr describe-image-scan-findings": scan(),
        # A tag leads to a digest, and a digest to the ARM image behind it
        "docker hub": {"python:3.14-slim": OLD, "postgres:18.7": OLD, OLD: "arm image 1", NEW: "arm image 2"},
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
    """Stands in for check.aws, check.hub and check.dockerfile: answers from a table and keeps what was asked."""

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
                "queryId": {
                    check.REQUESTS: "requests",
                    check.RUNNING: "running version",
                    check.LATE_ERRORS: "late errors",
                    check.DATABASE_LINES: "database lines",
                }[query]
            }
        if command == "logs get-query-results":
            rows = self.answer(args[args.index("--query-id") + 1])
            if isinstance(rows, str):
                return {"status": rows, "results": []}
            return {"status": "Complete", "results": [[{"field": k, "value": v} for k, v in row.items()] for row in rows]}
        if command == "cloudwatch get-metric-statistics":
            statistic = args[args.index("--statistics") + 1]
            return {"Datapoints": [{statistic: v} for v in self.answer(args[args.index("--metric-name") + 1])]}
        if command == "ssm list-commands":  # answered per document
            command += " " + args[args.index("--filters") + 1].removeprefix("key=DocumentName,value=")
        if command == "ssm list-command-invocations":  # answered per run
            command = f"end of {args[args.index('--command-id') + 1]}"
        return self.answer(command)

    def hub(self, name: str, reference: str, method: str = "GET"):
        self.asked.append(("docker hub", method, name, reference))
        known = self.answer("docker hub")
        digest = known.get(f"{name}:{reference}", reference)
        images = {"amd64": f"another one for {digest}", "arm64": known[digest]}
        return digest, {"manifests": [{"digest": d, "platform": {"architecture": a}} for a, d in images.items()]}

    def dockerfile(self, version: str):
        self.asked.append(("git", "show", version))
        return self.answer("dockerfile")


@pytest.fixture
def morning(monkeypatch, capsys):
    """Runs the check on a normal morning with changed answers; returns the exit code, the output and what was asked."""
    monkeypatch.setenv("AWS_REGION", "eu-north-1")

    def run(changes: dict | None = None, now: datetime = TUESDAY):
        aws = Aws(copy.deepcopy(healthy()) | (changes or {}))
        monkeypatch.setattr(check, "aws", aws)
        monkeypatch.setattr(check, "hub", aws.hub)
        monkeypatch.setattr(check, "dockerfile", aws.dockerfile)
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
        {SNAPSHOTS: {"Commands": [ran("2026-12-11T18:30"), ran("2026-12-14T18:30", "Failed")]}},
    ),
    "no size snapshot yesterday": ("Size snapshot", {SNAPSHOTS: {"Commands": [ran("2026-12-11T18:30")]}}),
    "a step of the upkeep failed": ("Daily upkeep", {UPKEEPS: {"Commands": [ran("2026-12-15T07:20", "Failed")]}}),
    "no upkeep today": ("Daily upkeep", {UPKEEPS: {"Commands": [ran("2026-12-14T07:20")]}}),
    "the upkeep never ran": ("Daily upkeep", {UPKEEPS: {"Commands": []}}),
    "the base image of the migrations was built anew": (
        "Image scan",
        changed("docker hub", lambda a: a.update({"postgres:18.7": NEW})),
    ),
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


def monitoring(first: str, last: str | None = None, **other: str) -> dict:
    """The database log with cancelled queries of the monitoring, times in UTC, next to its ordinary lines."""
    text = "canceling statement due to statement timeout"
    error = {"n": "2", "level": "ERROR", "login": "shop_monitor", "text": text}
    times = {"first": f"2026-12-15 {first}.000", "last": f"2026-12-15 {last or first}.000"}
    return {"database lines": healthy()["database lines"] + [error | times | other]}


def ended(*times: str) -> dict:
    return {"CommandInvocations": [{"CommandPlugins": [{"ResponseFinishDateTime": f"{at}.500000+01:00"} for at in times]}]}


# Today's upkeep ran from 07:20:01 until 07:21:10 in Berlin, 06:20:01 until 06:21:10 UTC
UPKEEP_ENDED = {"end of run 2026-12-15T07:20": ended("2026-12-15T07:21:10")}


@pytest.mark.parametrize(
    "lines",
    [
        monitoring("06:20:30", "06:20:50"),
        monitoring("06:20:30", text="canceling statement due to user request"),
        monitoring("06:21:15"),  # began during the upkeep
    ],
)
def test_the_monitoring_that_the_upkeep_cut_off_is_shown_but_no_finding(morning, lines):
    code, output, _ = morning(UPKEEP_ENDED | lines)
    assert code == 0 and results(output)["Database errors"] == "note" and "(during the daily upkeep)" in output


@pytest.mark.parametrize(
    "lines",
    [
        monitoring("06:19:50"),
        monitoring("06:21:40"),
        monitoring("06:20:30", "07:10:00"),  # some of them later
        monitoring("06:20:30", login="shop_app"),
        monitoring("06:20:30", level="FATAL"),
        monitoring("06:20:30", text="permission denied for table orders"),
    ],
)
def test_any_other_database_error_stays_a_finding(morning, lines):
    code, output, _ = morning(UPKEEP_ENDED | lines)
    assert code == 1 and results(output)["Database errors"] == "FINDING" and "upkeep)" not in output


def test_a_cut_off_query_doesnt_hide_another_error(morning):
    lines = monitoring("06:20:30")["database lines"] + monitoring("06:20:30", login="shop_app")["database lines"]
    code, output, _ = morning(UPKEEP_ENDED | {"database lines": lines})
    assert code == 1 and "shop_app" in output and "ERROR shop_monitor" not in output


def test_only_an_upkeep_of_today_that_reached_the_server_explains_it(morning):
    lines = monitoring("06:20:30")
    by_hand = {UPKEEPS: {"Commands": [ran("2026-12-15T07:20"), ran("2026-12-15T08:05")]}}
    ends = UPKEEP_ENDED | {"end of run 2026-12-15T08:05": ended("2026-12-15T08:06:00", "2026-12-15T08:06:30")}
    assert results(morning(by_hand | ends | monitoring("07:06:25"))[1])["Database errors"] == "note"
    assert results(morning({"end of run 2026-12-15T07:20": ended()} | lines)[1])["Database errors"] == "FINDING"
    yesterday = {UPKEEPS: {"Commands": [ran("2026-12-14T07:20")]}, "end of run 2026-12-14T07:20": ended("2026-12-15T07:21:10")}
    assert results(morning(yesterday | lines)[1])["Database errors"] == "FINDING"


def test_while_the_upkeep_still_runs_its_end_is_not_asked_for(morning):
    running = {UPKEEPS: {"Commands": [ran("2026-12-15T08:20", "InProgress")]}}
    assert results(morning(running | monitoring("07:25:00"))[1])["Database errors"] == "note"


def test_without_the_times_of_the_upkeep_a_cut_off_query_is_neither_good_nor_bad(morning):
    code, output, _ = morning(monitoring("06:20:30") | {"end of run 2026-12-15T07:20": check.NoAnswer("refused")})
    assert code == 2 and results(output)["Database errors"] == "NOT CHECKED"


def test_the_start_is_left_out_of_the_error_searches_in_winter_and_summer(morning):
    def starts(now: datetime) -> dict[str, str]:
        asked = [a for a in morning(now=now)[2] if a[1] == "start-query"]
        value = lambda a, name: a[a.index(name) + 1]  # noqa: E731
        return {
            value(a, "--query-string"): datetime.fromtimestamp(int(value(a, "--start-time")), check.UTC).strftime("%H:%M")
            for a in asked
        }

    assert starts(TUESDAY) == {
        check.REQUESTS: "06:00",
        check.RUNNING: "06:00",
        check.LATE_ERRORS: "06:06",
        check.DATABASE_LINES: "06:06",
    }
    summer = datetime(2027, 4, 6, 8, 30, tzinfo=check.BERLIN)
    assert starts(summer) == {
        check.REQUESTS: "05:00",
        check.RUNNING: "05:00",
        check.LATE_ERRORS: "05:06",
        check.DATABASE_LINES: "05:06",
    }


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
    monkeypatch.setattr(check, "aws", lambda *_: {"Commands": [ran(last)]})
    assert check.size_snapshot(datetime.fromisoformat(now).replace(tzinfo=check.BERLIN)).result == result


@pytest.mark.parametrize(
    "now, last, status, result",
    [
        ("2026-12-15T07:15", "2026-12-14T07:20", "Success", "ok"),  # today's comes at 07:20
        ("2026-12-14T07:15", "2026-12-11T07:20", "Success", "ok"),  # Monday: Friday's
        ("2026-12-15T07:25", "2026-12-14T07:20", "Success", "ok"),
        ("2026-12-15T07:31", "2026-12-15T07:20", "InProgress", "NOT CHECKED"),  # neither good nor bad yet
        ("2026-12-15T08:31", "2026-12-15T07:20", "InProgress", "FINDING"),  # longer than it may take
        ("2026-12-15T07:31", "2026-12-14T07:20", "Success", "FINDING"),
    ],
)
def test_the_upkeep_is_expected_from_the_same_morning(monkeypatch, now, last, status, result):
    monkeypatch.setattr(check, "aws", lambda *_: {"Commands": [ran(last, status)]})
    assert check.daily_upkeep(datetime.fromisoformat(now).replace(tzinfo=check.BERLIN)).result == result


def test_vulnerabilities_without_a_newer_base_image_are_shown_but_no_finding(morning):
    code, output, _ = morning({"ecr describe-image-scan-findings": scan(critical=2, high=5)})
    assert code == 0 and results(output)["Image scan"] == "note"
    assert "app 2 critical, 5 high; migrate 2 critical, 5 high (scanned 2026-12-14)" in output


def test_a_newer_base_image_is_a_finding_that_names_the_build_to_take(morning):
    # Also with an old scan that found nothing: it was made right after the push, and never again
    code, output, _ = morning(changed("docker hub", lambda a: a.update({"python:3.14-slim": NEW})))
    assert code == 1 and f"newer base image: python:3.14-slim@{NEW}; now app 0 critical" in output


def test_a_base_image_that_was_built_anew_only_for_other_processors_is_no_finding(morning):
    code, output, _ = morning(changed("docker hub", lambda a: a.update({"python:3.14-slim": NEW, NEW: a[OLD]})))
    assert code == 0 and results(output)["Image scan"] == "ok"


@pytest.mark.parametrize("status", ["IN_PROGRESS", "FAILED"])
def test_a_scan_that_is_not_complete_is_no_result(morning, status):
    code, output, _ = morning({"ecr describe-image-scan-findings": scan(status=status)})
    assert code == 2 and results(output)["Image scan"] == "NOT CHECKED"


def test_the_images_and_the_dockerfile_are_those_of_the_running_version(morning):
    asked = morning()[2]
    assert sorted(a[-1] for a in asked if a[1] == "describe-image-scan-findings") == [
        f"imageTag={VERSION}",
        f"imageTag=migrate-{VERSION}",
    ]
    assert ("git", "show", VERSION) in asked
    # As long as nothing is new, Docker Hub is only asked in the way that doesn't count as a pull
    assert {a[1] for a in asked if a[0] == "docker hub"} == {"HEAD"}


def test_the_dockerfile_is_the_one_the_version_was_built_from(monkeypatch, tmp_path):
    git = ["git", "-C", str(tmp_path), "-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false"]
    dockerfile = tmp_path / "app/Dockerfile"
    dockerfile.parent.mkdir()
    dockerfile.write_text("as built", encoding="utf-8")
    for command in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "a version"]):
        subprocess.run([*git, *command], check=True)
    dockerfile.write_text("changed since then", encoding="utf-8")
    monkeypatch.setattr(check, "ROOT", tmp_path)
    assert check.dockerfile("HEAD") == "as built"
    with pytest.raises(check.NoAnswer, match="git fetch"):
        check.dockerfile("0" * 40)


class Answer(io.BytesIO):
    headers = {"Docker-Content-Digest": NEW}


def test_docker_hub_is_asked_as_told(monkeypatch):
    asked = []

    def urlopen(request, timeout):
        asked.append(request)
        return Answer(b'{"token": "x"}' if isinstance(request, str) else b'{"manifests": []}')

    monkeypatch.setattr(check.urllib.request, "urlopen", urlopen)
    assert check.hub("python", "3.14-slim", "HEAD") == (NEW, {}) and check.hub("python", OLD) == (NEW, {"manifests": []})
    assert [(r.get_method(), r.full_url.rpartition("/")[2]) for r in asked[1::2]] == [("HEAD", "3.14-slim"), ("GET", OLD)]


@pytest.mark.parametrize(
    "problem", [urllib.error.HTTPError("https://x", 429, "Too Many Requests", {}, None), TimeoutError("timed out")]
)
def test_docker_hub_without_an_answer_is_not_checked(monkeypatch, problem):
    def refuse(*_, **__):
        raise problem

    monkeypatch.setattr(check.urllib.request, "urlopen", refuse)
    with pytest.raises(check.NoAnswer, match="Docker Hub gave no answer about python: .*(Too Many|timed out)"):
        check.hub("python", "3.14-slim", "HEAD")


def test_it_looks_at_the_images_that_the_pipeline_builds():
    dockerfile = (ROOT / "app/Dockerfile").read_text(encoding="utf-8")
    assert re.findall(r"^FROM .* AS (\w+)$", dockerfile, re.MULTILINE) == list(check.IMAGES)
    assert [target for *_, target in check.BASE.findall(dockerfile)] == list(check.IMAGES)
    pipeline = (ROOT / ".github/workflows/app.yml").read_text(encoding="utf-8")
    assert f"for target in {' '.join(check.IMAGES)}; do" in pipeline
    assert f'tag="{check.IMAGES["migrate"]}$GITHUB_SHA"' in pipeline and f'/{check.REGISTRY}:$tag"' in pipeline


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
    monitoring = (ROOT / "terraform/modules/observability/main.tf").read_text(encoding="utf-8")
    assert 'full_name = "${var.name_prefix}-obs"' in monitoring
    silent = re.findall(r'alarm_name\s*= "\$\{local.full_name\}-([a-z-]+)"', monitoring)
    assert sorted(check.ALARMS) == sorted([f"{check.DATABASE}-{name}" for name in made] + [f"{check.PROJECT}-obs-{name}" for name in silent])
    assert len(check.ALARMS) == 7


def test_it_expects_every_installation_that_terraform_makes():
    module = (ROOT / "terraform/modules/observability/main.tf").read_text(encoding="utf-8")
    prefix = re.search(r'document_prefix\s*=\s*"([^"]+)"', (ROOT / "terraform/live/40-observability/main.tf").read_text(encoding="utf-8")).group(1)
    kinds = re.findall(r'association_name\s*= "\$\{var.document_prefix\}-\$\{each.key\}-([a-z]+)"', module)
    assert kinds == ["stack", "metrics"]
    documents = re.search(r"\n  documents = \{\n(.*?)\n  \}\n", module, re.DOTALL).group(1)
    measured = re.search(r"measured_servers = \{(.*?)\}", module).group(1)
    servers = {"stack": re.findall(r"^    (\w+) = \{", documents, re.MULTILINE), "metrics": re.findall(r"(\w+) = ", measured)}
    assert sorted(check.INSTALLS) == sorted(f"{prefix}-{server}-{kind}" for kind in kinds for server in servers[kind])
    assert len(check.INSTALLS) == 4


@pytest.mark.parametrize(
    "module, document, expected, at",
    [
        ("size_snapshot", "snapshot", check.SNAPSHOT, check.SNAPSHOT_AT),
        ("daily_upkeep", "upkeep", check.UPKEEP, check.UPKEEP_AT),
    ],
)
def test_it_looks_for_the_scripts_that_30_app_schedules_while_the_servers_run(module, document, expected, at):
    stack = (ROOT / "terraform/live/30-app/main.tf").read_text(encoding="utf-8")
    prefix = re.search(r'document_prefix\s*=\s*"([^"]+)"', stack).group(1)
    name = re.search(rf'resource "aws_ssm_document" "{document}" \{{\s*name\s*=\s*"([^"]+)"', (ROOT / "terraform/modules/app-deploy/main.tf").read_text(encoding="utf-8")).group(1)  # fmt: skip
    assert expected == name.replace("${var.document_prefix}", prefix)

    schedule = re.search(rf'\nmodule "{module}" \{{.*?\n\}}', stack, re.DOTALL).group(0)
    assert f"module.deploy.{document}_document_name" in schedule
    minute, hour = re.search(r'cron\s*=\s*"cron\((\d+) (\d+) \? \* MON-FRI \*\)"', schedule).groups()
    assert at == check.time(int(hour), int(minute))
    stop_hour = re.search(r'variable "stop_cron" \{.*?cron\(0 (\d+) ', (ROOT / "terraform/modules/scheduler/variables.tf").read_text(encoding="utf-8"), re.DOTALL).group(1)  # fmt: skip
    assert check.READY < at < check.time(int(stop_hour)) == check.STOP
