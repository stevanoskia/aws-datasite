"""The script that tries out the trace store in the pipeline (scripts/ci_test_traces.py), here without Docker.

What would hurt: a live test that stays green while traces are lost, are never deleted or lie open to other servers, or one that tests
other settings than the servers get. So a stand-in for Docker, Tempo and Grafana goes wrong in each of these ways.
"""

import io
import json
import re
import sys
import threading
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_test_traces as live  # noqa: E402

OBS = ROOT / "terraform/modules/observability/files/obs"
TEMPO = (OBS / "tempo.yaml").read_text(encoding="utf-8")
ALL_STEPS = sorted(name for name, _, _ in live.STEPS)


# --- The files -------------------------------------------------------------------------------


def test_the_containers_start_with_the_server_s_files(tmp_path):
    live.write_files(tmp_path)
    compose = (tmp_path / "project/compose.yaml").read_text()
    original = (OBS / "compose.yaml").read_text(encoding="utf-8")
    assert f"    image: {live.images()['tempo']}\n" in compose and '      - "4318:4318"\n' in compose
    assert compose.count("mem_limit:") == original.count("mem_limit:") and "awslogs" not in compose.split("\nservices:\n")[1]
    # Only what Docker Compose itself fills in from .env is left
    left = set(re.findall(r"\$\{([A-Za-z_.]+)", compose))
    assert left == {"ALERTS_TOPIC_ARN", "HEARTBEAT_TOPIC_ARN"} == set(re.findall(r"^(\w+)=arn:", (tmp_path / "project/.env").read_text(), re.MULTILINE))
    assert (tmp_path / "project/tempo.yaml").read_text() == TEMPO
    sources = (tmp_path / "project/grafana/provisioning/datasources/files.yaml").read_text()
    assert "${" not in sources and "url: http://127.0.0.1:3200\n" in sources
    # Every file that a container gets from the project's folder or from the login's is there: Docker would make a folder of a missing one
    for path in re.findall(r"^      - (\.?/\S+?):/\S+$", compose, re.MULTILINE):
        assert (tmp_path / "project" / path).exists(), path
    logins = re.findall(rf"^      - {re.escape((tmp_path / 'login').as_posix())}/(\S+?):/\S+$", compose, re.MULTILINE)
    assert len(logins) >= 3 and all((tmp_path / "login" / name).is_file() for name in logins)


def test_the_second_tempo_differs_in_its_times_only():
    short = live.short_lived(TEMPO)
    added = [line.strip() for line in short.splitlines() if line not in TEMPO.splitlines()]
    assert added == ["blocklist_poll: 5s", "retention:", "interval: 10s", "block_retention: 20s", "compacted_block_retention: 10s",
                     "block_retention: 20s", "compacted_block_retention: 10s"]  # fmt: skip
    assert "168h" not in short
    for name in ("backend_scheduler", "backend_worker"):  # next to each other, or Tempo refuses the file
        block = re.search(rf"^{name}:\n((?:  .*\n)+)", short, re.MULTILINE).group(1)
        assert re.search(r"^( +)block_retention: 20s\n\1compacted_block_retention: 10s\n", block, re.MULTILINE)


def test_settings_that_the_script_no_longer_knows_stop_it():
    with pytest.raises(ValueError, match="no longer fit together"):
        live.short_lived(TEMPO.replace("168h", "240h"))
    with pytest.raises(ValueError, match="logging"):
        live.output_stays_here("services:\n  tempo:\n    image: x\n")


