"""Starts the monitoring server's containers as on the server, sends traces to Tempo and reads them back (pipeline only: it needs Docker).

    python scripts/ci_test_traces.py        (workflow "traces"; prints a summary for the run's page)

The files of terraform/modules/observability are filled in as Terraform does it and started as scripts/install.sh does it: the same images,
memory limits, rights and volumes. Only the containers' output stays on the runner, which has no AWS access.

What it proves: Tempo accepts its settings and starts without any rights; it takes traces from another machine on one port and answers
questions on this machine only; Grafana finds a trace by a request's ID; this Tempo understands every question of the dashboard "Request"
and answers it with what the panels should show (a misspelt question would be an empty panel there, not an error); more traffic than the
shop gets stays inside the memory limit; the traces are still there after the evening stop, and after a crash; and old traces really leave
the disk. For the last one a second Tempo runs with the same settings and shorter times (short_lived()).

The messages are built and sent by the shop's own code (app/shop/traces.py), so that a format this Tempo doesn't take is seen here.
"""

import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path

from ci_test_alerts import MODULE, ROOT, images

sys.path.insert(0, str(ROOT / "app"))
from shop import traces as shop  # noqa: E402

OBS = MODULE / "files/obs"
DASHBOARD = json.loads((OBS / "grafana/request.json").read_text(encoding="utf-8"))
PROJECT = "datasite-obs"
TEMPO, GRAFANA = "http://127.0.0.1:3200", "http://127.0.0.1:3000"
SHORT_LIVED, SHORT_LIVED_TRACES = "tempo-short-lived", "127.0.0.1:4319"

LOAD_SECONDS = 60
LOAD_RATE = 50  # traces per second: the most the load test button allows; the background traffic makes 1.5
NOT_YET = (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError)  # an HTTPError is a URLError


# --- The server's files ----------------------------------------------------------------------


def filled(text: str, login_dir: str) -> str:
    """What Terraform's templatefile() makes of a file, with the ports of the server."""
    values = {"prometheus_port": "9090", "grafana_port": "3000", "traces_port": "4318", "region": "eu-north-1", "log_group": "/test/obs",
              "login_dir": login_dir, "monitor_login": "shop_monitor", "db_name": "shop",
              **{f"images.{name}": image for name, image in images().items()}}  # fmt: skip
    text = re.sub(r"(?<!\$)\$\{([a-z_.]+)\}", lambda found: values[found.group(1)], text)
    return text.replace("$${", "${")


def output_stays_here(compose: str) -> str:
    """The compose file without the way to CloudWatch, which needs the server's role."""
    text, removed = re.subn(r"^    logging:\n(?:      .*\n)+", "", compose, flags=re.MULTILINE)
    if not removed or "driver: awslogs" in text:
        raise ValueError("the containers' logging was not found in the compose file")
    return text


def short_lived(settings: str) -> str:
    """Tempo's settings with a week turned into seconds, and with less waiting before it looks for old traces."""
    changes = {
        "block_retention: 168h\n": ("block_retention: 20s\n", 2),
        "  provider:\n": ("  provider:\n    retention:\n      interval: 10s\n", 1),
        "    backend: local\n": ("    backend: local\n    blocklist_poll: 5s\n", 1),
    }
    for old, (new, times) in changes.items():
        if settings.count(old) != times:
            raise ValueError(f"{old!r} is not {times} times in tempo.yaml: this script and the file no longer fit together")
        settings = settings.replace(old, new)
    # What was marked as too old goes a little later (an hour, by default), so that a question still running can finish
    return re.sub(r"^( +)(block_retention: 20s\n)", r"\1\2\1compacted_block_retention: 10s\n", settings, flags=re.MULTILINE)


