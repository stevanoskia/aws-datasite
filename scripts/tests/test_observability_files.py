"""The container files of the monitoring server and the app server's collector (terraform/modules/observability/files).

What would hurt: a port open beyond the server, a container without memory limit taking the 2 GB server down,
an image that changes under us, dashboards that query metrics the app does not have, or the database's password
anywhere but in a file readable by the exporter only.
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FILES = ROOT / "terraform/modules/observability/files"
OBS = (FILES / "obs/compose.yaml").read_text(encoding="utf-8")
APP = (FILES / "app/compose.yaml").read_text(encoding="utf-8")


def services(compose: str) -> dict[str, str]:
    """Each service's block of text, by name (two-space indented names under 'services:')."""
    body = compose.split("\nservices:\n", 1)[1].split("\nvolumes:\n", 1)[0]
    parts = re.split(r"^  ([a-z0-9-]+):\n", body, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2]))


def published_ports(block: str) -> list[str]:
    match = re.search(r"^    ports:\n((?:      - .*\n)+)", block, re.MULTILINE)
    return re.findall(r'- "([^"]+)"', match.group(1)) if match else []


def test_every_container_has_a_memory_limit_and_restarts():
    for compose in (OBS, APP):
        for name, block in services(compose).items():
            assert re.search(r"^    mem_limit: \d+m$", block, re.MULTILINE), f"{name}: no memory limit"
            assert "restart: unless-stopped" in block, f"{name}: does not come back after a restart of the server"


def test_every_container_logs_to_cloudwatch_without_ever_waiting_for_it():
    for compose in (OBS, APP):
        options = re.search(r"^x-log-options: &log-options\n((?:  .*\n)+)", compose, re.MULTILINE)
        assert options, "no shared log options"
        for line in ("awslogs-region: ${region}", "awslogs-group: ${log_group}", "mode: non-blocking"):
            assert f"  {line}\n" in options.group(1), f"log options lack {line}"
        assert re.search(r"^  max-buffer-size: \d+m$", options.group(1), re.MULTILINE)
        for name, block in services(compose).items():
            expected = f"    logging:\n      driver: awslogs\n      options:\n        <<: *log-options\n        awslogs-stream: {name}\n"
            assert expected in block, f"{name}: its output does not go to CloudWatch, or not in a stream of its own"


def test_every_image_comes_from_the_pinned_list():
    for compose in (OBS, APP):
        for name, block in services(compose).items():
            assert re.search(r"^    image: \$\{images\.[a-z0-9_]+\}$", block, re.MULTILINE), f"{name}: image not from var.images"


def test_only_prometheus_is_reachable_from_other_servers():
    obs = services(OBS)
    assert published_ports(obs["prometheus"]) == ["${prometheus_port}:9090"]
    for name, block in obs.items():
        if name != "prometheus":
            assert all(port.startswith("127.0.0.1:") for port in published_ports(block)), f"{name}: port beyond localhost"


def test_grafana_listens_on_localhost_only():
    assert published_ports(services(OBS)["grafana"]) == ["127.0.0.1:${grafana_port}:3000"]


def test_the_collector_opens_no_port():
    alloy = services(APP)["alloy"]
    assert "ports:" not in alloy
    assert "--server.http.listen-addr=127.0.0.1:" in alloy  # host network: its status page must stay on localhost


def test_the_background_traffic_opens_no_port_and_reports_nothing_outside():
    traffic = services(APP)["traffic"]
    assert "ports:" not in traffic and "--address" not in traffic  # host network: k6's own API stays off
    assert 'K6_NO_USAGE_REPORT: "true"' in traffic
    assert "--out, opentelemetry" in traffic and "K6_OTEL_HTTP_EXPORTER_ENDPOINT: ${otlp_endpoint}" in traffic
    assert "./loadgen:/loadgen:ro" in traffic


def test_the_database_exporter_opens_no_port_and_reads_its_password_from_a_file():
    exporter = services(OBS)["postgres-exporter"]
    assert "ports:" not in exporter  # Prometheus scrapes it inside the project's network
    assert "      - --datasource.pass-file=/run/secrets/db-password\n" in exporter
    assert "      - ${login_dir}/password:/run/secrets/db-password:ro\n" in exporter
    # Not as a setting: a container's environment is shown by docker inspect and kept in the compose file
    assert "DATA_SOURCE_PASS:" not in exporter and "DATA_SOURCE_NAME:" not in exporter
    for line in ("read_only: true", "cap_drop: [ALL]", "security_opt: [no-new-privileges:true]"):
        assert f"    {line}\n" in exporter, f"exporter: {line} missing"