def test_a_trace_has_the_request_s_id_and_every_step_below_the_first():
    trace = live.new_id()
    assert re.fullmatch(r"[0-9a-f]{32}", trace)
    spans = json.loads(live.payload([trace]))["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert sorted(span["name"] for span in spans) == ALL_STEPS and {span["traceId"] for span in spans} == {trace}
    assert spans[0]["parentSpanId"] == "" and {span["parentSpanId"] for span in spans[1:]} == {spans[0]["spanId"]}
    assert all(int(span["startTimeUnixNano"]) < int(span["endTimeUnixNano"]) for span in spans)


# --- The run, with a stand-in for everything outside ------------------------------------------


class World:
    """Docker, Tempo and Grafana as the script sees them. `wrong` names what goes wrong."""

    def __init__(self, wrong: str = "") -> None:
        self.wrong, self.now, self.looks = wrong, 0.0, 0
        self.traces: list[str] = []
        self.times: list[float] = []  # when each of them was sent
        self.started = False

    def sleep(self, seconds: float) -> None:
        """Only the script's main thread moves the clock: its two watchers just take turns with it."""
        if threading.current_thread() is threading.main_thread():
            self.now += seconds
        threading.Event().wait(0.0002)

    def send(self, ids: list[str], address: str) -> int:
        assert address in ("10.1.0.4:4318", live.SHORT_LIVED_TRACES)  # over the network, as from the app server
        if address != live.SHORT_LIVED_TRACES:
            self.traces += ids
            self.times += [self.now] * len(ids)
        return len(live.payload(ids))

    def frames(self, question: dict) -> list[dict]:
        """Grafana's answer to one question of the dashboard: its tables, each as column -> values."""
        text = question["query"]
        assert "$" not in text and question["datasource"]["uid"] == "tempo"
        if question["queryType"] == "traceId":
            names = ALL_STEPS[1:] if self.wrong == "a step is missing in the panel" else ALL_STEPS
            return [{"traceID": ["x"] * len(names), "operationName": names}] if text in self.traces else []
        if "tableType" in question:
            limit, route = int(re.search(r"duration >= (\d+)ms", text).group(1)), re.search(r'route =~ "([^"]+)"', text).group(1)
            fits = limit <= 42 or self.wrong == "the table ignores the limit", re.fullmatch(route, "/orders") or self.wrong == "the table ignores the route"
            rows = question["limit"] if all(fits) else 0
            trace = "0" * 32 if self.wrong == "a row leads nowhere" else self.traces[-1]
            columns = {"traceIdHidden": trace, "traceName": "POST /orders", "time": 1, "http.response.status_code": 201, "duration": 42e6}
            if self.wrong == "the table has no status":
                del columns["http.response.status_code"]
            return [{name: [value] * rows for name, value in columns.items()}]
        if "/orders" not in text and self.wrong != "the chart ignores the route":
            return []
        full_minute = (self.now - 30) // 60 * 60  # what is newer isn't in a chart yet
        requests = sum(sent <= full_minute for sent in self.times) / 1000 * (2 if self.wrong == "the chart counts requests twice" else 1)
        if not requests or self.wrong == "the chart stays empty":
            return []
        if " by (name) " not in text:
            return [{"time": [1, 2], "sum_over_time": [None, 42 * requests]}]
        seconds = {name: took * requests for name, _, took in live.STEPS[1:]}
        if self.wrong == "the chart misses a step":
            del seconds["commit"]
        if self.wrong == "the chart counts a step twice":
            seconds["commit"] *= 2
        return [{"time": [1, 2], name: [None, value]} for name, value in seconds.items()]

    def ask(self, url: str, body: dict | None = None) -> dict:
        if body is not None:
            by_id = body["queries"][0]["queryType"] == "traceId"
            assert (body["from"], body["to"]) == (("0", "0") if by_id else ("now-1h", "now"))
            if self.wrong == "Tempo refuses a question" and len(body["queries"]) == 2:
                raise urllib.error.HTTPError(url, 400, "Bad Request", None, io.BytesIO(b"parse error at line 1"))
            return {"results": {question["refId"]: {"frames": [
                {"schema": {"fields": [{"name": name} for name in table]}, "data": {"values": list(table.values())}} for table in self.frames(question)
            ]} for question in body["queries"]}}  # fmt: skip
        if url.rsplit("/", 1)[1] not in self.traces:
            raise urllib.error.URLError("404")  # what Tempo's "not found" is a kind of
        return {"trace": {"resourceSpans": [{"scopeSpans": [{"spans": [{"name": name} for name in ALL_STEPS]}]}]}}

    def run(self, *command: str, cwd: Path | None = None) -> str:  # noqa: ARG002 (as the real one)
        text = " ".join(command)
        if text.startswith("ss "):
            lines = ["LISTEN 0 4096 0.0.0.0:22 0.0.0.0:*"]
            if self.started:
                query = "0.0.0.0" if self.wrong == "questions are open to other servers" else "127.0.0.1"
                lines += [f"LISTEN 0 4096 {address} 0.0.0.0:*" for address in ("0.0.0.0:9090", "[::]:4318", "127.0.0.1:3000", f"{query}:3200")]
            return "\n".join(lines)
        if " up --detach" in text:
            self.started = True
        if text.startswith("hostname"):
            return "10.1.0.4 172.17.0.1"
        if text.startswith("docker ps"):
            assert "--filter=label=com.docker.compose.service=tempo" in command
            return "abc123"
        if text.startswith("docker stats"):
            self.sleep(1)
            return "0B / 0B" if self.wrong == "the memory isn't measured" else "120.5MiB / 300MiB"
        if text.startswith("docker inspect"):
            killed = self.wrong == "stopped at its memory limit"
            return json.dumps([{"State": {"OOMKilled": killed}, "RestartCount": 0, "HostConfig": {"Memory": 300 * 1024**2}}])
        if text in ("docker stop abc123", "docker kill abc123") and self.wrong == f"{command[1]} loses the newest trace":
            self.traces.pop()
        if text.startswith("docker volume inspect"):
            return "/volumes/" + command[-1]
        if "find" in command:
            return self.blocks(command[2])
        if "du" in command:
            return "2048\t/volumes/x"
        return ""

    def blocks(self, folder: str) -> str:
        if not folder.endswith("/blocks"):  # the whole volume: Tempo's second copy is in it for 20 minutes, whatever is deleted
            return "/v/live-store/traces/blocks/c/meta.json"
        if "_tempo-data" in folder:
            return "" if self.wrong == "nothing reaches the disk" else "/v/blocks/a/meta.json\n/v/blocks/b/meta.json"
        self.looks += 1
        if self.wrong == "never written, so never deleted" or self.looks < 4:
            return ""
        return "/v/blocks/c/meta.compacted.json" if self.looks < 8 or self.wrong == "old traces stay" else ""


@pytest.fixture
def outside(monkeypatch, tmp_path):
    def with_(wrong: str = "") -> World:
        world = World(wrong)
        monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
        for name in ("run", "ask", "send"):
            monkeypatch.setattr(live, name, getattr(world, name))
        monkeypatch.setattr(live, "answers", lambda url: world.started)  # noqa: ARG005
        monkeypatch.setattr(live.time, "sleep", world.sleep)
        monkeypatch.setattr(live.time, "monotonic", lambda: world.now)
        return world

    yield with_
    for thread in threading.enumerate():  # what still runs after a failure must not reach the real Docker
        if isinstance(thread, live.Memory):
            thread.done.set()
        elif isinstance(thread, live.Leaving):
            thread.left = 1.0
        else:
            continue
        thread.join(timeout=10)


def test_a_run_without_a_fault_reports_its_figures(outside, capsys):
    world = outside()
    assert live.main() == 0
    report = capsys.readouterr().out
    assert len(world.traces) == 3 + live.LOAD_SECONDS * live.LOAD_RATE and "at most 120 MB of memory, limit 300 MB" in report
    assert "table of slow requests: 50 rows" in report and "chart: 8 steps, 126.1 s of requests (126.1 s were sent)" in report
    assert "docker stop: " in report and "docker kill: " in report and "all 3 earlier traces still there" in report


def test_the_watcher_of_the_disk_needs_no_moving_clock(outside, monkeypatch):
    """All its looks can come before the clock of these tests moves for the first time: "after 0 s" is not "never"."""
    world, looks = outside(), []

    def look_again(seconds: float) -> None:  # noqa: ARG001
        looks.append(world.now)
        assert len(looks) < 20, "it never saw the block come and go"

    monkeypatch.setattr(live.time, "sleep", look_again)
    watcher = live.Leaving()
    watcher.run()
    assert (watcher.came, watcher.left) == (0.0, 0.0)


@pytest.mark.parametrize(
    ("wrong", "reason"),
    [
        ("questions are open to other servers", "open beyond this machine: \\['3200', '4318', '9090'\\]"),
        ("a step is missing in the panel", "a panel would show these steps"),
        ("stopped at its memory limit", "stopped at its memory limit of 300 MB"),
        ("the memory isn't measured", "memory was not measured"),
        ("Tempo refuses a question", "Time spent per minute.*: parse error at line 1"),
        ("the table has no status", "the table of slow requests would show"),
        ("the table ignores the limit", "shows other requests than chosen: .*100ms"),
        ("the table ignores the route", "shows other requests than chosen: .*/products"),
        ("a row leads nowhere", "would open no request"),
        ("the chart stays empty", "the chart shows 0.0 s of requests, but they took 126.1 s"),
        ("the chart counts requests twice", "counts requests twice: 252.2 s, but they took 126.1 s"),
        ("the chart misses a step", "the chart of the steps would show"),
        ("the chart counts a step twice", "gives commit 30.0 s of 126.1 s, but it takes 5 of 42 ms"),
        ("the chart ignores the route", "the steps of another route"),
        ("stop loses the newest trace", "after docker stop, 1 of 2 traces are gone"),
        ("kill loses the newest trace", "after docker kill, 1 of 3 traces are gone"),
        ("nothing reaches the disk", "finished blocks on the disk"),
        ("old traces stay", "have left the second Tempo's disk"),
        ("never written, so never deleted", "have left the second Tempo's disk"),
    ],
)
def test_a_fault_fails_the_run(outside, wrong, reason, capsys):
    outside(wrong)
    with pytest.raises(RuntimeError, match=reason):
        live.main()
    if wrong == "old traces stay":  # what was measured before the failure is in the log all the same
        assert "limit 300 MB" in capsys.readouterr().out


def test_the_shop_s_own_code_sends_and_what_tempo_refuses_is_an_error(monkeypatch):
    """What counts as refused is tested with the app (app/tests/unit/test_traces.py)."""
    sent = []
    monkeypatch.setattr(live.shop, "send", lambda address, body: sent.append((address, body)))
    trace = live.new_id()
    size = live.send([trace], "10.1.0.4:4318")
    ((address, body),) = sent
    assert address == "10.1.0.4:4318" and size == len(body) and trace.encode() in body

    def refuse(address: str, body: bytes) -> None:  # noqa: ARG001
        raise live.shop.Refused("status 429")

    monkeypatch.setattr(live.shop, "send", refuse)
    with pytest.raises(live.shop.Refused):
        live.send([trace], "10.1.0.4:4318")


def test_the_workflow_runs_when_a_file_changes_that_it_tests():
    workflow = (ROOT / ".github/workflows/traces.yml").read_text(encoding="utf-8")
    for file in ("files/obs/tempo.yaml", "files/obs/compose.yaml", "files/obs/grafana/datasources.yaml", "files/obs/grafana/request.json", "variables.tf"):
        assert f'"terraform/modules/observability/{file}"' in workflow
        assert (ROOT / "terraform/modules/observability" / file).is_file()
    assert '"app/shop/traces.py"' in workflow and Path(live.shop.__file__) == ROOT / "app/shop/traces.py"  # it sends with the shop's code
    assert "runs-on: ubuntu-24.04-arm" in workflow  # the servers' processor: the memory is measured
