"""Runs terraform/modules/observability/scripts/database_login.sh as the monitoring server's document does, with
stand-ins for aws, curl and chown.

What would hurt: the exporter started without its login (install.sh then fails the apply), a password that is
printed or readable by others, a certificate file nobody checked, or an apply that fails only because the password
is not set yet.
"""

import hashlib
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from test_deploy_scripts import shell_path
from test_infra_workflow import BASH

SCRIPT = Path(__file__).resolve().parents[2] / "terraform/modules/observability/scripts/database_login.sh"
PASSWORD = "pw-only-for-this-test"
CA = "-----BEGIN CERTIFICATE-----\nonly for this test\n-----END CERTIFICATE-----\n"

AWS = f"""
echo "$*" >> "$FAKE/aws.log"
case "$*" in
  *get-secret-value*)
    if [ -e "$FAKE/not_set" ]; then echo "An error occurred (ResourceNotFoundException) when calling the GetSecretValue operation: no value" >&2; exit 254; fi
    if [ -e "$FAKE/denied" ]; then echo "An error occurred (AccessDeniedException) when calling the GetSecretValue operation" >&2; exit 254; fi
    echo '{{"username":"shop_monitor","password":"{PASSWORD}"}}' ;;
  *get-parameter*) echo db.internal.example ;;
  *) exit 99 ;;
esac
"""
CURL = r"""
while [ "$#" -gt 0 ]; do
  if [ "$1" = "-o" ]; then cat "$FAKE/served" > "$2"; exit 0; fi
  shift
done
exit 99
"""


class Server:
    def __init__(self, folder: Path) -> None:
        self.fake, self.bin, self.login = folder / "fake", folder / "bin", folder / "etc/postgres-exporter"
        for path in (self.fake, self.bin):
            path.mkdir(parents=True)
        programs = {"aws": AWS, "curl": CURL, "chown": 'echo "$*" >> "$FAKE/chown.log"',
                    "python3": f'"{Path(sys.executable).as_posix()}" "$@"'}  # fmt: skip
        for name, body in programs.items():
            (self.bin / name).write_text(f"#!/usr/bin/env bash\n{body}\n", newline="\n")
            (self.bin / name).chmod(0o755)
        (self.fake / "served").write_text(CA, newline="\n")
        self.values = {"REGION": "eu-north-1", "MONITOR_SECRET": "test/monitor-db", "DB_ADDRESS_PARAMETER": "/test/db/address",
                       "DB_NAME": "shop", "LOGIN_DIR": self.login.as_posix(), "APPLICATION_NAME": "obs-exporter",
                       "CA_URL": "https://ca.example/bundle.pem", "CA_SHA256": hashlib.sha256(CA.encode()).hexdigest(),
                       "EXPORTER_UID": "65534"}  # fmt: skip

    def mark(self, name: str) -> None:
        (self.fake / name).touch()

    def run(self) -> tuple[int, str]:
        text = "\n".join(
            [
                "#!/bin/bash",
                "set -euo pipefail",
                "umask 022",
                f'PATH="{shell_path(self.bin)}:$PATH"',
                *[f"{name}='{value}'" for name, value in self.values.items()],
                SCRIPT.read_text(encoding="utf-8"),
                # What install.sh, which runs next, would see
                'echo "PROFILES=${COMPOSE_PROFILES:-} UMASK=$(umask)"',
            ]
        )
        (self.fake / "script.sh").write_text(text, newline="\n")
        env = {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "FAKE": self.fake.as_posix()}
        done = subprocess.run([BASH, (self.fake / "script.sh").as_posix()], env=env, capture_output=True, text=True, check=False)
        return done.returncode, done.stdout + done.stderr

    def read(self, name: str) -> str:
        path = self.login / name
        return path.read_text() if path.exists() else ""


@pytest.fixture
def server(tmp_path):
    return Server(tmp_path)


def test_with_its_password_the_exporter_starts_with_a_checked_login(server):
    code, output = server.run()
    assert code == 0, output
    assert "PROFILES=database " in output
    assert server.read("password") == PASSWORD
    uri = server.read("uri").strip()
    assert uri.startswith("db.internal.example:5432/shop?")
    assert "sslmode=verify-full" in uri and "sslrootcert=/etc/rds-ca.pem" in uri and "application_name=obs-exporter" in uri
    assert server.read("rds-ca.pem") == CA
    chowned = (server.fake / "chown.log").read_text()
    assert chowned.startswith("65534 ") and "/password.new" in chowned and "/uri.new" in chowned
    assert not list(server.login.glob("*.new"))


def test_the_password_is_never_printed_nor_given_as_an_argument(server):
    code, output = server.run()
    assert code == 0
    assert PASSWORD not in output
    assert PASSWORD not in (server.fake / "aws.log").read_text()


def test_the_secrets_are_readable_by_root_and_the_exporter_only_and_the_umask_is_restored(server):
    code, output = server.run()
    assert code == 0, output
    assert "UMASK=0022" in output  # install.sh writes the compose files next
    if os.name == "nt":
        pytest.skip("file modes are not kept on Windows; checked in the pipeline (Linux)")
    for name in ("password", "uri"):
        assert stat.S_IMODE((server.login / name).stat().st_mode) == 0o400, name


def test_without_a_password_yet_the_exporter_waits_and_the_apply_goes_on(server):
    server.mark("not_set")
    code, output = server.run()
    assert code == 0, output
    assert "PROFILES= " in output
    assert "its password is not set yet" in output
    assert not (server.login / "password").exists()


def test_any_other_problem_with_the_secret_fails_the_apply(server):
    server.mark("denied")
    code, output = server.run()
    assert code != 0
    assert "AccessDeniedException" in output
    assert "PROFILES=" not in output


def test_a_certificate_file_with_another_checksum_fails_the_apply(server):
    (server.fake / "served").write_text(CA + "changed\n", newline="\n")
    code, output = server.run()
    assert code != 0
    assert "PROFILES=" not in output
    assert not (server.login / "rds-ca.pem").exists()