def test_the_database_exporter_starts_only_once_its_login_is_ready():
    # Without its password the exporter stops at once, and install.sh fails the apply: it waits in a profile that
    # scripts/database_login.sh switches on
    assert "    profiles: [database]\n" in services(OBS)["postgres-exporter"]
    script = (ROOT / "terraform/modules/observability/scripts/database_login.sh").read_text(encoding="utf-8")
    assert "export COMPOSE_PROFILES=database" in script
    assert all("profiles:" not in block for name, block in services(OBS).items() if name != "postgres-exporter")


def test_prometheus_scrapes_the_database_exporter_by_its_name():
    prometheus = (FILES / "obs/prometheus.yml").read_text(encoding="utf-8")
    job = prometheus.split("  - job_name: postgres\n", 1)[1]
    assert 'targets: ["postgres-exporter:9187"]' in job
    interval = int(re.search(r"scrape_interval: (\d+)s", job).group(1))
    assert interval >= 30, "every scrape logs in to the database anew: not more often than every 30 s"


def test_prometheus_accepts_remote_write_and_keeps_its_disk_share():
    prometheus = services(OBS)["prometheus"]
    assert "--web.enable-remote-write-receiver" in prometheus  # Alloy pushes, nothing is scraped across servers
    assert "--web.enable-otlp-receiver" in prometheus  # k6 pushes OpenTelemetry metrics
    assert re.search(r"--storage\.tsdb\.retention\.size=\d+GB", prometheus)


def jobs_that_exist() -> set[str]:
    """Values of the job label that really arrive in Prometheus."""
    jobs = set(re.findall(r"job_name: (\S+)", (FILES / "obs/prometheus.yml").read_text(encoding="utf-8")))
    alloy = (FILES / "app/config.alloy").read_text(encoding="utf-8")
    for block in re.findall(r'^prometheus\.scrape "[^"]+" \{\n(.*?)^\}', alloy, re.MULTILINE | re.DOTALL):
        # An exporter's targets carry their own job label ("integrations/..."): job_name does not replace it
        if "prometheus.exporter." not in block:
            jobs.update(re.findall(r'job_name\s*=\s*"([^"]+)"', block))
    for rule in re.findall(r"rule \{(.*?)\}", alloy, re.DOTALL):
        if re.search(r'target_label\s*=\s*"job"', rule):
            jobs.update(re.findall(r'replacement\s*=\s*"([^"]+)"', rule))
    return jobs


def test_dashboards_filter_only_on_jobs_that_exist():
    jobs = jobs_that_exist()
    for path in (FILES / "obs/grafana").glob("*.json"):
        for panel in json.loads(path.read_text(encoding="utf-8"))["panels"]:
            for target in panel["targets"]:
                for job in re.findall(r'job="([^"]+)"', target["expr"]):
                    assert job in jobs, f"{path.name}, {panel['title']}: no job {job!r} arrives (jobs: {sorted(jobs)})"


def test_dashboards_use_the_provisioned_datasource_and_the_app_s_metrics():
    datasource_uid = re.search(r"^\s*uid: (\S+)$", (FILES / "obs/grafana/datasources.yaml").read_text(), re.MULTILINE).group(1)
    observe = (ROOT / "app/shop/observe.py").read_text(encoding="utf-8")
    defined = set(re.findall(r'(?:Counter|Histogram|Gauge)\(\s*"([a-z_]+)"', observe))
    assert defined, "no metrics found in app/shop/observe.py"

    for path in (FILES / "obs/grafana").glob("*.json"):
        dashboard = json.loads(path.read_text(encoding="utf-8"))
        for panel in dashboard["panels"]:
            assert panel["datasource"]["uid"] == datasource_uid, f"{path.name}: {panel['title']}"
            for target in panel["targets"]:
                outside_values = re.sub(r'"[^"]*"', '""', target["expr"])  # a label value such as rolname "shop_owner" is no metric
                for metric in re.findall(r"\b(shop_[a-z_]+)", outside_values):
                    base = re.sub(r"_(total|bucket|sum|count)$", "", metric)
                    assert base in defined, f"{path.name}: {metric} is not a metric of the app"


def test_every_changed_document_gets_a_new_association():
    # wait_for_success_timeout_seconds only works on create: an updated association returns at once with the old status
    main = (ROOT / "terraform/modules/observability/main.tf").read_text(encoding="utf-8")
    association = main.split('resource "aws_ssm_association" "stack" {', 1)[1].split("\n}\n", 1)[0]
    assert "wait_for_success_timeout_seconds" in association
    assert re.search(r"replace_triggered_by = \[aws_ssm_document\.stack\[each\.key\]\.content\]", association)


def test_every_dashboard_file_reaches_the_server():
    main = (ROOT / "terraform/modules/observability/main.tf").read_text(encoding="utf-8")
    shipped = set(re.findall(r'"grafana/dashboards/([a-z0-9_-]+\.json)"', main))
    assert {path.name for path in (FILES / "obs/grafana").glob("*.json")} == shipped
