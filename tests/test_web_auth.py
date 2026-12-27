"""
Tests for beginner onboarding flows:
- Smart Telegram API key parsing and default key resolution
- In-browser Telegram QR / Phone + OTP / 2FA auth manager
- In-browser Apple iCloud Photos + 2FA auth manager
- Loopback HTTP endpoints for Telegram auth, iCloud auth, and LaunchAgent controls
- Installer & macOS app bundler scripts
"""

import asyncio
import http.client
import json
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from telethon.errors import SessionPasswordNeededError

from dayvault.events import EventBus
from dayvault.icloud import ICloudAuthError
from dayvault.keychain import get_default_telegram_credentials, parse_telegram_credentials_blob
from dayvault.settings import SettingsStore
from dayvault.tracker import UploadTracker
from dayvault.web_auth import ICloudWebAuthManager, TelegramWebAuthManager, render_qr_data_uri
from dayvault.web_server import WebApp, WebServer


class _FakeCoordinator:
    def is_running(self):
        return False

    def snapshot(self):
        return {
            "state": "idle",
            "active": False,
            "engine": {
                "telegram_connected": True,
                "telegram_account": "tester",
                "icloud_authenticated": True,
            },
        }


class _FakeScheduler:
    def snapshot(self):
        return {"running": True, "auto_sync_enabled": False, "schedule": "hourly"}

    def prompt_wake(self):
        pass


class _FakeMonitor:
    def get_power_snapshot(self):
        return {"source": "AC", "battery_percent": 100, "charging": True, "available": True}

    def get_network_status(self, force=False):
        return "online"

    def get_disk_status(self, path):
        return {"available": True, "free_bytes": 10**10, "total_bytes": 10**11}

    def staging_status(self, path):
        return {"size_bytes": 0, "file_count": 0, "state": "clean"}


class _FakeNotifier:
    def test(self):
        return {"ok": True, "error": None}


def test_parse_telegram_credentials_blob_variants():
    api_id, api_hash = parse_telegram_credentials_blob(
        "App api_id: 12345678\nApp api_hash: 0123456789abcdef0123456789abcdef"
    )
    assert api_id == 12345678
    assert api_hash == "0123456789abcdef0123456789abcdef"

    raw_id, raw_hash = parse_telegram_credentials_blob(
        "9876543  ABCDEF0123456789ABCDEF0123456789"
    )
    assert raw_id == 9876543
    assert raw_hash == "abcdef0123456789abcdef0123456789"

    empty_id, empty_hash = parse_telegram_credentials_blob("not valid keys")
    assert empty_id is None
    assert empty_hash is None


def test_get_default_telegram_credentials_from_env(monkeypatch):
    monkeypatch.setenv("DAYVAULT_DEFAULT_API_ID", "2468135")
    monkeypatch.setenv("DAYVAULT_DEFAULT_API_HASH", "0123456789abcdef0123456789abcdef")
    creds = get_default_telegram_credentials()
    assert creds == (2468135, "0123456789abcdef0123456789abcdef")


def test_render_qr_data_uri_produces_png_data_url():
    uri = render_qr_data_uri("tg://login?token=example-token")
    assert uri.startswith("data:image/png;base64,")
    assert len(uri) > 64


class _FakeQRLogin:
    def __init__(self, wait_exc=None):
        self.url = "tg://login?token=abc123"
        self.wait_exc = wait_exc

    async def wait(self, timeout=30.0):
        if self.wait_exc is not None:
            raise self.wait_exc
        return True

    async def recreate(self):
        self.url = "tg://login?token=refreshed"


class _FakeInnerTelethon:
    def __init__(self, *, qr_wait_exc=None):
        self.qr_wait_exc = qr_wait_exc
        self.sent_phones = []
        self.sign_ins = []

    async def qr_login(self):
        return _FakeQRLogin(wait_exc=self.qr_wait_exc)

    async def send_code_request(self, phone):
        self.sent_phones.append(phone)

    async def sign_in(self, phone=None, code=None, password=None):
        self.sign_ins.append({"phone": phone, "code": code, "password": password})


