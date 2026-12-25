"""The morning check of the account: servers, database, alarms, images, errors since the start, resources, credits (read-only).

    app/.venv/Scripts/python scripts/morning_check.py          needs an AWS login (AWS_PROFILE) and AWS_REGION

(Python on Windows knows no time zones by itself; the app's environment has them. On Linux any Python 3.14 works.)

For weekdays after 07:10 Berlin time: the servers and the database start at 07:00, and what happens in the first minutes
(503 answers, database restarts) is part of every start, so it is counted but is no finding.

Prints a verdict and one line per check. Exits with 0 = PASS, 1 = FINDING, 2 = NOT CHECKED (something gave no answer).
A check without an answer is never shown as ok. Times are Berlin time. Account IDs are not printed.
Besides AWS it asks Docker Hub, without a login, which build of the two public base images is the newest.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time as clock
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PROJECT = "aws-datasite"
ROOT = Path(__file__).resolve().parents[1]
try:
    BERLIN = ZoneInfo("Europe/Berlin")
except ZoneInfoNotFoundError:
    print("NOT CHECKED: this Python has no time zones, use the one in app/.venv")
    sys.exit(2)
START, START_OVER, READY, STOP = time(7, 0), time(7, 6), time(7, 10), time(19, 0)  # weekdays

SERVERS = [f"{PROJECT}-{name}" for name in ("nat", "app", "obs")]
DATABASE = f"{PROJECT}-db"
ALARMS = [f"{DATABASE}-{name}" for name in ("cpu-high", "disk-burst-low", "logins-failed", "reads-slow", "storage-low")]
ALARMS += [f"{PROJECT}-obs-{name}" for name in ("silent", "storage-low")]
INSTALLS = ["datasite-app-stack", "datasite-nat-metrics", "datasite-obs-metrics", "datasite-obs-stack"]
SNAPSHOT, SNAPSHOT_AT = "datasite-snapshot", time(18, 30)  # weekdays: the sizes and the use of the tables and indexes
UPKEEP, UPKEEP_AT = "datasite-upkeep", time(7, 20)  # weekdays: the stored sales, ratings and lists of top products
RUN_LONGEST = timedelta(minutes=45)  # after that, SSM ends the upkeep
REGISTRY = f"{PROJECT}/app"
# The targets of app/Dockerfile, and what stands before the commit in their tags. The size snapshot runs in the second one
IMAGES = {"app": "", "migrate": "migrate-"}
APP_LOG, DATABASE_LOG = "/datasite/app", f"/aws/rds/instance/{DATABASE}/postgresql"

DISK_BURST_MIN = 30  # percent, like the alarm
CREDITS_MIN = 45  # USD: the 15 that must stay + about one month of running
TRAFFIC_SILENT = timedelta(minutes=5)  # the background traffic sends more than one request per second
LOG_SILENT = timedelta(minutes=10)  # the exporter's logins write to the database log every 30 seconds
PERSONAL_LOGIN = "dbadmin"  # a typing error in a SQL tool is not a fault of the system

# The upkeep needs the whole database for some seconds, and the queries of the monitoring are cut off after 5: by the
# database, or by the exporter that gives up. One that began just before the end of the upkeep fails just after it
MONITORING_LOGIN = "shop_monitor"
CUT_OFF = re.compile(r"canceling statement due to (statement timeout|user request)")
CUT_OFF_LATE = timedelta(seconds=10)

# Database events that belong to a start at 07:00, and to nothing else
START_EVENTS = re.compile(r"recovery|restarted|shutdown", re.IGNORECASE)
BAD_EVENTS = re.compile(r"critically low|failover|failed|failure|storage.*(full|exhausted|run out)|incompatible", re.IGNORECASE)

REQUESTS = 'filter message = "request" | stats count(*) as n, max(@timestamp) as last by status, error | sort n desc'
RUNNING = 'filter message = "request" | stats latest(version) as running'  # the commit that answers now
LATE_ERRORS = (
    'filter message = "request" and status >= 500'
    " | stats count(*) as n, min(@timestamp) as first, max(@timestamp) as last by status, error | sort n desc"
)
# Every line is counted, not only the errors: an empty log must not look like a log without errors
DATABASE_LINES = (
    r"parse @message /UTC:[^:]*:(?<login>[^@:]*)@/ | parse @message /:(?<level>ERROR|FATAL|PANIC): +(?<text>.{0,80})/"
    " | stats count(*) as n, min(@timestamp) as first, max(@timestamp) as last by level, login, text | sort n desc | limit 1000"
)

# A base image in the Dockerfile: name, tag, digest, target
BASE = re.compile(r"^FROM ([a-z]+):(\S+)@(sha256:[0-9a-f]{64}) AS (\w+)$", re.MULTILINE)
HUB = "https://registry-1.docker.io/v2/library"
HUB_LOGIN = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:library"
INDEX = "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json"

AWS = [shutil.which("aws") or "aws"]  # the command that runs the AWS CLI
OK, NOTE, FINDING, NOT_CHECKED = "ok", "note", "FINDING", "NOT CHECKED"


class NoAnswer(Exception):
    """No usable answer from AWS (or Git, or Docker Hub): the check that needed it was not done."""


@dataclass(frozen=True)
class Row:
    check: str
    result: str
    evidence: str


def aws(*args: str):
    result = subprocess.run([*AWS, *args, "--output", "json"], capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        reason = re.search(r"\((\w+)\)", result.stderr)
        raise NoAnswer(f"aws {' '.join(args[:2])} failed: {reason.group(1) if reason else f'exit {result.returncode}'}")
    return json.loads(result.stdout or "null")


def search(group: str, start: datetime, end: datetime, query: str) -> list[dict]:
    """The rows of one CloudWatch Logs Insights query."""
    when = ["--start-time", str(int(start.timestamp())), "--end-time", str(int(end.timestamp()))]
    query_id = aws("logs", "start-query", "--log-group-name", group, *when, "--query-string", query)["queryId"]
    for _ in range(60):
        answer = aws("logs", "get-query-results", "--query-id", query_id)
        if answer["status"] == "Complete":
            return [{cell["field"]: cell["value"] for cell in row} for row in answer["results"]]
        if answer["status"] not in ("Scheduled", "Running"):
            raise NoAnswer(f"the search in {group} ended as {answer['status']}")
        clock.sleep(1)
    raise NoAnswer(f"the search in {group} took longer than a minute")


def dockerfile(version: str) -> str:
    """The Dockerfile a version was built from. The one in the working folder may be newer than what runs."""
    shown = subprocess.run(
        ["git", "-C", str(ROOT), "show", f"{version}:app/Dockerfile"], capture_output=True, text=True, encoding="utf-8"
    )
    if shown.returncode != 0:
        raise NoAnswer(f"the running version {version[:7]} is not in this copy of the repository, run git fetch")
    return shown.stdout


def hub(name: str, reference: str, method: str = "GET") -> tuple[str, dict]:
    """An official image on Docker Hub, by tag or digest: its digest, and its image for each architecture.

    HEAD gives only the digest, and unlike GET it doesn't count as a pull (they are limited per hour and address).
    """
    try:
        with urllib.request.urlopen(f"{HUB_LOGIN}/{name}:pull", timeout=10) as answer:
            headers = {"Authorization": f"Bearer {json.load(answer)['token']}", "Accept": INDEX}
        request = urllib.request.Request(f"{HUB}/{name}/manifests/{reference}", method=method, headers=headers)
        with urllib.request.urlopen(request, timeout=10) as answer:
            return answer.headers["Docker-Content-Digest"], json.load(answer) if method == "GET" else {}
    except (OSError, ValueError) as problem:
        raise NoAnswer(f"Docker Hub gave no answer about {name}: {problem}") from problem


def berlin(moment: str | datetime) -> datetime:
    """AWS writes its times in three ways; a log search gives UTC without saying so."""
    moment = datetime.fromisoformat(moment) if isinstance(moment, str) else moment
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(BERLIN)


def span(row: dict) -> str:
    return f"{berlin(row['first']):%H:%M:%S}-{berlin(row['last']):%H:%M:%S}"


def today_at(now: datetime, at: time) -> datetime:
    return datetime.combine(now.date(), at, tzinfo=BERLIN)


def in_a_start(moment: datetime) -> bool:
    return moment.weekday() < 5 and START <= moment.time() < START_OVER


# --- The checks: each one asks AWS and judges the answer ---------------------------------------------------------


def servers(now: datetime) -> Row:
    found = aws(
        "ec2", "describe-instances", "--filters", f"Name=tag:project,Values={PROJECT}", "Name=instance-state-name,Values=running"
    )
    names = {
        tag["Value"]: i["InstanceId"]
        for r in found["Reservations"]
        for i in r["Instances"]
        for tag in i["Tags"]
        if tag["Key"] == "Name"
    }
    online = {
        i["InstanceId"]
        for i in aws("ssm", "describe-instance-information")["InstanceInformationList"]
        if i["PingStatus"] == "Online"
    }
    bad = [f"{s} not running" for s in SERVERS if s not in names]
    bad += [f"{s} not online in SSM" for s in SERVERS if s in names and names[s] not in online]
    return Row("Servers", FINDING if bad else OK, ", ".join(bad) or f"{len(SERVERS)} running and online in SSM")


def database(now: datetime) -> Row:
    db = aws("rds", "describe-db-instances", "--db-instance-identifier", DATABASE)["DBInstances"][0]
    bad = []
    if db["DBInstanceStatus"] not in ("available", "backing-up"):
        bad.append("not available")
    if db["PubliclyAccessible"]:
        bad.append("PUBLICLY ACCESSIBLE")
    waiting = sorted(db.get("PendingModifiedValues") or {})
    evidence = f"{db['DBInstanceStatus']}, PostgreSQL {db['EngineVersion']}" + "".join(f", {b}" for b in bad)
    if waiting:
        evidence += f", changes waiting: {', '.join(waiting)}"
    return Row("Database", FINDING if bad else NOTE if waiting else OK, evidence)


def alarms(now: datetime) -> Row:
    states = {
        a["AlarmName"]: a["StateValue"]
        for a in aws("cloudwatch", "describe-alarms")["MetricAlarms"]
        if a["AlarmName"].startswith(PROJECT)
    }
    bad = [f"{name} missing" for name in ALARMS if name not in states]
    bad += [f"{name} {state}" for name, state in sorted(states.items()) if state != "OK"]
    return Row("CloudWatch alarms", FINDING if bad else OK, ", ".join(bad) or f"all {len(states)} OK")


def installs(now: datetime) -> Row:
    found = {
        a.get("AssociationName"): a.get("Overview", {}).get("Status") for a in aws("ssm", "list-associations")["Associations"]
    }
    bad = [f"{name} {found.get(name) or 'missing'}" for name in INSTALLS if found.get(name) != "Success"]
    return Row("SSM associations", FINDING if bad else OK, ", ".join(bad) or f"all {len(INSTALLS)} Success")


def scheduled_run(name: str, document: str, at: time, now: datetime) -> Row:
    """The newest run of a script that a schedule starts every weekday. In its first 10 minutes the one before counts."""
    due = today_at(now, at)
    while due > now - timedelta(minutes=10) or due.weekday() >= 5:
        due -= timedelta(days=1)
    runs = aws("ssm", "list-commands", "--filters", f"key=DocumentName,value={document}")["Commands"]
    if not runs:
        return Row(name, FINDING, f"never ran, expected {due:%a %H:%M}")
    last = max(runs, key=lambda run: berlin(run["RequestedDateTime"]))
    when = berlin(last["RequestedDateTime"])
    if when < due:
        return Row(name, FINDING, f"last run {when:%a %Y-%m-%d %H:%M}, expected {due:%a %H:%M}")
    if last["Status"] in ("Pending", "InProgress") and now - when < RUN_LONGEST:
        return Row(name, NOT_CHECKED, f"still running since {when:%a %H:%M}")
    return Row(name, OK if last["Status"] == "Success" else FINDING, f"{last['Status']}, {when:%a %H:%M}")


def size_snapshot(now: datetime) -> Row:
    return scheduled_run("Size snapshot", SNAPSHOT, SNAPSHOT_AT, now)


def daily_upkeep(now: datetime) -> Row:
    return scheduled_run("Daily upkeep", UPKEEP, UPKEEP_AT, now)


def newer_build(name: str, tag: str, pinned: str) -> str | None:
    """What the tag of a base image leads to now, if that is another ARM image than the pinned one."""
    newest, _ = hub(name, tag, "HEAD")
    if newest == pinned:
        return None
    # The digest covers all architectures, and each is built at its own time: only the one of our servers counts
    ours, theirs = (
        next(image["digest"] for image in hub(name, digest)[1]["manifests"] if image["platform"]["architecture"] == "arm64")
        for digest in (pinned, newest)
    )
    return f"{name}:{tag}@{newest}" if ours != theirs else None


def image_scan(now: datetime) -> Row:
    """What the registry found in the images of the running version, and whether anything can be done about it.

    There are nearly always known vulnerabilities without a fix, and the scan doesn't say which have one. A fix reaches
    our images with a newer build of their base image: that is the finding. The numbers alone are a note.
    """
    version = search(APP_LOG, today_at(now, START), now, RUNNING)[0]["running"]
    bases = {target: base for *base, target in BASE.findall(dockerfile(version))}

    def look(target: str) -> tuple[int, int, datetime, str | None]:
        image = ["--repository-name", REGISTRY, "--image-id", f"imageTag={IMAGES[target]}{version}"]
        scan = aws("ecr", "describe-image-scan-findings", *image)
        if scan["imageScanStatus"]["status"] != "COMPLETE":
            raise NoAnswer(f"the scan of the image {target} is {scan['imageScanStatus']['status']}")
        counts = scan["imageScanFindings"]["findingSeverityCounts"]
        scanned = berlin(scan["imageScanFindings"]["imageScanCompletedAt"])
        return counts.get("CRITICAL", 0), counts.get("HIGH", 0), scanned, newer_build(*bases[target])

    with ThreadPoolExecutor() as pool:
        critical, high, scanned, newer = zip(*pool.map(look, IMAGES), strict=True)
    numbers = "; ".join(f"{target} {c} critical, {h} high" for target, c, h in zip(IMAGES, critical, high, strict=True))
    numbers += f" (scanned {min(scanned):%Y-%m-%d})"
    if any(newer):
        return Row("Image scan", FINDING, f"newer base image: {', '.join(filter(None, newer))}; now {numbers}")
    return Row("Image scan", NOTE if sum(critical + high) else OK, f"{numbers}; the base images are the newest")


def events(now: datetime) -> Row:
    hours = 72 if now.weekday() == 0 else 24  # on Monday back to Friday morning
    source = ["--source-type", "db-instance", "--source-identifier", DATABASE]
    found = aws("rds", "describe-events", *source, "--duration", str(hours * 60))["Events"]
    bad, normal = [], 0
    for event in found:
        when, message = berlin(event["Date"]), event["Message"]
        if BAD_EVENTS.search(message) or (START_EVENTS.search(message) and not in_a_start(when)):
            bad.append(f"{when:%a %H:%M:%S} {message[:70]}")
        else:
            normal += 1
    if not found:
        return Row("Database events", NOT_CHECKED, f"no events in {hours} h, not even the start at 07:00")
    return Row(
        "Database events",
        FINDING if bad else OK,
        "; ".join(bad) or f"{normal} in {hours} h; no low memory, failure or restart outside a normal start",
    )


def requests(now: datetime) -> Row:
    rows = search(APP_LOG, today_at(now, START), now, REQUESTS)
    if not rows:
        return Row("App requests", FINDING, "none since 07:00: the app, the background traffic or the log is down")
    last = max(berlin(r["last"]) for r in rows)
    counts = ", ".join(f"{r['n']} x {r['status']}" + (f" {r['error']}" if r.get("error") else "") for r in rows)
    if now - last > TRAFFIC_SILENT:
        return Row("App requests", FINDING, f"none since {last:%H:%M:%S}; before: {counts}")
    return Row("App requests", OK, f"{counts}; last {last:%H:%M:%S}")


def server_errors(now: datetime) -> Row:
    rows = search(APP_LOG, today_at(now, START_OVER), now, LATE_ERRORS)
    bad = [f"{r['n']} x {r['status']} {r.get('error', '')} {span(r)}" for r in rows]
    return Row("App 5xx after the start", FINDING if bad else OK, "; ".join(bad) or "none since 07:06")


def upkeep_times(now: datetime) -> list[tuple[datetime, datetime]]:
    """From when until when the upkeep ran today, started by its schedule or by hand."""
    times = []
    for run in aws("ssm", "list-commands", "--filters", f"key=DocumentName,value={UPKEEP}")["Commands"]:
        began = berlin(run["RequestedDateTime"])
        if began.date() != now.date():
            continue
        if run["Status"] in ("Pending", "InProgress"):
            times.append((began, now))
            continue
        found = aws("ssm", "list-command-invocations", "--command-id", run["CommandId"], "--details")["CommandInvocations"]
        ended = [berlin(step["ResponseFinishDateTime"]) for server in found for step in server["CommandPlugins"]]
        if ended:  # else it never reached the server
            times.append((began, max(ended) + CUT_OFF_LATE))
    return times


def cut_off_by_the_upkeep(errors: list[dict], now: datetime) -> list[dict]:
    """The queries of the monitoring that were cut off while the upkeep ran. A row that also counts later ones is not among them."""
    cut = [r for r in errors if r["level"] == "ERROR" and r.get("login") == MONITORING_LOGIN and CUT_OFF.match(r["text"])]
    times = upkeep_times(now) if cut else []
    return [r for r in cut if any(began <= berlin(r["first"]) and berlin(r["last"]) <= ended for began, ended in times)]


def database_errors(now: datetime) -> Row:
    rows = search(DATABASE_LOG, today_at(now, START_OVER), now, DATABASE_LINES)
    if not rows:
        return Row("Database errors", NOT_CHECKED, "no line at all in the database log since 07:06")
    last = max(berlin(r["last"]) for r in rows)
    if now - last > LOG_SILENT:
        return Row("Database errors", NOT_CHECKED, f"no line in the database log since {last:%H:%M:%S}")
    errors = [r for r in rows if r.get("level")]
    own = [r for r in errors if r.get("login") == PERSONAL_LOGIN and r["level"] != "PANIC"]
    cut = cut_off_by_the_upkeep(errors, now)
    bad = [r for r in errors if r not in own and r not in cut]
    listed = bad or own + cut
    shown = [
        f"{r['n']} x {r['level']} {r.get('login') or '(no login)'}: {r['text']} {span(r)}"
        + (" (during the daily upkeep)" if r in cut else "")
        for r in listed[:5]
    ]
    more = f"; and {len(listed) - 5} other kinds" if len(listed) > 5 else ""
    lines = sum(int(r["n"]) for r in rows)
    result = FINDING if bad else NOTE if listed else OK
    return Row("Database errors", result, "; ".join(shown) + more if shown else f"none in {lines} log lines since 07:06")


def metric(now: datetime, name: str, statistic: str) -> float:
    """The lowest or highest value since the start."""
    found = aws(
        *("cloudwatch", "get-metric-statistics", "--namespace", "AWS/RDS", "--metric-name", name),
        *("--dimensions", f"Name=DBInstanceIdentifier,Value={DATABASE}", "--period", "300", "--statistics", statistic),
        *("--start-time", today_at(now, START).isoformat(), "--end-time", now.isoformat()),
    )["Datapoints"]
    if not found:
        raise NoAnswer(f"no values of {name} since 07:00")
    return (min if statistic == "Minimum" else max)(point[statistic] for point in found)


def disk_burst(now: datetime) -> Row:
    lowest = metric(now, "EBSByteBalance%", "Minimum")
    return Row(
        "Disk burst balance", OK if lowest >= DISK_BURST_MIN else FINDING, f"lowest {lowest:.0f} % (limit {DISK_BURST_MIN} %)"
    )


def memory_and_cpu(now: datetime) -> Row:
    # No limits: swap was as high on healthy days as before the crashes, and surplus credits are normally paid back
    swap, surplus = metric(now, "SwapUsage", "Maximum") / 1024**2, metric(now, "CPUSurplusCreditBalance", "Maximum")
    return Row(
        "Swap, CPU credits", OK, f"swap up to {swap:.0f} MB, surplus CPU credits up to {surplus:.1f} (for information, no limit)"
    )


def credits_left(now: datetime) -> Row:
    plan = aws("freetier", "get-account-plan-state", "--region", "us-east-1")
    left = float(plan["accountPlanRemainingCredits"]["amount"])
    ok = left >= CREDITS_MIN and plan["accountPlanStatus"] == "ACTIVE"
    return Row("AWS credits", OK if ok else FINDING, f"${left:.2f} left (limit ${CREDITS_MIN}), plan {plan['accountPlanStatus']}")


CHECKS = {
    "Servers": servers,
    "Database": database,
    "CloudWatch alarms": alarms,
    "SSM associations": installs,
    "Size snapshot": size_snapshot,
    "Daily upkeep": daily_upkeep,
    "Image scan": image_scan,
    "Database events": events,
    "App requests": requests,
    "App 5xx after the start": server_errors,
    "Database errors": database_errors,
    "Disk burst balance": disk_burst,
    "Swap, CPU credits": memory_and_cpu,
    "AWS credits": credits_left,
}


def run(name: str, now: datetime) -> Row:
    try:
        return CHECKS[name](now)
    except NoAnswer as problem:
        return Row(name, NOT_CHECKED, str(problem))
    except (KeyError, IndexError, TypeError, ValueError) as problem:
        return Row(name, NOT_CHECKED, f"unexpected answer ({type(problem).__name__})")


def verdict(rows: list[Row]) -> tuple[str, int]:
    results = [row.result for row in rows]
    if FINDING in results:
        return FINDING, 1
    return (NOT_CHECKED, 2) if NOT_CHECKED in results else ("PASS", 0)


def main(now: datetime | None = None) -> int:
    now = (now or datetime.now(UTC)).astimezone(BERLIN)
    if now.weekday() >= 5 or not READY <= now.time() < STOP:
        print(
            f"NOT CHECKED: it is {now:%a %H:%M} in Berlin. The servers run on weekdays 07:00-19:00, the check works from 07:10."
        )
        return 2
    if not (os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")):
        print("NOT CHECKED: set AWS_REGION")
        return 2
    try:
        aws("sts", "get-caller-identity")  # first and alone: without a login every check would fail the same way
    except NoAnswer:
        print("NOT CHECKED: no AWS login (set AWS_PROFILE, then sign in with aws login)")
        return 2
    with ThreadPoolExecutor(max_workers=6) as pool:
        rows = list(pool.map(lambda name: run(name, now), CHECKS))
    word, code = verdict(rows)
    print(f"{word}  morning check {now:%a %Y-%m-%d %H:%M} (Berlin time)\n")
    for row in rows:
        print(re.sub(r"\b\d{12}\b", "<account>", f"{row.result:<12} {row.check:<24} {row.evidence}"))
    return code


if __name__ == "__main__":
    sys.exit(main())
