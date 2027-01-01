"""
Tests for dayvault.setup_wizard and setup.sh bootstrap script.
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from dayvault.setup_wizard import run_setup_wizard
from dayvault.sources.usb_source import USB_TOOLCHAIN_MESSAGE


def _inputs(answers):
    iterator = iter(answers)
    return lambda _prompt="": next(iterator, "")


def test_setup_wizard_skips_configured_accounts_and_finishes():
    """Already-authenticated Telegram + iCloud should not re-prompt when declined."""
    with patch("dayvault.setup_wizard.enforce_session_permissions"), \
         patch(
             "dayvault.setup_wizard.audit_session_permissions",
             return_value={"overall_secure": True},
         ), \
         patch(
             "dayvault.setup_wizard._check_existing_telegram",
             return_value={"username": "alice", "name": "Alice"},
         ), \
         patch("dayvault.setup_wizard._check_existing_icloud", return_value=True), \
         patch("dayvault.setup_wizard.run_setup_and_auth", new=AsyncMock()) as mock_tg_auth:
        code = run_setup_wizard(
            open_browser=False,
            input_fn=_inputs(["n", "n", "3"]),
        )

    assert code == 0
    mock_tg_auth.assert_not_called()


def test_setup_wizard_authenticates_missing_telegram_and_icloud_and_starts_web():
    """Fresh setup runs Telegram auth, iCloud auth, and invokes start_web_fn on choice 1."""
    mock_mgr = MagicMock()
    mock_start_web = MagicMock()

    with patch("dayvault.setup_wizard.enforce_session_permissions"), \
         patch(
             "dayvault.setup_wizard.audit_session_permissions",
             return_value={"overall_secure": True},
         ), \
         patch("dayvault.setup_wizard._check_existing_telegram", return_value=None), \
         patch("dayvault.setup_wizard._check_existing_icloud", return_value=False), \
         patch("dayvault.setup_wizard.run_setup_and_auth", new=AsyncMock()) as mock_tg_auth, \
         patch("dayvault.setup_wizard.ICloudPhotosManager", return_value=mock_mgr):
        code = run_setup_wizard(
            port=8099,
            open_browser=False,
            input_fn=_inputs(["y", "1"]),
            start_web_fn=mock_start_web,
        )

    assert code == 0
    mock_tg_auth.assert_awaited_once_with(send_ping=True)
    mock_mgr.authenticate.assert_called_once_with(interactive=True)
    mock_start_web.assert_called_once_with(8099, False)


def test_setup_wizard_installs_daemon_on_choice_2():
    """Choice 2 installs and loads the macOS LaunchAgent on the selected port."""
    with patch("dayvault.setup_wizard.enforce_session_permissions"), \
         patch(
             "dayvault.setup_wizard.audit_session_permissions",
             return_value={"overall_secure": True},
         ), \
         patch(
             "dayvault.setup_wizard._check_existing_telegram",
             return_value={"username": "alice"},
         ), \
         patch("dayvault.setup_wizard._check_existing_icloud", return_value=True), \
         patch(
             "dayvault.setup_wizard.install_agent",
             return_value={"plist": "/tmp/com.dayvault.web.plist", "logs": "/tmp/logs"},
         ) as mock_install:
        code = run_setup_wizard(
            port=8123,
            open_browser=False,
            input_fn=_inputs(["n", "n", "2"]),
        )

    assert code == 0
    mock_install.assert_called_once_with(port=8123, force=True)


def test_usb_setup_reports_missing_tools_before_authentication(capsys):
    with (
        patch("dayvault.setup_wizard.enforce_session_permissions"),
        patch("dayvault.setup_wizard.UsbPhotosManager.setup_issue", return_value=USB_TOOLCHAIN_MESSAGE),
        patch("dayvault.setup_wizard._setup_telegram") as telegram,
        patch("dayvault.setup_wizard.SettingsStore") as store,
    ):
        assert run_setup_wizard(media_source="usb", open_browser=False) == 1

    telegram.assert_not_called()
    store.assert_not_called()
    assert "xcode-select --install" in capsys.readouterr().err


def test_usb_setup_saves_the_source_and_skips_icloud():
    with (
        patch("dayvault.setup_wizard.enforce_session_permissions"),
        patch("dayvault.setup_wizard.audit_session_permissions", return_value={"overall_secure": True}),
        patch("dayvault.setup_wizard.UsbPhotosManager.setup_issue", return_value=None),
        patch("dayvault.setup_wizard._setup_telegram", return_value=True),
        patch("dayvault.setup_wizard.SettingsStore") as store,
        patch("dayvault.setup_wizard._setup_icloud") as icloud,
    ):
        assert run_setup_wizard(media_source="usb", open_browser=False, input_fn=_inputs(["3"])) == 0

    store.return_value.update.assert_called_once_with({"media_source": "usb"})
    icloud.assert_not_called()


def test_setup_script_exists_and_is_executable():
    """setup.sh should exist at repo root and carry executable permissions."""
    script = Path(__file__).resolve().parent.parent / "setup.sh"
    assert script.exists()
    assert script.stat().st_mode & 0o111


def test_setup_wizard_gphotos_installs_chromium_when_missing():
    """If Google Photos lacks a local browser binary, wizard offers Playwright install and retries."""
    from dayvault.sources.gphotos_source import GooglePhotosError

    mock_mgr = MagicMock()
    mock_mgr.authenticate.side_effect = [
        GooglePhotosError("No compatible browser found. Run: python -m playwright install chromium"),
        True,
    ]
    mock_start_web = MagicMock()

    with patch("dayvault.setup_wizard.enforce_session_permissions"), \
         patch(
             "dayvault.setup_wizard.audit_session_permissions",
             return_value={"overall_secure": True},
         ), \
         patch("dayvault.setup_wizard._check_existing_telegram", return_value={"username": "alice"}), \
         patch("dayvault.setup_wizard._check_existing_gphotos", return_value=False), \
         patch("dayvault.setup_wizard.GooglePhotosManager", return_value=mock_mgr), \
         patch("dayvault.setup_wizard._install_playwright_chromium", return_value=True) as mock_install_pw, \
         patch("dayvault.setup_wizard.SettingsStore"):
        code = run_setup_wizard(
            port=8099,
            open_browser=False,
            media_source="gphotos",
            input_fn=_inputs(["n", "y", "y", "1"]),
            start_web_fn=mock_start_web,
        )

    assert code == 0
    mock_install_pw.assert_called_once()
    assert mock_mgr.authenticate.call_count == 2
    mock_start_web.assert_called_once_with(8099, False)
