"""Runs terraform/modules/observability/scripts/database_login.sh as the monitoring server's document does, with
stand-ins for aws, curl and chown.

What would hurt: Grafana not starting at all because the login is missing (no dashboard, no alert), the exporter started without its login (install.sh then fails the apply), a password that is
printed or readable by others, a certificate file nobody checked, or an apply that fails only because the password
is not set yet, or only because a read right made by the same apply has not reached AWS yet.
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
# refuse <file>: true while the file holds "always", or a number above 0 (one less at every call)
refuse() {{
  [ -e "$FAKE/$1" ] || return 1
  left="$(cat "$FAKE/$1")"
  [ "$left" = always ] && return 0
  [ "$left" -gt 0 ] || return 1
  echo "$((left - 1))" > "$FAKE/$1"
}}
case "$*" in
  *get-secret-value*)
    if [ -e "$FAKE/not_set" ]; then echo "An error occurred (ResourceNotFoundException) when calling the GetSecretValue operation: no value" >&2; exit 254; fi
    if [ -e "$FAKE/undecryptable" ]; then echo "An error occurred (DecryptionFailure) when calling the GetSecretValue operation: no key" >&2; exit 254; fi
    if refuse secret_refused; then echo "An error occurred (AccessDeniedException) when calling the GetSecretValue operation" >&2; exit 254; fi
    echo '{{"username":"shop_monitor","password":"{PASSWORD}"}}' ;;
  *get-parameter*)
    if refuse parameter_refused; then echo "An error occurred (AccessDeniedException) when calling the GetParameter operation" >&2; exit 254; fi
    echo db.internal.example ;;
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
                    "sleep": 'echo "$*" >> "$FAKE/sleep.log"',  # the pause is counted, not waited
                    "python3": f'"{Path(sys.executable).as_posix()}" "$@"'}  # fmt: skip
        for name, body in programs.items():
            (self.bin / name).write_text(f"#!/usr/bin/env bash\n{body}\n", newline="\n")
            (self.bin / name).chmod(0o755)
        (self.fake / "served").write_text(CA, newline="\n")
        self.values = {"REGION": "eu-north-1", "MONITOR_SECRET": "test/monitor-db", "DB_ADDRESS_PARAMETER": "/test/db/address",
                       "DB_NAME": "shop", "LOGIN_DIR": self.login.as_posix(), "APPLICATION_NAME": "obs-exporter",
                       "CA_URL": "https://ca.example/bundle.pem", "CA_SHA256": hashlib.sha256(CA.encode()).hexdigest(),
                       "EXPORTER_UID": "65534", "GRAFANA_UID": "472"}  # fmt: skip

    def mark(self, name: str, content: str = "") -> None:
        (self.fake / name).write_text(content, newline="\n")

    def calls(self, operation: str) -> int:
        log = self.fake / "aws.log"
        return sum(operation in line for line in log.read_text().splitlines()) if log.exists() else 0

    def pauses(self) -> list[str]:
        log = self.fake / "sleep.log"
        return log.read_text().split() if log.exists() else []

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
    assert not list(server.login.glob("*.new"))


def test_grafana_gets_its_own_copy_of_the_login(server):
    code, output = server.run()
    assert code == 0, output
    assert server.read("grafana-password") == PASSWORD
    assert server.read("grafana-address").strip() == "db.internal.example:5432"
    # Each file belongs to the user of the one container that reads it
    owner = {Path(name).name: line.split()[0] for line in (server.fake / "chown.log").read_text().splitlines() for name in line.split()[1:]}
    assert owner == {"password.new": "65534", "uri.new": "65534", "grafana-password.new": "472", "grafana-address.new": "472"}


def test_the_password_is_never_printed_nor_given_as_an_argument(server):
    code, output = server.run()
    assert code == 0
    assert PASSWORD not in output
    assert PASSWORD not in (server.fake / "aws.log").read_text()


def test_the_secrets_are_readable_by_root_and_their_container_only_and_the_umask_is_restored(server):
    code, output = server.run()
    assert code == 0, output
    assert "UMASK=0022" in output  # install.sh writes the compose files next
    if os.name == "nt":
        pytest.skip("file modes are not kept on Windows; checked in the pipeline (Linux)")
    for name in ("password", "uri", "grafana-password", "grafana-address"):
        assert stat.S_IMODE((server.login / name).stat().st_mode) == 0o400, name


def test_without_a_password_yet_the_exporter_waits_and_the_apply_goes_on(server):
    server.mark("not_set")
    code, output = server.run()
    assert code == 0, output
    assert "PROFILES= " in output
    assert "its password is not set yet" in output
    assert not (server.login / "password").exists()
    assert server.calls("get-secret-value") == 1 and not server.pauses(), "nothing to wait for: the value comes later, by hand"
    # Grafana reads these when it starts: a missing one (Docker would put a folder there) would stop it, and all alerts with it
    for name in ("grafana-password", "grafana-address", "rds-ca.pem"):
        assert (server.login / name).is_file() and server.read(name) == "", name


@pytest.mark.parametrize(("refused", "operation"), [("secret_refused", "get-secret-value"), ("parameter_refused", "get-parameter")])
def test_a_read_right_made_by_the_same_apply_is_asked_again_until_it_arrives(server, refused, operation):
    # The apply makes the read rights a second before this script runs; a new right can take seconds to reach AWS
    server.mark(refused, "2")
    code, output = server.run()
    assert code == 0, output
    assert "PROFILES=database " in output
    assert server.read("password") == PASSWORD
    assert server.calls(operation) == 3
    assert server.pauses() == ["5", "5"]


@pytest.mark.parametrize(("refused", "operation"), [("secret_refused", "get-secret-value"), ("parameter_refused", "get-parameter")])
def test_a_refusal_that_lasts_fails_the_apply_after_about_a_minute(server, refused, operation):
    server.mark(refused, "always")
    code, output = server.run()
    assert code != 0
    assert "AccessDeniedException" in output
    assert "PROFILES=" not in output
    assert server.calls(operation) == 12
    assert server.pauses() == ["5"] * 11


def test_any_other_problem_with_the_secret_fails_the_apply_at_once(server):
    server.mark("undecryptable")
    code, output = server.run()
    assert code != 0
    assert "DecryptionFailure" in output
    assert "PROFILES=" not in output
    assert server.calls("get-secret-value") == 1 and not server.pauses()


def test_a_certificate_file_with_another_checksum_fails_the_apply(server):
    (server.fake / "served").write_text(CA + "changed\n", newline="\n")
    code, output = server.run()
    assert code != 0
    assert "PROFILES=" not in output
    assert not (server.login / "rds-ca.pem").exists()