def write_files(folder: Path) -> None:
    """The project's folder, as the SSM document writes it. The database's login is empty, as before its password is set."""
    project, login = folder / "project", folder / "login"
    for path in (project / "grafana/provisioning/datasources", project / "grafana/dashboards", login):
        path.mkdir(parents=True)
    for name in ("uri", "password", "grafana-address", "grafana-password", "rds-ca.pem"):
        (login / name).write_text("")

    def read(name: str) -> str:
        return (OBS / name).read_text(encoding="utf-8")

    (project / "compose.yaml").write_text(filled(output_stays_here(read("compose.yaml")), login.as_posix()))
    (project / "grafana/provisioning/datasources/files.yaml").write_text(filled(read("grafana/datasources.yaml"), login.as_posix()))
    for name, source in {"tempo.yaml": "tempo.yaml", "prometheus.yml": "prometheus.yml", "banner.yaml": "alerting/banner.yaml"}.items():
        (project / name).write_text(read(source))
    topics = {name: f"arn:aws:sns:eu-north-1:123456789012:test-{name.lower()}" for name in ("ALERTS_TOPIC_ARN", "HEARTBEAT_TOPIC_ARN")}
    (project / ".env").write_text("".join(f"{name}={arn}\n" for name, arn in topics.items()))
    (folder / "short-lived.yaml").write_text(short_lived(read("tempo.yaml")))


# --- Traces ----------------------------------------------------------------------------------

# A request as the shop describes it: itself and its steps, with the time from its start to theirs and how long they took, in milliseconds
STEPS = [
    ("POST /orders", 0, 42), ("wait for a connection", 1, 3), ("begin", 5, 1), ("product_prices", 7, 6), ("take_stock", 14, 5),
    ("add_order", 20, 5), ("add_order_lines", 26, 4), ("add_payment", 31, 4), ("commit", 36, 5),
]  # fmt: skip


def new_id() -> str:
    return uuid.uuid4().hex  # as the shop makes its request IDs


def payload(ids: list[str]) -> bytes:
    """The message of the shop for requests that have just ended."""
    began = time.time_ns() - 60_000_000
    whole, *steps = [shop.Step(name, after / 1000, (after + took) / 1000) for name, after, took in STEPS]
    attributes = {"http.request.method": "POST", "http.route": "/orders", "http.response.status_code": 201}
    return shop.message([shop.Trace(trace, whole, began, attributes, steps) for trace in ids], "test")


def send(ids: list[str], address: str) -> int:
    """Sends the traces and returns the size of the message. Anything but a full acceptance is an error."""
    body = payload(ids)
    shop.send(address, body)
    return len(body)


def steps_in(answer: dict) -> list[str]:
    """The names of the steps in Tempo's answer to a question by ID."""
    trace = answer.get("trace") or {}
    return sorted(span["name"] for part in trace.get("resourceSpans", []) for scope in part["scopeSpans"] for span in scope["spans"])


def ask(url: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}), timeout=15) as answer:
        return json.load(answer)


def complete(trace: str) -> bool:
    """Grafana gets every step of this trace from Tempo, by the address in its settings."""
    try:
        return steps_in(ask(f"{GRAFANA}/api/datasources/proxy/uid/tempo/api/v2/traces/{trace}")) == sorted(name for name, _, _ in STEPS)
    except NOT_YET:
        return False


def panel(kind: str, **fields: str) -> dict[str, list[dict[str, list]]]:
    """What a panel of the dashboard gets: its own questions, with the fields at the top filled in as Grafana's page does it. For each
    question its tables: the name of a column (a line of a chart: its name) and the values."""
    (asked,) = [one for one in DASHBOARD["panels"] if one["type"] == kind]
    queries = [
        {**target, "datasource": asked["datasource"], "query": re.sub(r"\$([a-z_]+)", lambda found: fields[found.group(1)], target["query"])}
        for target in asked["targets"]
    ]
    times = {"from": "0", "to": "0"} if kind == "traces" else {"from": "now-1h", "to": "now"}  # by its ID a trace is found in any time
    try:
        results = ask(f"{GRAFANA}/api/ds/query", {"queries": queries, **times})["results"]
    except urllib.error.HTTPError as refused:
        raise RuntimeError(f"{asked['title']}: {refused.read().decode()[:500]}") from refused
    tables = {}
    for name, result in results.items():
        if "error" in result:
            raise RuntimeError(f"{asked['title']}, question {name}: {result['error']}")
        tables[name] = [
            {field["name"]: values for field, values in zip(frame["schema"]["fields"], frame["data"]["values"], strict=False)}
            for frame in result.get("frames", [])
        ]
    return tables