class _FakeDayVaultClient:
    def __init__(self, *, authorized=False, qr_wait_exc=None):
        self._authorized = authorized
        self.client = _FakeInnerTelethon(qr_wait_exc=qr_wait_exc)
        self.pings = []
        self.disconnected = False

    async def connect(self):
        return self._authorized

    async def get_saved_messages_destination(self):
        return {"username": "alice_tg", "first_name": "Alice"}

    async def send_verification_ping(self, message):
        self.pings.append(message)

    async def disconnect(self):
        self.disconnected = True


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_telegram_web_auth_qr_with_2fa_password():
    events = EventBus(history_size=50)
    mgr = TelegramWebAuthManager()
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    fake_client = _FakeDayVaultClient(
        authorized=False,
        qr_wait_exc=SessionPasswordNeededError(request=None),
    )

    try:
        with patch("dayvault.web_auth.get_stored_api_id", return_value=123456), \
             patch("dayvault.web_auth.get_stored_api_hash", return_value="0123456789abcdef0123456789abcdef"), \
             patch("dayvault.web_auth.enforce_session_permissions"), \
             patch("dayvault.web_auth.audit_session_permissions"):
            mgr.start_qr(
                loop,
                events,
                client_factory=lambda _id, _h: fake_client,
                send_ping=True,
            )
            assert _wait_until(lambda: mgr.snapshot()["state"] == "needs_password")

            snap = mgr.submit_password(loop, events, "my-secret-2fa")
            assert snap["state"] == "completed"
            assert snap["account"] == "@alice_tg"
            assert fake_client.client.sign_ins[-1]["password"] == "my-secret-2fa"
            assert len(fake_client.pings) == 1
            assert fake_client.disconnected is True
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
        loop.close()


def test_telegram_web_auth_phone_and_code():
    events = EventBus(history_size=50)
    mgr = TelegramWebAuthManager()
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    fake_client = _FakeDayVaultClient(authorized=False)

    try:
        with patch("dayvault.web_auth.get_stored_api_id", return_value=123456), \
             patch("dayvault.web_auth.get_stored_api_hash", return_value="0123456789abcdef0123456789abcdef"), \
             patch("dayvault.web_auth.enforce_session_permissions"), \
             patch("dayvault.web_auth.audit_session_permissions"):
            mgr.start_phone(
                loop,
                events,
                "+1 415 555 0199",
                client_factory=lambda _id, _h: fake_client,
            )
            assert _wait_until(lambda: mgr.snapshot()["state"] == "needs_code")
            assert fake_client.client.sent_phones == ["+14155550199"]

            snap = mgr.submit_code(loop, events, "12345")
            assert snap["state"] == "completed"
            assert snap["account"] == "@alice_tg"
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
        loop.close()


def test_icloud_web_auth_2fa_and_invalid_password_cleanup():
    events = EventBus(history_size=50)
    mgr = ICloudWebAuthManager()

    fake_icloud = MagicMock()
    fake_icloud.begin_auth.return_value = {"state": "needs_2fa"}

    with patch("dayvault.web_auth.store_apple_credentials") as mock_store, \
         patch("dayvault.web_auth.clear_apple_credentials") as mock_clear:
        mgr.start(
            events,
            apple_id="user@example.com",
            password="good-password",
            manager_factory=lambda _aid: fake_icloud,
        )
        assert _wait_until(lambda: mgr.snapshot()["state"] == "needs_2fa")
        mock_store.assert_called_once_with("user@example.com", "good-password")

        snap = mgr.submit_2fa(events, "123 456")
        fake_icloud.submit_2fa_code.assert_called_once_with("123456")
        assert snap["state"] == "completed"

        # Invalid password should clear saved Apple credentials
        bad_icloud = MagicMock()
        bad_icloud.begin_auth.side_effect = ICloudAuthError("Invalid email/password combination.")
        mgr.start(
            events,
            apple_id="user@example.com",
            password="wrong-password",
            manager_factory=lambda _aid: bad_icloud,
        )
        assert _wait_until(lambda: mgr.snapshot()["state"] == "failed")
        mock_clear.assert_called_once()
        assert "Invalid Apple ID or password" in (mgr.snapshot()["error"] or "")


