import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from dayvault import cli


@pytest.mark.parametrize("arguments", [[], ["web", "--open"]])
def test_cli_launches_dashboard_with_browser(monkeypatch, arguments):
    launch = Mock()
    monkeypatch.setattr(cli, "cmd_web", launch)
    monkeypatch.setattr(sys, "argv", ["dayvault", *arguments])

    cli.main()

    launch.assert_called_once()
    options = launch.call_args.args[0]
    assert options.open is True
    assert options.demo is False
    assert options.daemon is False
    assert options.no_scheduler is False


def test_cli_help_does_not_launch_dashboard(monkeypatch, capsys):
    launch = Mock()
    monkeypatch.setattr(cli, "cmd_web", launch)
    monkeypatch.setattr(sys, "argv", ["dayvault", "--help"])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 0
    assert "usage: dayvault" in capsys.readouterr().out
    launch.assert_not_called()


@pytest.mark.parametrize("no_launch", [False, True])
def test_installer_dashboard_launch(tmp_path, no_launch):
    installer = Path(__file__).resolve().parents[1] / "install.sh"
    (tmp_path / "dayvault").mkdir()
    (tmp_path / "pyproject.toml").touch()
    launcher = tmp_path / ".venv" / "bin" / "dayvault"
    launcher.parent.mkdir(parents=True)
    launcher.write_text('#!/bin/bash\nprintf "dayvault arg: %s\\n" "$@"\n')
    launcher.chmod(0o755)
    shell_stubs = tmp_path / "shell-stubs"
    shell_stubs.write_text("uname() { echo Darwin; }\nuv() { return 0; }\n")

    result = subprocess.run(
        ["bash", str(installer)],
        cwd=tmp_path,
        env={
            **os.environ,
            "BASH_ENV": str(shell_stubs),
            "PYTHON": sys.executable,
            "DAYVAULT_INSTALL_DIR": str(tmp_path),
            "DAYVAULT_BIN_DIR": str(tmp_path / "bin"),
            "DAYVAULT_NO_LAUNCH": str(int(no_launch)),
        },
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert (tmp_path / "bin" / "dayvault").resolve() == launcher.resolve()
    if no_launch:
        assert "Installation complete." in result.stdout
        assert "Opening DayVault in your browser..." not in result.stdout
        assert "dayvault arg:" not in result.stdout
    else:
        assert result.stdout.splitlines()[-3:] == [
            "Opening DayVault in your browser...",
            "dayvault arg: web",
            "dayvault arg: --open",
        ]