def shown_by_grafana(trace: str) -> list[str]:
    """The steps of a request in the panel that draws them."""
    return sorted(step for table in panel("traces", request_id=trace)["A"] for step in table.get("operationName", []))


def table_answers() -> list[str]:
    """The table of slow requests, asked after the load: each request there took 42 ms."""
    took = time.monotonic()
    (slow,) = panel("table", slower_than="20ms", route=".*")["A"]
    columns = {"traceIdHidden", "traceName", "time", "duration", "http.response.status_code"}
    if not columns <= set(slow) or len(slow["duration"]) != 50 or {round(value / 1e6) for value in slow["duration"]} != {STEPS[0][2]}:
        raise RuntimeError(f"the table of slow requests would show {({name: values[:2] for name, values in slow.items()})}")
    if set(shown_by_grafana(slow["traceIdHidden"][0])) != {name for name, _, _ in STEPS}:
        raise RuntimeError("a click on a row of the table would open no request")
    for wrong in ({"slower_than": "100ms", "route": ".*"}, {"slower_than": "20ms", "route": "/products"}):
        if any(table.get("traceIdHidden") for table in panel("table", **wrong)["A"]):
            raise RuntimeError(f"the table shows other requests than chosen: {wrong}")
    return [f"the dashboard's table of slow requests: 50 rows, a click opens one, both filters work ({time.monotonic() - took:.1f} s for 4 questions)"]


def lines_of(question: list[dict[str, list]]) -> dict[str, float]:
    """The lines of a chart, each with the sum of its values."""
    return {name: sum(filter(None, values)) for line in question for name, values in line.items() if name != "time"}


def chart_answers(sent: int) -> list[str]:
    """The chart of the steps, with this many requests in it: each took 42 ms, and each of its steps as long as in STEPS. A chart ends 30 to 90
    seconds ago: Tempo leaves the last 30 seconds out, and the minute that isn't over then (query_end_cutoff). So this waits for the last request."""
    took, expected = time.monotonic(), sent * STEPS[0][2] / 1000
    while (whole := sum(lines_of((chart := panel("timeseries", route="/orders"))["B"]).values())) < 0.99 * expected:
        if time.monotonic() - took > 150:
            raise RuntimeError(f"the chart shows {whole:.1f} s of requests, but they took {expected:.1f} s")
        time.sleep(2)
    took = time.monotonic() - took
    if whole > 1.1 * expected:
        raise RuntimeError(f"the chart counts requests twice: {whole:.1f} s, but they took {expected:.1f} s")
    steps = lines_of(chart["A"])
    if set(steps) != {name for name, _, _ in STEPS[1:]}:
        raise RuntimeError(f"the chart of the steps would show {steps}")
    for name, _, milliseconds in STEPS[1:]:
        if abs(steps[name] / whole / (milliseconds / STEPS[0][2]) - 1) > 0.1:
            raise RuntimeError(f"the chart gives {name} {steps[name]:.1f} s of {whole:.1f} s, but it takes {milliseconds} of {STEPS[0][2]} ms")
    if any(panel("timeseries", route="/products").values()):
        raise RuntimeError("the chart shows the steps of another route")
    return [f"the dashboard's chart: {len(steps)} steps, {whole:.1f} s of requests ({expected:.1f} s were sent), complete {took:.0f} s after the first look"]


# --- The run ---------------------------------------------------------------------------------


def run(*command: str, cwd: Path | None = None) -> str:
    done = subprocess.run(command, cwd=cwd, capture_output=True, text=True, check=False)
    if done.returncode:
        raise RuntimeError(f"{' '.join(command[:4])} ... ended with {done.returncode}: {done.stderr[-1500:]}")
    return done.stdout.strip()


def wait_for(what: str, true: Callable[[], bool], seconds: float) -> float:
    """Seconds until it was true."""
    start = time.monotonic()
    while not true():
        if time.monotonic() - start > seconds:
            raise RuntimeError(f"not within {seconds:.0f} s: {what}")
        time.sleep(0.5)
    return time.monotonic() - start


def answers(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=3) as answer:
            return answer.status == 200
    except NOT_YET:
        return False


