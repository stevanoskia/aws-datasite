"""The CloudWatch agent on the monitoring and the NAT server: its settings, and the script that installs it.

What would hurt: figures that never arrive because of a misspelt setting (the agent leaves it out without a word), a
figure under another name or another dimension than the dashboard asks for, an agent that is gone after the next
evening's stop, or an apply that succeeds although the agent doesn't run.
"""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from test_deploy_scripts import shell_path
from test_infra_workflow import BASH

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "terraform/modules/observability"
SETTINGS = (MODULE / "files/server/cloudwatch-agent.json").read_text(encoding="utf-8")
SCRIPT = MODULE / "scripts/server_metrics.sh"


def test_the_agent_gets_exactly_these_settings():
    # Every key as the agent's documentation spells it. No host name: it would be one more dimension, and a new set of
    # (paid) metrics for every recreated server
    where = {"append_dimensions": {"Server": "${server}"}}
    assert json.loads(SETTINGS) == {
        "agent": {"metrics_collection_interval": 60, "omit_hostname": True, "run_as_user": "cwagent"},
        "metrics": {
            "namespace": "${namespace}",
            "metrics_collected": {
                "cpu": {"measurement": ["usage_active"], "totalcpu": True} | where,
                "mem": {"measurement": ["available_percent"]} | where,
                "disk": {"measurement": ["used_percent"], "resources": ["/"], "drop_device": True} | where,
                "net": {"measurement": ["bytes_recv", "bytes_sent"], "resources": ["ens5"]} | where,
            },
        },
    }


# The dimensions the agent adds by itself to each kind of figure (device: left out by drop_device)
ADDED = {"cpu": {"cpu"}, "mem": set(), "disk": {"path", "fstype"}, "net": {"interface"}}


def test_the_servers_dashboard_asks_for_exactly_what_the_agent_sends():
    collected = json.loads(SETTINGS)["metrics"]["metrics_collected"]
    sent = {f"{kind}_{name}": {"Server"} | ADDED[kind] for kind, part in collected.items() for name in part["measurement"]}

    dashboard = json.loads((MODULE / "files/obs/grafana/host.json").read_text(encoding="utf-8"))
    asked = {}
    for panel in dashboard["panels"]:
        for target in panel["targets"]:
            if "expression" in target:
                [(names, metric)] = re.findall(r"""SEARCH\('\{"aws-datasite/servers",([A-Za-z,]+)\} MetricName="(\w+)"', """, target["expression"])
                asked[metric] = set(names.split(","))
    # A search finds only figures with exactly these dimensions: any other answer is an empty panel
    assert asked == sent


def test_bytes_are_added_up_and_shown_per_second():
    # The agent sends the bytes since its last report: an average of them says nothing, and changes with the period
    dashboard = json.loads((MODULE / "files/obs/grafana/host.json").read_text(encoding="utf-8"))
    expressions = [t["expression"] for p in dashboard["panels"] for t in p["targets"] if "net_bytes" in t.get("expression", "")]
    assert len(expressions) == 2
    for expression in expressions:
        assert expression.endswith("'Sum', $__period_auto) / $__period_auto")


class Server:
    """The script between the document's first lines and stand-ins for the server's programs."""

    def __init__(self, folder: Path) -> None:
        self.fake, self.bin, self.settings = folder / "fake", folder / "bin", folder / "etc/datasite/agent.json"
        for path in (self.fake, self.bin):
            path.mkdir()
        log = 'echo "$(basename "$0") $*" >> "$FAKE/calls"\n'
        programs = {
            "rpm": '[ -e "$FAKE/installed" ] && echo amazon-cloudwatch-agent-1.0',
            "dnf": '[ -e "$FAKE/dnf_fails" ] && exit 1; touch "$FAKE/installed"',
            "agent-ctl": '[ -e "$FAKE/settings_refused" ] && exit 1; exit 0',
            "systemctl": 'case "$1" in is-active) [ ! -e "$FAKE/stopped" ];; is-enabled) [ ! -e "$FAKE/not_at_boot" ];; *) exit 99;; esac',
            "journalctl": "echo the reason",
            "sleep": "exit 0",
        }
        for name, body in programs.items():
            (self.bin / name).write_text(f"#!/usr/bin/env bash\n{log}{body}\n", newline="\n")
            (self.bin / name).chmod(0o755)

    def run(self) -> subprocess.CompletedProcess:
        head = f"""#!/bin/bash
set -euo pipefail
SETTINGS='{shell_path(self.settings)}'
AGENT_CTL=agent-ctl
new="$(mktemp)"
echo "$new" > "$FAKE/new"
echo '{{"settings": 1}}' > "$new"
"""
        script = self.fake / "script.sh"
        script.write_text(head + SCRIPT.read_text(encoding="utf-8"), newline="\n")
        env = os.environ | {"FAKE": shell_path(self.fake)}
        command = f'export PATH="{shell_path(self.bin)}:$PATH"; bash "{shell_path(script)}"'
        return subprocess.run([BASH, "-c", command], env=env, capture_output=True, text=True, timeout=60)

    def calls(self) -> list[str]:
        return (self.fake / "calls").read_text().splitlines()


@pytest.fixture
def server(tmp_path):
    return Server(tmp_path)


def test_a_new_server_gets_the_agent_with_our_settings(server):
    done = server.run()
    assert done.returncode == 0, done.stderr
    assert json.loads(server.settings.read_text()) == {"settings": 1}
    calls = server.calls()
    fetch = f"agent-ctl -a fetch-config -m ec2 -s -c file:{shell_path(server.settings)}"
    assert calls.index("dnf install -y -q amazon-cloudwatch-agent") < calls.index(fetch) < calls.index("sleep 20")
    assert calls.index("sleep 20") < calls.index("systemctl is-active --quiet amazon-cloudwatch-agent")
    assert "amazon-cloudwatch-agent-1.0 running" in done.stdout


def test_an_installed_agent_only_gets_the_new_settings(server):
    (server.fake / "installed").touch()
    assert server.run().returncode == 0
    assert not [call for call in server.calls() if call.startswith("dnf")]
    assert [call for call in server.calls() if call.startswith("agent-ctl")]


@pytest.mark.parametrize("problem", ["dnf_fails", "settings_refused", "stopped", "not_at_boot"])
def test_the_apply_fails_when_the_agent_does_not_run(server, problem):
    (server.fake / problem).touch()
    done = server.run()
    assert done.returncode != 0
    assert "running" not in done.stdout.replace("is not running", "")


def test_the_reason_is_printed_when_the_agent_stops(server):
    (server.fake / "stopped").touch()
    assert "the reason" in server.run().stdout
