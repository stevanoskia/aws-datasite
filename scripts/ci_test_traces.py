"""Starts the monitoring server's containers as on the server, sends traces to Tempo and reads them back (pipeline only: it needs Docker).

    python scripts/ci_test_traces.py        (workflow "traces"; prints a summary for the run's page)

The files of terraform/modules/observability are filled in as Terraform does it and started as scripts/install.sh does it: the same images,
memory limits, rights and volumes. Only the containers' output stays on the runner, which has no AWS access.

What it proves: Tempo accepts its settings and starts without any rights; it takes traces from another machine on one port and answers
questions on this machine only; Grafana finds a trace by a request's ID; more traffic than the shop gets stays inside the memory limit; the
traces are still there after the evening stop, and after a crash; and old traces really leave the disk. For the last one a second Tempo
runs with the same settings and shorter times (short_lived()).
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

from ci_test_alerts import MODULE, images

OBS = MODULE / "files/obs"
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

# A request as the shop will describe it: its steps, with the time from its start to theirs and how long they took, in milliseconds
STEPS = [
    ("GET /orders/{id}", 0, 42), ("wait for a connection", 1, 3), ("order_detail", 5, 9), ("order_items", 15, 8),
    ("order_payments", 24, 5), ("order_customer", 30, 4), ("commit", 35, 1), ("make the answer", 37, 4),
]  # fmt: skip


def new_id() -> str:
    return uuid.uuid4().hex  # as the shop makes its request IDs


def payload(ids: list[str]) -> bytes:
    """The traces in the format of OpenTelemetry (OTLP over HTTP, as JSON)."""
    now, spans = time.time_ns(), []
    for trace in ids:
        root = uuid.uuid4().hex[:16]
        for number, (name, after, took) in enumerate(STEPS):
            start = now - 60_000_000 + after * 1_000_000
            spans.append({"traceId": trace, "spanId": uuid.uuid4().hex[:16] if number else root, "parentSpanId": root if number else "",
                          "name": name, "kind": 1 if number else 2, "startTimeUnixNano": str(start), "endTimeUnixNano": str(start + took * 1_000_000),
                          "attributes": [{"key": "step", "value": {"intValue": str(number)}}, {"key": "result", "value": {"stringValue": "ok"}}]})  # fmt: skip
    resource = {"attributes": [{"key": "service.name", "value": {"stringValue": "shop"}}]}
    return json.dumps({"resourceSpans": [{"resource": resource, "scopeSpans": [{"scope": {"name": "test"}, "spans": spans}]}]}).encode()


def send(ids: list[str], address: str) -> int:
    """Sends the traces and returns the size of the message. Anything but a full acceptance is an error."""
    body = payload(ids)
    request = urllib.request.Request(f"http://{address}/v1/traces", data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as answer:
        refused = json.loads(answer.read() or b"{}").get("partialSuccess") or {}
    if refused:
        raise RuntimeError(f"Tempo did not take everything: {refused}")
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


def shown_by_grafana(trace: str) -> list[str]:
    """The steps as a panel gets them: Grafana's own question to its data source."""
    query = {"refId": "A", "datasource": {"type": "tempo", "uid": "tempo"}, "queryType": "traceId", "query": trace}
    result = ask(f"{GRAFANA}/api/ds/query", {"queries": [query], "from": "now-1h", "to": "now"})["results"]["A"]
    steps = []
    for frame in result.get("frames", []):
        names = [field["name"] for field in frame["schema"]["fields"]]
        if "operationName" in names:
            steps += frame["data"]["values"][names.index("operationName")]
    return sorted(steps)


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
        self.start_time, self.came, self.left = time.monotonic(), 0.0, 0.0

    def run(self) -> None:
        folder = store(SHORT_LIVED)
        while not self.left:
            there = blocks(folder) > 0
            if there and not self.came:
                self.came = time.monotonic() - self.start_time
            if self.came and not there:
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


def load(address: str) -> list[str]:
    """More traces than the shop will send, at the heaviest load test, while the memory is watched."""
    memory, sent, size = Memory(container()), [], 0
    memory.start()
    end = time.monotonic() + LOAD_SECONDS
    while time.monotonic() < end:
        second = time.monotonic()
        ids = [new_id() for _ in range(LOAD_RATE)]
        size += send(ids, address)
        sent += ids
        time.sleep(max(0.0, 1 - (time.monotonic() - second)))
    found = ask(f"{GRAFANA}/api/datasources/proxy/uid/tempo/api/search?limit=20&q=%7Bname%3D%22order_detail%22%7D").get("traces", [])
    memory.done.set()
    memory.join()

    lost = [trace for trace in (sent[0], sent[len(sent) // 2], sent[-1]) if not wait_until_complete(trace)]
    now = state(container())
    limit = now["HostConfig"]["Memory"] / 1024**2
    if now["State"]["OOMKilled"] or now["RestartCount"]:
        raise RuntimeError(f"Tempo was stopped at its memory limit of {limit:.0f} MB")
    if not memory.most:
        raise RuntimeError("Tempo's memory was not measured")
    if lost or not found:
        raise RuntimeError(f"traces sent under load are missing: {lost}, found by a search: {len(found)}")
    kilobytes = size / len(sent) / 1024
    return [f"{len(sent)} traces of {len(STEPS)} steps in {LOAD_SECONDS} s ({kilobytes:.1f} KB each as sent): "
            f"at most {memory.most:.0f} MB of memory, limit {limit:.0f} MB"]  # fmt: skip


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

    report(load(receiver))
    report(stops(receiver, [first]))

    kept = store(f"{PROJECT}_tempo-data")
    wait_for("finished blocks on the disk", lambda: blocks(kept) > 0, 90)
    size = int(run("sudo", "du", "-sk", kept).split()[0])
    report([f"on the disk: {size / 1024:.1f} MB for {LOAD_SECONDS * LOAD_RATE} traces, {blocks(kept)} blocks"])

    wait_for("traces older than 20 s have left the second Tempo's disk", lambda: leaving.left > 0, 120)
    report([f"kept for 20 s instead of a week: on the disk after {leaving.came:.0f} s, deleted after {leaving.left:.0f} s"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
