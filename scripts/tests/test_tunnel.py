"""The tunnel script's checks before it opens a tunnel to the database, with a stand-in for the AWS CLI.

Runs `tunnel.ps1 db -DryRun`: nothing is opened, no login is needed. PowerShell 7 (pwsh) where it exists, as in the
pipeline; Windows PowerShell 5.1 otherwise, as on the laptop.
"""

import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tunnel.ps1"
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")
SCHEDULE = "07:00-19:00"

# Answers like the AWS CLI for the three look-ups; any other call (such as opening a session) is refused
STAND_IN = """
import os, sys
with open(os.path.join(os.environ["FAKE"], "aws.log"), "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
service = sys.argv[1]
if service == "sts":
    print("arn:aws:sts::123456789012:assumed-role/test/test")
elif service == "ec2":
    print("i-0123456789abcdef0")
elif service == "rds":
    print(os.environ["FAKE_DB_STATUS"] + "\\tdb.example.internal")
else:
    sys.exit(9)
"""


@pytest.fixture
def fake(tmp_path):
    (tmp_path / "aws_stand_in.py").write_text(STAND_IN, newline="\n")
    # Windows finds aws.cmd, Linux the executable file aws: both run the stand-in
    (tmp_path / "aws.cmd").write_text(f'@"{sys.executable}" "%~dp0aws_stand_in.py" %*\r\n')
    (tmp_path / "aws").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/aws_stand_in.py" "$@"\n', newline="\n")
    (tmp_path / "aws").chmod(0o755)
    return tmp_path


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def dry_run(fake: Path, status: str) -> tuple[int, str]:
    assert POWERSHELL, "no PowerShell found (pwsh or powershell)"
    env = {
        **os.environ,
        "PATH": str(fake) + os.pathsep + os.environ["PATH"],
        "FAKE": str(fake),
        "FAKE_DB_STATUS": status,
        "DATASITE_ADMIN_PROFILE": "test-admin",
        "DATASITE_TUNNEL_PROFILE": "test-operator",
        "AWS_REGION": "eu-north-1",
    }
    command = [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT)]
    result = subprocess.run(
        [*command, "db", "-DryRun", "-LocalPort", str(free_port())],
        env=env, capture_output=True, text=True, timeout=120,
    )
    calls = (fake / "aws.log").read_text()
    assert "ssm" not in calls, "a dry run must not open a session"
    return result.returncode, result.stdout + result.stderr


def test_an_available_database_passes(fake):
    code, out = dry_run(fake, "available")
    assert code == 0, out
    assert "Checks passed" in out
    assert "backup" not in out


def test_a_database_taking_its_daily_backup_passes_with_a_note(fake):
    # RDS takes it every day in the backup window, inside the running hours; the database accepts connections meanwhile
    code, out = dry_run(fake, "backing-up")
    assert code == 0, out
    assert "Checks passed" in out
    assert "daily backup" in out


@pytest.mark.parametrize("status", ["stopped", "stopping", "starting"])
def test_a_database_outside_its_hours_is_refused_with_the_schedule(fake, status):
    code, out = dry_run(fake, status)
    assert code == 3, out
    assert f"'{status}'" in out
    assert SCHEDULE in out
    assert "Checks passed" not in out


def test_any_other_status_is_refused_by_its_name_not_the_schedule(fake):
    code, out = dry_run(fake, "modifying")
    assert code == 3, out
    assert "'modifying'" in out
    assert SCHEDULE not in out, "the schedule is the wrong reason for this status"
    assert "Checks passed" not in out
