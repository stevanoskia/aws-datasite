"""Names that several stacks and pipelines must agree on, and that AWS must accept. Two applies failed on these."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def value(file: str, name: str) -> str:
    return re.search(rf'^\s*{name}\s*=\s*"([^"]+)"', (ROOT / file).read_text(encoding="utf-8"), re.MULTILINE).group(1)


PREFIX = value("terraform/live/30-app/main.tf", "document_prefix")
PARAMETER = re.search(
    r'resource "aws_ssm_parameter" "db_address" \{.*?\n\s*name\s*=\s*"([^"]+)"', (ROOT / "terraform/live/20-data/main.tf").read_text(), re.DOTALL
).group(1)


def test_the_deploy_user_may_run_the_document_that_30_app_makes():
    assert value("terraform/live/00-bootstrap/main.tf", "deploy_document_name") == f"{PREFIX}-deploy"


def test_the_deploy_user_may_run_the_load_test_that_40_observability_makes():
    assert value("terraform/live/40-observability/main.tf", "document_prefix") == PREFIX
    assert value("terraform/live/00-bootstrap/main.tf", "loadtest_document_name") == f"{PREFIX}-loadtest"


def test_the_pipelines_run_the_documents_that_the_stacks_make():
    used = set(re.findall(r"ci_send_command\.sh (\S+)", "".join(p.read_text() for p in (ROOT / ".github/workflows").glob("*.yml"))))
    assert used == {f"{PREFIX}-deploy", f"{PREFIX}-migrate", f"{PREFIX}-loadtest"}


def test_the_servers_read_the_parameter_that_20_data_makes():
    assert value("terraform/live/30-app/main.tf", "db_address_parameter") == PARAMETER
    assert value("terraform/live/40-observability/main.tf", "db_address_parameter") == PARAMETER


def log_groups_of(file: str) -> set[str]:
    """Names of the log groups that a stack makes with the log-group module."""
    text = (ROOT / file).read_text(encoding="utf-8")
    return set(re.findall(r'source\s*=\s*"\.\./\.\./modules/log-group"\s*\n\s*\n?\s*name\s*=\s*"([^"]+)"', text))


def test_the_collector_logs_into_a_group_that_30_app_makes():
    # 30-app owns the app server's rights; a group it doesn't make can't be written: the containers would not start
    assert value("terraform/live/40-observability/main.tf", "agents_log_group") in log_groups_of("terraform/live/30-app/main.tf")


def test_no_ssm_name_is_reserved_by_aws():
    for name in (PREFIX, PARAMETER.lstrip("/")):
        assert not re.match(r"(aws|amazon|amzn|ssm)", name, re.IGNORECASE), name
