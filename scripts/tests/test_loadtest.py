"""The load test: the pipeline's checks (scripts/loadtest_result.py), the server's script run as SSM would run it with
stand-ins for docker, curl, flock and date (terraform/modules/observability/scripts/loadtest.sh), and the workflow's messages."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from test_deploy_scripts import shell_path
from test_deploy_workflow import GITHUB_SHELL, step
from test_infra_workflow import BASH

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import loadtest_result  # noqa: E402

MODULE = ROOT / "terraform/modules/observability"
VERSION = "a" * 40
SECRET = "db.private.example-10.30.20.5"  # stands for anything the server must not show

FIGURES = {
    "v": 1, "profile": "read-heavy", "endpoint": "all", "seed": 1, "rate": 5, "duration_s": 600, "requests": 3000, "rps": 5.0, "failed": 0.001,
    "dropped": 0, "vus_max": 10, "ms": [12.5, 8.1, 30.2, 45.1, 120.3, 900.0],
    "endpoints": [["customer", 300, 0, 2.1, 4.0, 5.0, 9.0], ["order_history", 450, 0.01, 800.2, 1200, 1500, None]],
}  # fmt: skip
RESULT = {**FIGURES, "version": VERSION, "warmup_s": 60, "k6_exit": 0, "rows": {"orders": 5000000, "customers": 500000}}


# --- Inputs --------------------------------------------------------------------------------

INPUT = {"PROFILE": "read-heavy", "ENDPOINT": "all", "RATE": "", "PEAK": "", "DURATION": "10m", "WARMUP": "1m", "SEED": "1"}


def test_the_inputs_become_the_documents_parameters():
    values, total = loadtest_result.parameters({**INPUT, "RATE": "7.5", "SEED": "42"})
    expected = {"Profile": "read-heavy", "Endpoint": "all", "Rate": "7.5", "Duration": "10m", "Warmup": "1m", "Seed": "42"}
    assert values == {name: [value] for name, value in expected.items()}
    assert total == 660


def test_one_endpoint_can_be_tested_alone():
    assert loadtest_result.parameters({**INPUT, "ENDPOINT": "order_history"})[0]["Endpoint"] == ["order_history"]


def test_the_buttons_lists_are_the_profiles_and_endpoints():
    workflow = (ROOT / ".github/workflows/loadtest.yml").read_text(encoding="utf-8")
    known = json.loads((ROOT / "loadgen/profiles.json").read_text(encoding="utf-8"))

    def options(name: str) -> list[str]:
        field = re.search(rf"^      {name}:\n(.*?)(?=^      \w|^\S)", workflow, re.MULTILINE | re.DOTALL).group(1)
        return re.findall(r"[\w-]+", re.search(r"options: \[(.*?)\]", field, re.DOTALL).group(1))

    assert sorted(options("profile")) == sorted(set(known["profiles"]) - {"background"})
    assert options("endpoint")[0] == "all" and sorted(options("endpoint")[1:]) == sorted(known["endpoints"])


@pytest.mark.parametrize(
    "change",
    [
        {"PROFILE": "background"},  # the always-on traffic is not a test
        {"PROFILE": "read-heavy; reboot"},
        {"ENDPOINT": "orders"},  # not one of profiles.json
        {"ENDPOINT": "all -e X=1"},
        {"ENDPOINT": ""},
        {"RATE": "0"},
        {"RATE": "51"},
        {"RATE": "5 -e X=1"},
        {"PEAK": "3"},  # only for spike
        {"DURATION": "51m"},
        {"DURATION": "45m", "WARMUP": "6m"},  # 51 minutes together: the AWS session would end first
        {"DURATION": "5s"},
        {"DURATION": "10"},
        {"WARMUP": "-1m"},
        {"SEED": "1e3"},
        {"SEED": "$(reboot)"},
    ],
)
def test_wrong_inputs_are_refused_before_anything_is_sent(change):
    with pytest.raises(loadtest_result.Refused):
        loadtest_result.parameters({**INPUT, **change})


def test_peak_is_accepted_for_the_spike():
    assert loadtest_result.parameters({**INPUT, "PROFILE": "spike", "PEAK": "4"})[0]["Peak"] == ["4"]


def test_the_checks_are_the_documents_patterns():
    document = (MODULE / "main.tf").read_text(encoding="utf-8")
    patterns = dict(re.findall(r'^\s+(\w+)\s+= \{ type = "String".*allowedPattern = "([^"]+)" \}', document, re.MULTILINE))
    assert patterns == loadtest_result.PATTERNS


# --- The server's answer -------------------------------------------------------------------


def answer(result: dict, before: str = "") -> str:
    return before + "RESULT " + json.dumps(result) + "\n"


def test_a_valid_answer_is_shown_as_a_table():
    table = loadtest_result.table(loadtest_result.read(answer(RESULT)))
    assert "read-heavy, seed 1, 5/s for 600 s (warm-up 60 s), app aaaaaaa" in table
    assert "| order_history | 450 | 1.00% | 800.2 | 1,200.0 | 1,500.0 | – |" in table
    assert "orders 5,000,000" in table
    assert "only" not in table


def test_a_run_of_one_endpoint_says_so_in_its_title():
    table = loadtest_result.table(loadtest_result.read(answer({**RESULT, "endpoint": "order_history"})))
    assert "### Load test: read-heavy, only order_history, seed 1" in table


def test_every_endpoint_may_have_figures():
    # Alone, an endpoint can run that is in no profile's mix
    for endpoint in json.loads((ROOT / "loadgen/profiles.json").read_text(encoding="utf-8"))["endpoints"]:
        loadtest_result.read(answer({**RESULT, "endpoint": endpoint, "endpoints": [[endpoint, 9, 0, 1, 1, 1, 1]]}))


@pytest.mark.parametrize(
    "change",
    [
        {"note": SECRET},
        {"profile": SECRET},
        {"endpoint": SECRET},
        {"endpoint": None},
        {"version": SECRET},
        {"requests": "3000"},
        {"requests": True},
        {"failed": 2},
        {"rps": float("nan")},
        {"seed": -1},
        {"ms": [1, 2, 3]},
        {"endpoints": [[SECRET, 1, 0, 1, 1, 1, 1]]},
        {"endpoints": [["customer", 1, 0, 1, 1, 1, SECRET]]},
        {"rows": {SECRET: 1}},
        {"rows": {"orders": SECRET}},
    ],
)
def test_any_other_answer_is_refused_and_not_shown(tmp_path, capsys, change):
    result = {**RESULT, **change}
    (tmp_path / "output").write_text(answer(result), encoding="utf-8")
    assert loadtest_result.main(["", "show", str(tmp_path / "output")]) == 1
    shown = capsys.readouterr()
    assert SECRET not in shown.out + shown.err and "not a valid result" in shown.out


def test_a_missing_field_is_refused():
    result = dict(RESULT)
    del result["rows"]
    with pytest.raises(loadtest_result.Refused):
        loadtest_result.read(answer(result))


def test_exactly_one_result_line_is_read():
    with pytest.raises(loadtest_result.Refused):
        loadtest_result.read(answer(RESULT) + answer(RESULT))
    with pytest.raises(loadtest_result.Refused):
        loadtest_result.read(f"error at {SECRET}\n")


# --- The server's script -------------------------------------------------------------------

# docker as the script uses it: compose for the background traffic, exec for the row estimates, run for k6
DOCKER = r"""
echo "$*" >> "$FAKE/docker.log"
case "$1 $2" in
  "compose --project-name")
    case "$*" in
      *" ps "*) echo alloy; [ -e "$FAKE/traffic_running" ] && echo traffic; exit 0 ;;
      *" stop traffic"*) rm -f "$FAKE/traffic_running"; echo stopped >> "$FAKE/traffic"; exit 0 ;;
      *" start traffic"*) touch "$FAKE/traffic_running"; echo started >> "$FAKE/traffic"; exit 0 ;;
    esac ;;
  "exec -i") cat > /dev/null; echo '{"orders": 5000000}'; exit 0 ;;
  "rm -f") exit 0 ;;
