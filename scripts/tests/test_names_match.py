"""Names that several stacks and pipelines must agree on, and that AWS must accept. Two applies failed on these."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def value(file: str, name: str) -> str:
    return re.search(rf'^\s*{name}\s*=\s*"([^"]+)"', (ROOT / file).read_text(encoding="utf-8"), re.MULTILINE).group(1)


def parameter(file: str, resource: str) -> str:
    """Name of the SSM parameter that a stack makes."""
    text = (ROOT / file).read_text(encoding="utf-8")
    return re.search(rf'resource "aws_ssm_parameter" "{resource}" \{{.*?\n\s*name\s*=\s*"([^"]+)"', text, re.DOTALL).group(1)


PREFIX = value("terraform/live/30-app/main.tf", "document_prefix")
PARAMETER = parameter("terraform/live/20-data/main.tf", "db_address")
PROMETHEUS = parameter("terraform/live/40-observability/main.tf", "prometheus_address")
TRACES = parameter("terraform/live/40-observability/main.tf", "traces_address")


def test_the_deploy_user_may_run_the_document_that_30_app_makes():
    assert value("terraform/live/00-bootstrap/main.tf", "deploy_document_name") == f"{PREFIX}-deploy"


def test_the_deploy_user_may_run_the_load_test_that_40_observability_makes():
    assert value("terraform/live/40-observability/main.tf", "document_prefix") == PREFIX
    assert value("terraform/live/00-bootstrap/main.tf", "loadtest_document_name") == f"{PREFIX}-loadtest"


def test_the_deploy_user_may_switch_the_banner_with_the_document_that_30_app_makes():
    assert value("terraform/live/00-bootstrap/main.tf", "banner_document_name") == f"{PREFIX}-banner"


def test_the_pipelines_run_the_documents_that_the_stacks_make():
    used = set(re.findall(r"ci_send_command\.sh (\S+)", "".join(p.read_text() for p in (ROOT / ".github/workflows").glob("*.yml"))))
    assert used == {f"{PREFIX}-deploy", f"{PREFIX}-migrate", f"{PREFIX}-loadtest", f"{PREFIX}-banner"}


def test_the_servers_read_the_parameter_that_20_data_makes():
    assert value("terraform/live/30-app/main.tf", "db_address_parameter") == PARAMETER
    assert value("terraform/live/40-observability/main.tf", "db_address_parameter") == PARAMETER


def test_the_app_server_reads_the_address_of_prometheus_that_40_observability_makes():
    # A wrong name fails nowhere: the app would just run without its banner
    assert value("terraform/live/30-app/main.tf", "prometheus_address_parameter") == PROMETHEUS


def test_the_app_server_reads_the_address_for_its_traces_that_40_observability_makes():
    # A wrong name fails nowhere: the app would just send no traces
    assert value("terraform/live/30-app/main.tf", "traces_address_parameter") == TRACES


def log_groups_of(file: str) -> set[str]:
    """Names of the log groups that a stack makes with the log-group module."""
    text = (ROOT / file).read_text(encoding="utf-8")
    return set(re.findall(r'source\s*=\s*"\.\./\.\./modules/log-group"\s*\n\s*\n?\s*name\s*=\s*"([^"]+)"', text))


def test_the_collector_logs_into_a_group_that_30_app_makes():
    # 30-app owns the app server's rights; a group it doesn't make can't be written: the containers would not start
    assert value("terraform/live/40-observability/main.tf", "agents_log_group") in log_groups_of("terraform/live/30-app/main.tf")


def test_grafana_may_read_exactly_the_groups_its_dashboards_search():
    # A group that is missing here gives a panel "access denied"; one that is too many gives Grafana lines nobody asked for
    variables = (ROOT / "terraform/live/40-observability/variables.tf").read_text(encoding="utf-8")
    project = re.search(r'variable "project" \{.*?default\s*=\s*"([^"]+)"', variables, re.DOTALL).group(1)
    live = (ROOT / "terraform/live/40-observability/main.tf").read_text(encoding="utf-8")
    allowed = re.search(r"grafana_log_groups\s*=\s*\[(.*?)\]", live, re.DOTALL).group(1)
    allowed = {name.replace("${var.project}", project) for name in re.findall(r'"([^"]+)"', allowed)}

    searched = set()
    for path in (ROOT / "terraform/modules/observability/files/obs/grafana").glob("*.json"):
        for panel in json.loads(path.read_text(encoding="utf-8"))["panels"]:
            for target in panel.get("targets", []):
                searched |= {group["name"] for group in target.get("logGroups", [])}
    assert searched == allowed

    # ... and each of them exists: 30-app makes the app's, the database module makes the one RDS writes to
    database = (ROOT / "terraform/modules/rds-postgres/main.tf").read_text(encoding="utf-8")
    assert 'name              = "/aws/rds/instance/${local.identifier}/${each.key}"' in database
    assert allowed == {"/datasite/app", f"/aws/rds/instance/{project}-db/postgresql"}
    assert "/datasite/app" in log_groups_of("terraform/live/30-app/main.tf")


def test_the_servers_write_their_figures_where_the_dashboard_looks():
    # A wrong name fails nowhere: CloudWatch refuses the figures, or takes them, and the panels stay empty
    places = [value(f"terraform/live/{stack}/main.tf", "metrics_namespace") for stack in ("10-network", "40-observability")]
    dashboard = (ROOT / "terraform/modules/observability/files/obs/grafana/host.json").read_text(encoding="utf-8")
    assert set(re.findall(r"SEARCH\('\{\\\"([^\"\\]+)\\\"", dashboard)) == set(places) == {"aws-datasite/servers"}


def test_every_alert_goes_to_the_topic_that_bootstrap_makes():
    # 20-data looks the topic up by name; the email subscription hangs on the one that 00-bootstrap makes
    def topic(file: str, kind: str) -> str:
        return re.search(rf'^{kind} "aws_sns_topic" "alerts" \{{\s*name\s*=\s*"([^"]+)"', (ROOT / file).read_text(encoding="utf-8"), re.MULTILINE).group(1)

    made = topic("terraform/live/00-bootstrap/main.tf", "resource")
    assert topic("terraform/live/20-data/main.tf", "data") == made
    assert value("terraform/live/40-observability/main.tf", "alerts_topic_name") == made  # Grafana's alerts


def test_every_database_alert_has_the_runbook_its_email_links():
    module = (ROOT / "terraform/modules/db-alerts/main.tf").read_text(encoding="utf-8")
    alarms = re.findall(r'^    "([a-z-]+)" = \{$', module, re.MULTILINE)
    written_out = re.findall(r"\$\{var\.runbooks_url\}/db-([a-z-]+)\.md", module)
    assert len(alarms) == 4 and sorted(written_out) == ["logins-failed", "memory-critical"]

    for alert in alarms + written_out:
        runbook = ROOT / f"docs/runbooks/db-{alert}.md"
        assert runbook.is_file(), f"the email about {alert} links {runbook.name}, which doesn't exist"
        assert f"`aws-datasite-db-{alert}`" in runbook.read_text(encoding="utf-8"), f"{runbook.name} doesn't name its alert"
    url = value("terraform/live/20-data/main.tf", "runbooks_url")
    assert url.endswith("/aws-datasite/blob/main/docs/runbooks")


def test_the_alarms_on_the_monitoring_have_the_runbooks_their_emails_link():
    module = (ROOT / "terraform/modules/observability/main.tf").read_text(encoding="utf-8")
    alarms = re.findall(r'alarm_name\s*= "\$\{local\.full_name\}-([a-z-]+)"', module)
    assert alarms == ["silent", "storage-low"]
    assert re.findall(r"\$\{var\.runbooks_url\}/([a-z-]+)\.md", module) == [f"monitoring-{alarm}" for alarm in alarms]
    for alarm in alarms:
        assert f"`aws-datasite-obs-{alarm}`" in (ROOT / f"docs/runbooks/monitoring-{alarm}.md").read_text(encoding="utf-8")
    places = [value(f"terraform/live/{stack}/main.tf", "runbooks_url") for stack in ("20-data", "40-observability")]
    assert places[0] == places[1]


def test_a_migration_pauses_the_traffic_that_40_observability_starts():
    # A wrong name fails nowhere: the migration would just run next to the traffic
    module = ROOT / "terraform/modules/observability"
    project = value("terraform/live/30-app/main.tf", "agents_project")
    assert f'PROJECT       = "{project}"' in (module / "main.tf").read_text(encoding="utf-8")
    assert re.search(r"^  traffic:$", (module / "files/app/compose.yaml").read_text(encoding="utf-8"), re.MULTILINE)


def test_every_postgresql_image_is_the_same_build_in_the_version_of_the_database():
    # Renewing the build means changing it in six places: the tests run against it, and the migrations run in it
    module = (ROOT / "terraform/modules/rds-postgres/variables.tf").read_text(encoding="utf-8")
    version = re.search(r'variable "engine_version" \{.*?default\s*=\s*"([\d.]+)"', module, re.DOTALL).group(1)
    files = [ROOT / "app/Dockerfile", *(ROOT / ".github/workflows").glob("*.yml")]
    pinned = re.findall(r"\bpostgres(?::([\d.]+))?@(sha256:[0-9a-f]{64})(?: # ([\d.]+))?", "".join(p.read_text(encoding="utf-8") for p in files))
    assert len(pinned) >= 6 and len({digest for _, digest, _ in pinned}) == 1
    assert {tag or comment for tag, _, comment in pinned} == {version}


def test_no_ssm_name_is_reserved_by_aws():
    for name in (PREFIX, PARAMETER.lstrip("/"), PROMETHEUS.lstrip("/"), TRACES.lstrip("/")):
        assert not re.match(r"(aws|amazon|amzn|ssm)", name, re.IGNORECASE), name