def listening() -> set[str]:
    """The addresses on which this machine accepts connections."""
    return {line.split()[3] for line in run("ss", "-ltnH").splitlines()}


def beyond_this_machine(addresses: set[str]) -> set[str]:
    return {address.rsplit(":", 1)[1] for address in addresses if not address.startswith(("127.", "[::1]:"))}


def container() -> str:
    labels = {"project": PROJECT, "service": "tempo"}
    return run("docker", "ps", "--all", "--quiet", *(f"--filter=label=com.docker.compose.{name}={value}" for name, value in labels.items()))


def state(name: str) -> dict:
    return json.loads(run("docker", "inspect", name))[0]


def megabytes(size: str) -> float:
    number, unit = re.fullmatch(r"([\d.]+)([KMG]?i?B)", size).groups()
    return float(number) * {"B": 1 / 1024**2, "KiB": 1 / 1024, "MiB": 1, "GiB": 1024}[unit]


class Memory(threading.Thread):
    """Notes the most memory Tempo has used (without the disk cache, which it gives back)."""

    def __init__(self, name: str) -> None:
        super().__init__(daemon=True)
        self.name_of_container, self.most, self.done = name, 0.0, threading.Event()

    def run(self) -> None:
        while not self.done.is_set():
            used = run("docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", self.name_of_container).split(" / ")[0]
            self.most = max(self.most, megabytes(used))


def store(volume: str) -> str:
    """Where Tempo keeps the finished blocks. (For 20 minutes it has a copy of each in "live-store" as well, for quick answers.)"""
    return run("docker", "volume", "inspect", "--format", "{{.Mountpoint}}", volume) + "/blocks"


def blocks(folder: str) -> int:
    """How many blocks lie there, also those that are only marked as old. Tempo may delete some while find is looking."""
    return len(run("sudo", "find", folder, "-ignore_readdir_race", "-name", "meta*.json").splitlines())


class Leaving(threading.Thread):
    """Watches the second Tempo's disk: when its first finished block appears, and when none is left. Seconds from now."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.start_time = time.monotonic()
        self.came: float | None = None
        self.left: float | None = None

    def run(self) -> None:
        folder = store(SHORT_LIVED)
        while self.left is None:
            there = blocks(folder) > 0
            if there and self.came is None:
                self.came = time.monotonic() - self.start_time
            if self.came is not None and not there:
                self.left = time.monotonic() - self.start_time
            time.sleep(1)


def start(folder: Path) -> tuple[str, list[str]]:
    """Both Tempos. Returns this machine's own address, over which another server would come, and what to report."""
    before = listening()
    project = folder / "project"
    run("docker", "compose", "--project-name", PROJECT, "config", "--quiet", cwd=project)
    run("docker", "compose", "--project-name", PROJECT, "pull", "--quiet", cwd=project)
    run("docker", "compose", "--project-name", PROJECT, "up", "--detach", "--force-recreate", "--remove-orphans", cwd=project)
    run("docker", "run", "-d", "--name", SHORT_LIVED, "-p", f"{SHORT_LIVED_TRACES}:4318", "-v", f"{SHORT_LIVED}:/var/tempo",
        "-v", f"{folder}/short-lived.yaml:/etc/tempo.yaml:ro", "--read-only", images()["tempo"], "-config.file=/etc/tempo.yaml")  # fmt: skip
    ready = wait_for("Tempo is ready", lambda: answers(f"{TEMPO}/ready"), 90)
    wait_for("Grafana is ready", lambda: answers(f"{GRAFANA}/api/health"), 90)

    opened = beyond_this_machine(listening() - before)
    if opened != {"9090", "4318"}:
        raise RuntimeError(f"open beyond this machine: {sorted(opened)}; only Prometheus (9090) and the traces (4318) may be")
    return run("hostname", "-I").split()[0], [f"ready after {ready:.0f} s; open beyond this machine: 4318 (traces) and 9090 (Prometheus) only"]