esac
if [ "$1" = run ]; then
  out=""
  for argument in "$@"; do case "$argument" in *:/out) out="${argument%:/out}" ;; esac; done
  case "$*" in
    *SUMMARY_FILE=/out/figures.json*)
      echo measured >> "$FAKE/k6"
      if [ ! -e "$FAKE/k6_no_figures" ]; then cp "$FAKE/figures.json" "$out/figures.json"; fi
      echo "k6 says something about $SECRET"  # k6's own line: must not reach standard output of the script
      exit "$(cat "$FAKE/k6_code")" ;;
    *) echo warmup >> "$FAKE/k6"; exit 0 ;;
  esac
fi
exit 99
"""
CURL = r"""[ -e "$FAKE/unhealthy" ] && exit 7; echo "{\"status\":\"ok\",\"version\":\"$VERSION\"}" """
DATE = r"""case "$*" in *-d*) cat "$FAKE/stop" ;; *) cat "$FAKE/now" ;; esac"""
FLOCK = r"""[ -e "$FAKE/busy" ] && exit 1; exit 0"""


def loadtest_settings() -> list[str]:
    block = re.search(r"loadtest_settings = \{(.*?)\n  \}", (MODULE / "main.tf").read_text(), re.DOTALL).group(1)
    return re.findall(r"^\s+([A-Z_0-9]+)\s+=", block, re.MULTILINE)


class Server:
    def __init__(self, folder: Path) -> None:
        self.fake, self.bin, self.project = folder / "fake", folder / "bin", folder / "project"
        for path in (self.fake, self.bin, self.project / "loadgen"):
            path.mkdir(parents=True)
        python = Path(sys.executable).as_posix()
        for name, body in {"docker": DOCKER, "curl": CURL, "date": DATE, "flock": FLOCK, "python3": f'"{python}" "$@"'}.items():
            (self.bin / name).write_text(f"#!/usr/bin/env bash\n{body}\n", newline="\n")
            (self.bin / name).chmod(0o755)
        self.values = {name: "" for name in loadtest_settings()}
        self.values.update(PROJECT="datasite-agents", PROJECT_DIR=self.project.as_posix(), APP_CONTAINER="test-app", APP_PORT="8000",
                           K6_IMAGE="grafana/k6:test", K6_CONTAINER="datasite-loadtest", OTLP_ENDPOINT="10.30.11.20:9090",
                           LOCK_FILE=(folder / "deploy.lock").as_posix(), MAX_SECONDS="3000", MAX_RATE="50", STOP_AT="19:00",
                           TIMEZONE="Europe/Berlin")  # fmt: skip
        self.set(now="1000000", stop="1100000", k6_code="0", traffic_running="", **{"figures.json": json.dumps(FIGURES)})

    def set(self, **files: str) -> None:
        for name, text in files.items():
            (self.fake / name).write_text(text + "\n", newline="\n")

    def run(self, **parameters: str) -> tuple[int, str, str]:
        given = {"Profile": "read-heavy", "Endpoint": "all", "Rate": "", "Peak": "", "Duration": "10m", "Warmup": "1m", "Seed": "1", **parameters}
        text = "\n".join(
            ["#!/bin/bash", f'PATH="{shell_path(self.bin)}:$PATH"', *[f"{name}='{value}'" for name, value in self.values.items()],
             (MODULE / "scripts/loadtest.sh").read_text()]
        )  # fmt: skip
        for name, value in given.items():
            text = text.replace("{{ " + name + " }}", value)
        (self.fake / "script.sh").write_text(text, newline="\n")
        env = {**os.environ, "FAKE": self.fake.as_posix(), "VERSION": VERSION, "SECRET": SECRET}
        done = subprocess.run([BASH, (self.fake / "script.sh").as_posix()], env=env, capture_output=True, text=True, check=False)
        return done.returncode, done.stdout, done.stderr

    def read(self, name: str) -> str:
        path = self.fake / name
        return path.read_text() if path.exists() else ""


@pytest.fixture
def server(tmp_path):
    return Server(tmp_path)


def test_a_run_prints_only_its_figures_and_gives_the_traffic_back(server):
    code, out, err = server.run(Rate="7.5", Seed="42", Endpoint="order_history")
    assert code == 0, err
    assert out.count("\n") == 1 and SECRET not in out  # one line on standard output, which the pipeline may show
    result = loadtest_result.read(out)
    assert (result["version"], result["warmup_s"], result["rows"]) == (VERSION, 60, {"orders": 5000000})
    assert server.read("traffic").split() == ["stopped", "started"]
    assert server.read("k6").split() == ["warmup", "measured"]
    runs = [line for line in server.read("docker.log").splitlines() if line.startswith("run ")]
    assert all("RATE=7.5" in line and "SEED=42" in line and "PROFILE=read-heavy" in line for line in runs)
    assert all("ENDPOINT=order_history " in line for line in runs)  # the warm-up too: it fills the cache for the measured run
    assert "--out opentelemetry" not in runs[0] and "--out opentelemetry" in runs[1]  # the warm-up is not measured
    assert "K6_OTEL_HTTP_EXPORTER_ENDPOINT=10.30.11.20:9090" in runs[1]


def test_without_warm_up_only_the_measured_run(server):
    assert server.run(Warmup="0s")[0] == 0
    assert server.read("k6").split() == ["measured"]


def test_traffic_that_was_off_stays_off(server):
    (server.fake / "traffic_running").unlink()
    assert server.run()[0] == 0
    assert server.read("traffic") == ""


def test_k6_without_figures_still_gives_the_traffic_back(server):
    server.set(k6_no_figures="", k6_code="107")
    code, out, _ = server.run()
    assert code == 15 and out == ""
    assert server.read("traffic").split() == ["stopped", "started"]


def test_a_k6_failure_with_figures_is_reported_in_them(server):
    server.set(k6_code="99")
    code, out, _ = server.run()
    assert code == 0 and loadtest_result.read(out)["k6_exit"] == 99


@pytest.mark.parametrize(
    "situation, parameters, expected",
    [
        ({"busy": ""}, {}, 12),  # a deploy holds the lock
        ({"now": "1099500"}, {}, 13),  # 500 s before the server stops: a 660 s run doesn't fit
        ({"unhealthy": ""}, {}, 14),
        ({}, {"Duration": "45m", "Warmup": "6m"}, 14),
        ({}, {"Duration": "5s"}, 14),
        ({}, {"Rate": "60"}, 14),
    ],
)
def test_a_refused_run_changes_nothing(server, situation, parameters, expected):
    server.set(**situation)
    code, out, _ = server.run(**parameters)
    assert code == expected and out == ""
    assert server.read("traffic") == "" and server.read("k6") == ""


# --- The workflow's messages ---------------------------------------------------------------

RUN = step("loadtest.yml", "Run on the app server")


@pytest.mark.parametrize(
    "server_code, message",
    [(12, "busy: a deploy or another load test"), (13, "before the app server stops"), (3, "not running"), (15, "without figures")],
)
def test_a_failed_run_says_why(tmp_path, server_code, message):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/ci_send_command.sh").write_text(f"exit {server_code}\n", newline="\n")
    (tmp_path / "step.sh").write_text(RUN, newline="\n")
    env = {**os.environ, "SECONDS_NEEDED": "660", "RUNNER_TEMP": tmp_path.as_posix(), "GITHUB_STEP_SUMMARY": (tmp_path / "summary").as_posix()}
    done = subprocess.run([*GITHUB_SHELL, "step.sh"], cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
    error = [line for line in done.stdout.splitlines() if line.startswith("::error::")]
    assert done.returncode == 1 and len(error) == 1 and message in error[0]
    assert message in (tmp_path / "summary").read_text()
