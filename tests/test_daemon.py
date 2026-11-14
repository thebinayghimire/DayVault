"""
Tests for dayvault.daemon — plist generation and launchctl orchestration.
"""

import plistlib
import stat
import subprocess
from pathlib import Path

import pytest

from dayvault.daemon import (
    DaemonError,
    agent_status,
    build_plist,
    install_agent,
    parse_launchctl_status,
    uninstall_agent,
    write_plist,
)


class RecordingRunner:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.calls = []
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        return subprocess.CompletedProcess(args, self.returncode, self.stdout, self.stderr)


def test_build_plist_is_safe_and_complete(tmp_path):
    plist = build_plist(
        python_executable="/venv/bin/python",
        working_directory=tmp_path,
        port=9090,
        log_dir=tmp_path / "logs",
    )
    assert plist["Label"] == "com.dayvault.web"
    assert plist["ProgramArguments"][0] == "/venv/bin/python"
    assert plist["ProgramArguments"][1:4] == ["-m", "dayvault", "web"]
    assert "--daemon" in plist["ProgramArguments"]
    assert "9090" in plist["ProgramArguments"]
    assert plist["RunAtLoad"] is True
    assert plist["KeepAlive"] == {"SuccessfulExit": False}
    assert plist["WorkingDirectory"] == str(tmp_path.resolve())
    assert plist["StandardOutPath"].endswith("web.out.log")
    serialized = str(plist)
    assert "api_hash" not in serialized
    assert "password" not in serialized.lower()


def test_write_plist_permissions_and_roundtrip(tmp_path):
    target = tmp_path / "LaunchAgents" / "com.dayvault.web.plist"
    plist = build_plist(python_executable="/venv/bin/python", working_directory=tmp_path, log_dir=tmp_path)
    written = write_plist(plist, target)
    assert written == target
    assert target.exists()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    with target.open("rb") as handle:
        loaded = plistlib.load(handle)
    assert loaded["Label"] == "com.dayvault.web"


def test_install_agent_runs_bootstrap(tmp_path):
    runner = RecordingRunner()
    result = install_agent(
        plist_path=tmp_path / "com.dayvault.web.plist",
        port=8181,
        python_executable="/venv/bin/python",
        working_directory=tmp_path,
        log_dir=tmp_path / "logs",
        runner=runner,
    )
    assert result["installed"] is True
    assert Path(result["plist"]).exists()
    assert runner.calls[0][:3] == ["launchctl", "bootstrap", f"gui/{__import__('os').getuid()}"]
    assert runner.calls[0][3].endswith("com.dayvault.web.plist")


def test_install_agent_failure_removes_plist(tmp_path):
    runner = RecordingRunner(returncode=1, stderr="Bootstrap failed")
    target = tmp_path / "com.dayvault.web.plist"
    with pytest.raises(DaemonError):
        install_agent(
            plist_path=target,
            python_executable="/venv/bin/python",
            working_directory=tmp_path,
            log_dir=tmp_path,
            runner=runner,
        )
    assert not target.exists()


def test_reinstall_boots_out_first(tmp_path):
    target = tmp_path / "agent.plist"
    write_plist(build_plist(python_executable="/venv/bin/python", working_directory=tmp_path), target)
    runner = RecordingRunner()
    install_agent(
        plist_path=target,
        python_executable="/venv/bin/python",
        working_directory=tmp_path,
        log_dir=tmp_path,
        runner=runner,
    )
    assert runner.calls[0][:2] == ["launchctl", "bootout"]
    assert runner.calls[1][:2] == ["launchctl", "bootstrap"]


def test_uninstall_agent_boots_out_and_removes(tmp_path):
    target = tmp_path / "agent.plist"
    write_plist(build_plist(python_executable="/venv/bin/python"), target)
    runner = RecordingRunner()
    result = uninstall_agent(plist_path=target, runner=runner)
    assert result["removed"] is True
    assert result["installed"] is False
    assert not target.exists()
    assert runner.calls[0][:3] == ["launchctl", "bootout", f"gui/{__import__('os').getuid()}"]


def test_parse_launchctl_status():
    output = """
    com.dayvault.web = {
        active count = 1
        path = /Users/x/Library/LaunchAgents/com.dayvault.web.plist
        state = running
        pid = 4242
        last exit code = 0
    }
    """
    parsed = parse_launchctl_status(output)
    assert parsed["loaded"] is True
    assert parsed["running"] is True
    assert parsed["pid"] == 4242
    assert parsed["last_exit_status"] == 0


def test_parse_launchctl_status_ignores_nested_state_lines():
    output = """gui/501/com.dayvault.web = {
\tactive count = 3
\tpath = /Users/x/Library/LaunchAgents/com.dayvault.web.plist
\ttype = LaunchAgent
\tstate = running

\tprogram = /usr/bin/python3
\targuments = {
\t\t/usr/bin/python3
\t\t-m
\t\tdayvault
\t}

\tpid = 7498
\tlast exit code = 1
\tresource coalition = {
\t\tstate = active
\t}
\tjetsam coalition = {
\t\tstate = active
\t}
\tjob state = running
}
"""
    parsed = parse_launchctl_status(output)
    assert parsed["loaded"] is True
    assert parsed["running"] is True
    assert parsed["state"] == "running"
    assert parsed["pid"] == 7498
    assert parsed["last_exit_status"] == 1


def test_agent_status_loaded(tmp_path):
    runner = RecordingRunner(stdout="state = running\npid = 99\n")
    status = agent_status(plist_path=tmp_path / "agent.plist", runner=runner)
    assert status["installed"] is False
    assert status["loaded"] is True
    assert status["running"] is True
    assert status["pid"] == 99


def test_agent_status_not_loaded(tmp_path):
    runner = RecordingRunner(returncode=3, stderr="Could not find service")
    status = agent_status(plist_path=tmp_path / "agent.plist", runner=runner)
    assert status["loaded"] is False
    assert "Could not find service" in status["error"]
