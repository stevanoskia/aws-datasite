"""The tunnel script's checks before it opens a tunnel to the database, and its log of how tunnels end.

A stand-in plays the AWS CLI: nothing is opened, no login is needed. The tests run a copy of the script, so its log goes
into the test's own folder. PowerShell 7 (pwsh) where it exists, as in the pipeline; Windows PowerShell 5.1 otherwise, as
on the laptop.
"""

import ctypes
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tunnel.ps1"
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")
SCHEDULE = "07:00-19:00"
# What a tunnel printed on 2026-12-15 after the laptop had slept (other addresses); the program's exit code was 0
BREAK = (
    "Cannot perform start session: write tcp 192.0.2.10:60806->198.51.100.7:443: wsasend: "
    "An existing connection was forcibly closed by the remote host."
)
REFUSAL = "An error occurred (AccessDeniedException) when calling the StartSession operation: not authorized"

# Answers like the AWS CLI for the three look-ups, and plays a session the way FAKE_SESSION says
STAND_IN = f"""
import os, signal, sys, time
BREAK, REFUSAL = {BREAK!r}, {REFUSAL!r}
""" + """
with open(os.path.join(os.environ["FAKE"], "aws.log"), "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
service = sys.argv[1]
if service == "sts":
    print("arn:aws:sts::123456789012:assumed-role/test/test")
elif service == "ec2":
    print("i-0123456789abcdef0")
elif service == "rds":
    print(os.environ["FAKE_DB_STATUS"] + "\\tdb.example.internal")
elif service == "ssm":
    kind = os.environ["FAKE_SESSION"]
    if kind == "refused":
        print("\\n" + REFUSAL, file=sys.stderr)
        sys.exit(254)
    def ctrl_c(*_):
        time.sleep(1)  # the real program tells AWS that the session is over
        open(os.path.join(os.environ["FAKE"], "session_ended"), "w").close()
        os._exit(0)
    signal.signal(signal.SIGINT, ctrl_c)
    print("\\nStarting session with SessionId: test-session-1", flush=True)
    print("Port 15432 opened for sessionId test-session-1.", flush=True)
    print("Waiting for connections...\\n", flush=True)
    print("Connection accepted for session [test-session-1]", flush=True)
    if kind == "open":
        time.sleep(60)
    time.sleep(3)
    print(BREAK if kind == "broken" else "Exiting session with sessionId: test-session-1.", flush=True)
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
    (tmp_path / "scripts").mkdir()
    shutil.copy(SCRIPT, tmp_path / "scripts" / "tunnel.ps1")
    return tmp_path


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def environment(fake: Path, status: str = "available", session: str = "") -> dict[str, str]:
    return {
        **os.environ,
        "PATH": str(fake) + os.pathsep + os.environ["PATH"],
        "FAKE": str(fake),
        "FAKE_DB_STATUS": status,
        "FAKE_SESSION": session,
        "DATASITE_ADMIN_PROFILE": "test-admin",
        "DATASITE_TUNNEL_PROFILE": "test-operator",
        "AWS_REGION": "eu-north-1",
    }


def powershell(*arguments: str) -> list[str]:
    assert POWERSHELL, "no PowerShell found (pwsh or powershell)"
    return [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", *arguments]


def dry_run(fake: Path, status: str) -> tuple[int, str]:
    result = subprocess.run(
        powershell("-File", str(fake / "scripts" / "tunnel.ps1"), "db", "-DryRun", "-LocalPort", str(free_port())),
        env=environment(fake, status), capture_output=True, text=True, timeout=120,
    )
    calls = (fake / "aws.log").read_text()
    assert "ssm" not in calls, "a dry run must not open a session"
    assert not (fake / "logs").exists(), "a dry run must not write to the tunnel log"
    return result.returncode, result.stdout + result.stderr


# Windows' record of standby, as seconds before the moment it is read: 506 = begins, 507 = ends. The script's time filter
# is applied as Windows does; a function comes before the real command of the same name.
WINDOWS_EVENTS = """
function Get-WinEvent {
    [CmdletBinding()] param([hashtable]$FilterHashtable)
    $now = Get-Date
    @(%s) | ForEach-Object { [pscustomobject]@{ Id = $_[0]; TimeCreated = $now.AddSeconds(-$_[1]) } } |
        Where-Object { $_.Id -in $FilterHashtable.Id -and (-not $FilterHashtable.StartTime -or $_.TimeCreated -ge $FilterHashtable.StartTime) } |
        Sort-Object TimeCreated -Descending
}
"""


def tunnel(fake: Path, session: str, events: str = "") -> tuple[int, str, list[str]]:
    """Opens a tunnel with the stand-in; returns the exit code, what the terminal shows and the lines of the log, newest first."""
    script = str(fake / "scripts" / "tunnel.ps1").replace("'", "''")
    command = f"{WINDOWS_EVENTS % events}\n& '{script}' db -LocalPort {free_port()}\nexit $LASTEXITCODE"
    result = subprocess.run(
        powershell("-Command", command), env=environment(fake, session=session), capture_output=True, text=True, timeout=120
    )
    log = fake / "logs" / "tunnels.log"
    return result.returncode, result.stdout + result.stderr, log.read_text("utf-8").splitlines() if log.is_file() else []


def entry(line: str) -> tuple[str, str, str]:
    found = re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d\d:\d\d  (\S+) +(\S+) +(.+)", line)
    assert found, f"not a log line with a time: {line!r}"
    return found[1], found[2], found[3]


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


def test_a_forcibly_closed_tunnel_is_logged_with_its_error(fake):
    code, out, log = tunnel(fake, "broken")
    broken, opened = [entry(line) for line in log]
    assert opened[:2] == ("db", "OPENED")
    assert "test-session-1" in opened[2], "the session ID finds the same tunnel in CloudTrail"
    assert broken == ("db", "BROKEN", BREAK)
    assert code != 0, "the AWS program answers 0 here, but the tunnel broke"
    assert "Waiting for connections..." in out and BREAK in out, "the terminal must still show everything"


def test_a_refused_tunnel_is_logged_with_its_error(fake):
    # Such as a start from outside the company network: the AWS CLI writes this to the error output
    code, out, log = tunnel(fake, "refused")
    assert [entry(line) for line in log] == [("db", "FAILED", REFUSAL)]
    assert code == 254
    assert REFUSAL in out


def test_a_normal_end_is_not_logged_as_broken(fake):
    code, _, log = tunnel(fake, "ended")
    assert [entry(line)[1] for line in log] == ["ENDED", "OPENED"]
    assert "Exiting session" in log[0]
    assert code == 0


def test_a_standby_while_the_tunnel_was_open_is_noted(fake):
    # A dead tunnel shows its error only when something uses it: without the note, the time of the error misleads
    _, _, log = tunnel(fake, "broken", events="@(506, 2), @(507, 1)")
    assert [entry(line)[1] for line in log] == ["BROKEN", "NOTE", "OPENED"], "the note belongs under its error"
    text = entry(log[1])[2]
    assert re.search(r"standby \d\d:\d\d:\d\d-\d\d:\d\d:\d\d", text), text


def test_a_standby_before_the_tunnel_is_not_noted(fake):
    _, _, log = tunnel(fake, "broken", events="@(506, 3600), @(507, 3000)")
    assert [entry(line)[1] for line in log] == ["BROKEN", "OPENED"]


def test_the_newest_line_comes_first_and_the_older_ones_stay(fake):
    (fake / "logs").mkdir()
    (fake / "logs" / "tunnels.log").write_text("older line 2\nolder line 1\n", "utf-8")
    _, _, log = tunnel(fake, "ended")
    assert [entry(line)[1] for line in log[:2]] == ["ENDED", "OPENED"]
    assert log[2:] == ["older line 2", "older line 1"]


@pytest.mark.skipif(sys.platform != "win32", reason="Linux doesn't lock files this way; the tunnels run on Windows")
def test_tunnels_that_write_at_the_same_time_lose_no_line(fake):
    # After a standby all open tunnels can break together, and each line rewrites the file
    script = str(fake / "scripts" / "tunnel.ps1").replace("'", "''")
    write = """
        $tree = [System.Management.Automation.Language.Parser]::ParseFile('%s', [ref]$null, [ref]$null)
        $function = $tree.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Write-TunnelLog' }, $true)
        . ([scriptblock]::Create($function.Extent.Text))
        $Target = '%s'; $logFile = '%s'
        while ((Get-Date) -lt [datetime]'%s') { }
        foreach ($i in 1..40) { Write-TunnelLog 'OPENED' "line $i"; Start-Sleep -Milliseconds 5 }
    """
    log = fake / "logs" / "tunnels.log"
    together = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + 5))
    writers = [
        subprocess.Popen(powershell("-Command", write % (script, name, str(log).replace("'", "''"), together)))
        for name in ("app", "db", "grafana")
    ]
    assert [writer.wait(60) for writer in writers] == [0, 0, 0]
    found = [(entry(line)[0], entry(line)[2]) for line in log.read_text("utf-8").splitlines()]
    assert sorted(found) == sorted((name, f"line {i}") for name in ("app", "db", "grafana") for i in range(1, 41))


def test_a_log_that_cannot_be_written_does_not_stop_the_tunnel(fake):
    (fake / "logs").write_text("a file where the folder should be")
    code, out, _ = tunnel(fake, "ended")
    assert code == 0, out
    assert "Connection accepted" in out
    assert "could not be written" in out


@pytest.mark.skipif(sys.platform != "win32", reason="presses Ctrl+C in a Windows console, where the tunnels run")
def test_ctrl_c_ends_the_session_and_is_logged_as_closed(fake):
    # The session must also end in AWS: the program that opened it needs the time to say so
    kernel = ctypes.windll.kernel32
    kernel.SetConsoleCtrlHandler(None, False)  # or the new console inherits "ignore Ctrl+C" from some shells
    hidden = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=0)
    process = subprocess.Popen(
        powershell("-File", str(fake / "scripts" / "tunnel.ps1"), "db", "-LocalPort", str(free_port())),
        env=environment(fake, session="open"), creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=hidden,
    )
    log = fake / "logs" / "tunnels.log"
    try:
        deadline = time.monotonic() + 40
        while not log.is_file() and time.monotonic() < deadline:
            time.sleep(0.2)
        assert log.is_file(), "the tunnel was not logged as opened"
        time.sleep(1)
        press = (
            "import ctypes, time; k = ctypes.windll.kernel32; k.FreeConsole(); "
            f"assert k.AttachConsole({process.pid}); k.SetConsoleCtrlHandler(None, True); "
            "assert k.GenerateConsoleCtrlEvent(0, 0); time.sleep(0.5)"
        )
        subprocess.run([sys.executable, "-c", press], check=True, timeout=20)
        process.wait(20)
        time.sleep(2)
    finally:
        process.kill()
    assert (fake / "session_ended").exists(), "the session was cut off instead of ended"
    assert [entry(line)[1] for line in log.read_text("utf-8").splitlines()] == ["CLOSED", "OPENED"]


def test_git_ignores_the_tunnel_log():
    # The messages hold internal addresses, and the repository is public
    result = subprocess.run(["git", "check-ignore", "-q", "logs/tunnels.log"], cwd=SCRIPT.parents[1], timeout=20)
    assert result.returncode == 0