@pytest.fixture
def auth_web_server(tmp_path):
    tracker = UploadTracker(db_path=tmp_path / "dayvault.db")
    settings = SettingsStore(path=tmp_path / "settings.json")
    events = EventBus(history_size=50)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    app = WebApp(
        tracker=tracker,
        settings=settings,
        events=events,
        coordinator=_FakeCoordinator(),
        scheduler=_FakeScheduler(),
        monitor=_FakeMonitor(),
        notifier=_FakeNotifier(),
        staging_dir=tmp_path / "staging",
        loop=loop,
    )
    server = WebServer(app, host="127.0.0.1", port=0, lock_path=tmp_path / "web.lock")
    host, port = server.start()
    try:
        yield host, port, app
    finally:
        server.stop()
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
        loop.close()
        tracker.close()


def _http_json(host, port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection(host, port, timeout=5)
    req_headers = dict(headers or {})
    raw = None
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
        req_headers.setdefault("Content-Length", str(len(raw)))
    conn.request(method, path, body=raw, headers=req_headers)
    resp = conn.getresponse()
    payload = json.loads(resp.read().decode("utf-8"))
    conn.close()
    return resp.status, payload


def test_http_telegram_keys_endpoint_and_origin_guard(auth_web_server):
    host, port, _app = auth_web_server
    secret_hash = "0123456789abcdef0123456789abcdef"

    # Cross-site POST must be blocked by Origin guard
    status, _ = _http_json(
        host,
        port,
        "POST",
        "/api/auth/telegram/keys",
        body={"raw_text": f"1234567 {secret_hash}"},
        headers={"Origin": "https://evil.example"},
    )
    assert status == 403

    with patch("dayvault.web_auth.store_credentials") as mock_store, \
         patch("dayvault.web_auth.get_stored_api_id", return_value=1234567), \
         patch("dayvault.web_auth.get_stored_api_hash", return_value=secret_hash):
        status, payload = _http_json(
            host,
            port,
            "POST",
            "/api/auth/telegram/keys",
            body={"raw_text": f"App api_id: 1234567\nApp api_hash: {secret_hash}"},
        )

    assert status == 200
    assert payload["ok"] is True
    assert payload["saved"] is True
    assert secret_hash not in json.dumps(payload)
    mock_store.assert_called_once_with(1234567, secret_hash)


def test_http_daemon_endpoints(auth_web_server):
    host, port, _app = auth_web_server

    with patch("dayvault.daemon.agent_status", return_value={"installed": False, "loaded": False, "running": False}), \
         patch("dayvault.daemon.executable_available", return_value=True):
        status, payload = _http_json(host, port, "GET", "/api/daemon/status")
    assert status == 200
    assert payload["installed"] is False
    assert payload["executable_available"] is True

    with patch("dayvault.daemon.install_agent", return_value={"plist": "/tmp/test.plist", "logs": "/tmp/logs"}) as mock_install, \
         patch("dayvault.daemon.agent_status", return_value={"installed": True, "loaded": True, "running": True}):
        status, payload = _http_json(host, port, "POST", "/api/daemon/install", body={})
    assert status == 200
    assert payload["installed"] is True
    mock_install.assert_called_once_with(port=port, force=True)

    with patch("dayvault.daemon.uninstall_agent", return_value={"removed": True}) as mock_uninstall, \
         patch("dayvault.daemon.agent_status", return_value={"installed": False, "loaded": False, "running": False}):
        status, payload = _http_json(host, port, "POST", "/api/daemon/uninstall", body={})
    assert status == 200
    assert payload["installed"] is False
    mock_uninstall.assert_called_once()


def test_installer_and_bundler_scripts_exist_and_executable():
    root = Path(__file__).resolve().parent.parent
    for rel in ("install.sh", "setup.sh", "packaging/build_app.sh"):
        script = root / rel
        assert script.exists(), f"{rel} missing"
        assert script.stat().st_mode & 0o111, f"{rel} not executable"