def load(address: str) -> tuple[int, list[str]]:
    """More traces than the shop will send, at the heaviest load test, while the memory is watched. Returns how many, and what to report."""
    memory, sent, size = Memory(container()), [], 0
    memory.start()
    end = time.monotonic() + LOAD_SECONDS
    while time.monotonic() < end:
        second = time.monotonic()
        ids = [new_id() for _ in range(LOAD_RATE)]
        size += send(ids, address)
        sent += ids
        time.sleep(max(0.0, 1 - (time.monotonic() - second)))
    ended = wait_until_complete(sent[-1])
    answered = table_answers() if ended else []
    memory.done.set()
    memory.join()

    lost = [trace for trace in (sent[0], sent[len(sent) // 2], sent[-1]) if not wait_until_complete(trace)]
    now = state(container())
    limit = now["HostConfig"]["Memory"] / 1024**2
    if now["State"]["OOMKilled"] or now["RestartCount"]:
        raise RuntimeError(f"Tempo was stopped at its memory limit of {limit:.0f} MB")
    if not memory.most:
        raise RuntimeError("Tempo's memory was not measured")
    if lost:
        raise RuntimeError(f"traces sent under load are missing: {lost}")
    kilobytes = size / len(sent) / 1024
    return len(sent), [f"{len(sent)} traces of {len(STEPS)} steps in {LOAD_SECONDS} s ({kilobytes:.1f} KB each as sent): "
                       f"at most {memory.most:.0f} MB of memory, limit {limit:.0f} MB", *answered]  # fmt: skip


def wait_until_complete(trace: str, seconds: float = 20) -> bool:
    try:
        wait_for("the trace", lambda: complete(trace), seconds)
    except RuntimeError:
        return False
    return True


def stops(address: str, traces: list[str]) -> list[str]:
    """The evening stop, which gives a container 10 seconds, and a crash. Neither may take a trace that is a few seconds old."""
    lines = []
    for how in ("stop", "kill"):
        traces.append(new_id())
        send([traces[-1]], address)
        time.sleep(15)
        took = time.monotonic()
        run("docker", how, container())
        took = time.monotonic() - took
        run("docker", "start", container())
        ready = wait_for("Tempo is ready again", lambda: answers(f"{TEMPO}/ready"), 90)
        missing = [number for number, trace in enumerate(traces) if not wait_until_complete(trace)]
        if missing:
            raise RuntimeError(f"after docker {how}, {len(missing)} of {len(traces)} traces are gone: {missing}")
        lines.append(f"docker {how}: over after {took:.1f} s, ready {ready:.0f} s after the start, all {len(traces)} earlier traces still there")
    return lines


def report(lines: list[str]) -> None:
    """At once: when a later step fails, the figures up to there are in the log."""
    for line in lines:
        print(f"- {line}", flush=True)


def main() -> int:
    print("### Traces\n")
    folder = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "traces"
    folder.mkdir()
    write_files(folder)
    address, lines = start(folder)
    report(lines)
    receiver = f"{address}:4318"

    first = new_id()
    send([new_id() for _ in range(5)], SHORT_LIVED_TRACES)
    leaving = Leaving()
    leaving.start()
    send([first], receiver)
    seconds = wait_for("the first trace can be read through Grafana", lambda: complete(first), 30)
    steps = shown_by_grafana(first)
    if steps != sorted(name for name, _, _ in STEPS):
        raise RuntimeError(f"a panel would show these steps: {steps}")
    report([f"a trace sent over the network is found by its ID through Grafana after {seconds:.1f} s, with all {len(steps)} steps"])

    sent, lines = load(receiver)
    report(lines)
    others = [first]
    report(stops(receiver, others))  # sends two more, and the chart needs a minute anyway
    report(chart_answers(sent + len(others)))

    kept = store(f"{PROJECT}_tempo-data")
    wait_for("finished blocks on the disk", lambda: blocks(kept) > 0, 90)
    size = int(run("sudo", "du", "-sk", kept).split()[0])
    report([f"on the disk: {size / 1024:.1f} MB for {LOAD_SECONDS * LOAD_RATE} traces, {blocks(kept)} blocks"])

    wait_for("traces older than 20 s have left the second Tempo's disk", lambda: leaving.left is not None, 120)
    report([f"kept for 20 s instead of a week: on the disk after {leaving.came:.0f} s, deleted after {leaving.left:.0f} s"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
