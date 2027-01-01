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
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyicloud.exceptions import PyiCloudAPIResponseException
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
)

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
        assert mgr.snapshot()["invalid_credentials"] is True
        assert mgr.snapshot()["error"] == "Apple ID or password didn't match."


def test_icloud_web_auth_throttle_reports_and_enforces_retry_deadline(monkeypatch):
    events = EventBus()
    manager = ICloudWebAuthManager()
    provider = MagicMock()
    throttled = ICloudAuthError("Failed to initiate Apple sign-in")
    throttled.__cause__ = PyiCloudAPIResponseException("Service unavailable", "-900007")
    provider.begin_auth.side_effect = [throttled, {"state": "needs_2fa"}]
    factory = MagicMock(return_value=provider)
    now = 1000
    monkeypatch.setattr("dayvault.web_auth.time.time", lambda: now)
    monkeypatch.setattr("dayvault.web_auth.icloud_readiness", lambda: {})
    clear_credentials = MagicMock()
    monkeypatch.setattr("dayvault.web_auth.clear_apple_credentials", clear_credentials)
    monkeypatch.setattr("dayvault.web_auth.store_apple_credentials", MagicMock())

    def start():
        return manager.start(
            events, apple_id="user@example.com", password="password", manager_factory=factory
        )

    start()
    assert _wait_until(lambda: manager.snapshot()["state"] == "failed")
    assert manager.snapshot()["retry_at"] == 1120
    assert manager.snapshot()["invalid_credentials"] is False
    assert start()["state"] == "failed"
    factory.assert_called_once()
    clear_credentials.assert_not_called()

    now = 1120
    start()
    assert _wait_until(lambda: manager.snapshot()["state"] == "needs_2fa")
    assert manager.snapshot()["retry_at"] is None


@pytest.mark.parametrize(
    ("exception", "state", "message"),
    [
        (PhoneCodeInvalidError(None), "needs_code",
         "That code didn't match. Please check Telegram or your SMS and try again."),
        (PhoneCodeExpiredError(None), "failed",
         "That code expired. Click 'Send Code' to get a fresh one."),
        (FloodWaitError(None, capture=12), "needs_code",
         "Too many attempts. Please wait 12 seconds and try again."),
    ],
)
def test_telegram_code_errors_keep_the_correct_retry_path(auth_web_server, monkeypatch, exception, state, message):
    host, port, _app = auth_web_server
    client = _FakeDayVaultClient()
    client.client.sign_in = AsyncMock(side_effect=exception)
    monkeypatch.setattr("dayvault.web_auth.DayVaultTelegramClient", lambda **kwargs: client)
    monkeypatch.setattr("dayvault.web_auth.telegram_readiness", lambda: {"has_keys": True})
    monkeypatch.setattr("dayvault.web_auth.TelegramWebAuthManager._resolve_api_keys", lambda self: (12345, "fake"))

    prefix = "/api/auth/telegram"
    assert _http_json(host, port, "POST", f"{prefix}/phone", {"phone": "+14155550123"})[0] == 202
    assert _wait_until(lambda: _http_json(host, port, "GET", f"{prefix}/status")[1]["state"] == "needs_code")
    status, snap = _http_json(host, port, "POST", f"{prefix}/code", {"code": "12345"})
    assert status == 200
    assert snap["state"] == state
    assert snap["error"] == message
    assert client.client.flood_sleep_threshold == 0
    assert client.disconnected is (state == "failed")


@pytest.fixture
def auth_web_server(tmp_path, monkeypatch):
    monkeypatch.setattr("dayvault.sources.gphotos_source.DEFAULT_GPHOTOS_SESSION_DIR", tmp_path / "gphotos")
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


@pytest.fixture
def auth_browser(auth_web_server):
    playwright = pytest.importorskip("playwright.sync_api")
    host, port, app = auth_web_server
    with playwright.sync_playwright() as driver:
        chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        if chrome.exists():
            browser = driver.chromium.launch(executable_path=str(chrome))
        elif Path(driver.chromium.executable_path).is_file():
            browser = driver.chromium.launch()
        else:
            pytest.skip("Chrome or Playwright Chromium is required for browser auth tests")
        try:
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            yield page, playwright.expect, f"http://{host}:{port}", app
            assert errors == []
        finally:
            browser.close()


@pytest.mark.parametrize("code_length", [5, 6, None])
def test_browser_telegram_qr_refresh_and_phone_fallback(auth_browser, monkeypatch, code_length):
    page, expect, url, app = auth_browser
    app.settings.update({"display_name": "Alex", "onboarding_completed": True})
    monkeypatch.setattr("dayvault.web_auth.QR_STEP_SECONDS", 2)
    monkeypatch.setattr("dayvault.web_auth.telegram_readiness", lambda: {"has_keys": True})
    monkeypatch.setattr("dayvault.web_auth.TelegramWebAuthManager._resolve_api_keys", lambda self: (12345, "fake"))
    monkeypatch.setattr("dayvault.web_auth.enforce_session_permissions", lambda: None)
    monkeypatch.setattr("dayvault.web_auth.audit_session_permissions", lambda: None)

    qr = _FakeQRLogin()

    async def wait_for_scan(timeout):
        await asyncio.sleep(timeout)
        raise asyncio.TimeoutError

    qr.wait = wait_for_scan
    qr_client = _FakeDayVaultClient()
    qr_client.client.qr_login = AsyncMock(return_value=qr)
    phone_client = _FakeDayVaultClient()
    send_code_request = phone_client.client.send_code_request

    async def send_sized_code(phone):
        await send_code_request(phone)
        if code_length is not None:
            return SimpleNamespace(type=SimpleNamespace(length=code_length))

    phone_client.client.send_code_request = send_sized_code
    phone_client.client.sign_in = AsyncMock(side_effect=[
        PhoneCodeInvalidError(None),
        SessionPasswordNeededError(None),
        PasswordHashInvalidError(None),
        None,
    ])
    clients = iter([qr_client, phone_client])
    monkeypatch.setattr("dayvault.web_auth.DayVaultTelegramClient", lambda **kwargs: next(clients))

    requests = []
    page.on("request", lambda request: requests.append(request.url) if request.method == "POST" else None)
    page.goto(url)
    page.locator("#connectTelegramBtn").click()
    expect(page.locator("#tgQrImg")).to_be_visible()
    expect(page.locator("#tgQrStatusText")).to_contain_text("Refreshes in")
    first_qr = page.locator("#tgQrImg").get_attribute("src")
    expect(page.locator("#tgQrImg")).not_to_have_attribute("src", first_qr)
    assert requests.count(f"{url}/api/auth/telegram/qr") == 1
    expect(page.locator("#tgKeysSection")).to_be_hidden()

    page.locator("#showTgPhoneBtn").click()
    expect(page.locator("#tgQrBox")).to_be_hidden()
    expect(page.locator("#tgPhoneInput")).to_be_focused()
    page.locator("#tgPhoneInput").fill("+977 9812345678")
    page.locator("#sendTgPhoneBtn").click()
    code_input = page.locator("#tgCodeInput")
    expect(code_input).to_be_focused()
    code_label = f"{code_length}-digit Telegram code" if code_length else "Telegram verification code"
    expect(code_input).to_have_attribute("placeholder", code_label)
    wrong_code = "012345"[:code_length]
    code_input.fill(f"{wrong_code[:3]} {wrong_code[3:]}")
    if code_length is None:
        assert requests.count(f"{url}/api/auth/telegram/code") == 0
        code_input.press("Enter")
    expect(page.locator("#tgAuthFeedback")).to_contain_text("That code didn't match.")
    expect(code_input).to_be_focused()
    assert requests.count(f"{url}/api/auth/telegram/code") == 1
    assert phone_client.client.sign_in.await_args.kwargs["code"] == wrong_code

    correct_code = "543210"[:code_length]
    code_input.fill(correct_code)
    if code_length is None:
        code_input.press("Enter")
    expect(page.locator("#tgPasswordInput")).to_be_focused()
    assert phone_client.client.sign_in.await_args.kwargs["code"] == correct_code
    page.locator("#tgPasswordInput").fill("wrong")
    page.locator("#verifyTgPasswordBtn").click()
    expect(page.locator("#tgAuthFeedback")).to_contain_text("Incorrect Telegram 2FA password.")
    page.locator("#tgPasswordInput").fill("correct")
    page.locator("#tgPasswordInput").press("Enter")
    expect(page.locator("#tgAuthFeedback")).to_contain_text("Connected to Telegram")
    assert app.telegram_auth.snapshot()["state"] == "completed"
    assert qr_client.disconnected
    assert phone_client.client.sent_phones == ["+9779812345678"]


def test_browser_google_empty_backup_explains_cutoff_and_can_include_existing(auth_browser, monkeypatch):
    page, expect, url, app = auth_browser
    app.settings.update({
        "display_name": "Alex", "onboarding_completed": True, "media_source": "gphotos",
        "media_source_chosen": True, "gphotos_sync_after": "2026-12-30T10:00:00+00:00",
    })
    current = {
        "state": "completed", "last_status": "completed", "items_uploaded": 0,
        "engine": {"gphotos_authenticated": True, "telegram_connected": True},
    }
    monkeypatch.setattr(app.coordinator, "snapshot", current.copy)

    async def start(**_kwargs):
        assert app.settings.get()["gphotos_include_older"] is True
        current["items_uploaded"] = 1
        return current.copy()

    start_backup = AsyncMock(side_effect=start)
    monkeypatch.setattr(app.coordinator, "request_start", start_backup, raising=False)
    page.goto(url)
    expect(page.locator("#heroHeading")).to_have_text("No items backed up")
    expect(page.locator("#heroSubtitle")).to_contain_text("Include existing Google Photos")
    scope = page.get_by_role("checkbox", name="Include existing Google Photos")
    expect(scope).not_to_be_checked()
    with page.expect_response(lambda response: response.request.method == "PATCH" and response.ok):
        scope.check()
    expect(scope).to_be_checked()
    assert app.settings.get()["gphotos_include_older"] is True
    assert app.settings.get()["auto_sync_enabled"] is False
    start_backup.assert_not_awaited()
    page.get_by_role("button", name="Back Up Now").click()
    expect(page.locator("#heroHeading")).to_have_text("Your backup is up to date")
    start_backup.assert_awaited_once()


def test_browser_icloud_recovers_from_bad_credentials_and_throttling(auth_browser, monkeypatch):
    from types import SimpleNamespace

    page, expect, url, app = auth_browser
    app.settings.update({"display_name": "Alex", "onboarding_completed": True})
    now = time.time()
    monkeypatch.setattr("dayvault.web_auth.time", SimpleNamespace(time=lambda: now))
    provider = MagicMock()
    provider.begin_auth.side_effect = [
        ICloudAuthError("Invalid email/password combination."),
        ICloudAuthError("Apple returned 503 (-900007)"),
        {"state": "needs_2fa"},
    ]
    provider.submit_2fa_code.side_effect = [ICloudAuthError("Code was rejected."), None]
    monkeypatch.setattr("dayvault.web_auth.ICloudPhotosManager", lambda **kwargs: provider)
    monkeypatch.setattr("dayvault.web_auth.icloud_readiness", lambda: {})
    monkeypatch.setattr("dayvault.web_auth.store_apple_credentials", MagicMock())
    monkeypatch.setattr("dayvault.web_auth.clear_apple_credentials", MagicMock())

    page.clock.install()
    page.goto(url)
    page.locator("#connectIcloudBtn").click()
    expect(page.locator("#icAppleIdInput")).to_be_focused()
    page.locator("#icAppleIdInput").fill("user@example.com")
    password = page.locator("#icPasswordInput")
    password.fill("wrong")
    password.press("Enter")
    expect(page.locator("#icAuthFeedback")).to_have_text("Apple ID or password didn't match.")
    expect(password).to_have_value("")
    expect(password).to_be_focused()

    password.fill("correct")
    page.locator("#startIcAuthBtn").click()
    expect(page.locator("#icRetryCountdown")).to_have_text(re.compile(r"Try again in [12]:\d{2}\."))
    expect(page.locator("#startIcAuthBtn")).to_be_disabled()
    now += 121
    page.clock.fast_forward(121000)
    expect(page.locator("#startIcAuthBtn")).to_be_enabled()

    password.fill("correct")
    page.locator("#startIcAuthBtn").click()
    code = page.locator("#ic2faInput")
    expect(code).to_be_focused()
    code.fill("123 456")
    expect(page.locator("#icAuthFeedback")).to_have_text("Code was rejected.")
    provider.submit_2fa_code.assert_called_once_with("123456")
    expect(code).to_be_focused()
    code.fill("654321")
    expect(page.locator("#icAuthFeedback")).to_contain_text("Apple 2FA verified.")
    assert app.icloud_auth.snapshot()["state"] == "completed"


def test_browser_icloud_legacy_verification_preserves_device_choice(auth_browser, monkeypatch):
    page, expect, url, app = auth_browser
    app.settings.update({"display_name": "Alex", "onboarding_completed": True})
    provider = MagicMock()
    provider.begin_auth.return_value = {
        "state": "needs_2sa",
        "devices": [{"index": 0, "name": "Home"}, {"index": 1, "name": "Mobile"}],
    }
    monkeypatch.setattr("dayvault.web_auth.ICloudPhotosManager", lambda **kwargs: provider)
    monkeypatch.setattr("dayvault.web_auth.icloud_readiness", lambda: {})
    monkeypatch.setattr("dayvault.web_auth.store_apple_credentials", MagicMock())

    page.goto(url)
    page.locator("#connectIcloudBtn").click()
    page.locator("#icAppleIdInput").fill("user@example.com")
    page.locator("#icPasswordInput").fill("correct")
    page.locator("#startIcAuthBtn").click()
    select = page.locator("#ic2saDeviceSelect")
    expect(select).to_be_focused()
    select.select_option("1")
    page.locator("#sendIc2saBtn").click()
    code = page.locator("#ic2saCodeInput")
    expect(code).to_be_focused()
    expect(select).to_have_value("1")
    code.fill("9876")
    page.locator("#verifyIc2saBtn").click()
    expect(page.locator("#icAuthFeedback")).to_contain_text("Apple 2SA verified.")
    provider.send_2sa_code.assert_called_once_with(1)
    provider.submit_2sa_code.assert_called_once_with(1, "9876")
    assert app.icloud_auth.snapshot()["state"] == "completed"


@pytest.mark.parametrize("use_sse", [True, False])
def test_browser_google_sign_in_feedback_and_retry(auth_browser, monkeypatch, use_sse):
    from dayvault.sources.gphotos_source import GooglePhotosAuthError

    page, expect, url, app = auth_browser
    app.settings.update({"display_name": "Alex"})
    monkeypatch.setattr("dayvault.web_auth.icloud_readiness", lambda: {})
    monkeypatch.setattr(app.coordinator, "snapshot", lambda: {"state": "idle", "engine": {}})
    finish = threading.Event()
    retry = threading.Event()
    connected = threading.Event()
    calls = []

    class FakeGooglePhotos:
        def authenticate(self, interactive=False):
            calls.append(interactive)
            if len(calls) == 1:
                finish.wait(20)
                raise GooglePhotosAuthError("Google Photos sign-in window was closed before completing.")
            if not retry.wait(20):
                raise GooglePhotosAuthError("Test sign-in did not finish.")
            connected.set()
            return True

        def _profile_has_cookies(self):
            return connected.is_set()

        def close(self):
            pass

    monkeypatch.setattr("dayvault.sources.gphotos_source.GooglePhotosManager", FakeGooglePhotos)
    if not use_sse:
        page.route("**/api/events", lambda route: route.abort())

    page.clock.install()
    page.goto(url)
    expect(page.locator("#setupPhotosHeading")).to_be_visible()
    button = page.locator("#connectGphotosBtn")
    button.click()
    try:
        expect(button).to_be_disabled()
        expect(page.locator("#gphotosAuthSpinner")).to_be_visible()
        expect(page.locator("#gphotosAuthMessage")).to_contain_text("Sign in to your Google account there.")
        expect(page.locator("#gphotosAuthHelp")).to_be_hidden()
        page.clock.fast_forward(16000)
        expect(page.locator("#gphotosAuthHelp")).to_contain_text("bring the sign-in window forward")

        if use_sse:
            # Keep the fallback interval from firing while the provider finishes.
            page.clock.pause_at(page.evaluate("Date.now() + 200"))
        finish.set()
        expect(button).to_have_text("Retry Google Photos")
        expect(page.locator("#gphotosAuthMessage")).to_contain_text("window was closed")
        button.click()
        expect(button).to_be_disabled()
        retry.set()
        expect(button).to_have_text("Reconnect Google Photos")
        expect(page.locator("#gphotosAccountStatus")).to_have_text("Connected")
        expect(page.locator("#gphotosAuthStatus")).to_be_hidden()
        expect(page.locator("#setupToTelegramBtn")).to_be_enabled()
        assert app.settings.get()["media_source"] == "gphotos"
        assert calls == [True, True]
    finally:
        finish.set()
        retry.set()


def test_browser_setup_resumes_and_requires_explicit_auto_backup(auth_browser, monkeypatch):
    page, expect, url, app = auth_browser
    monkeypatch.setattr("dayvault.web_auth.telegram_readiness", lambda: {"has_keys": True})
    monkeypatch.setattr("dayvault.web_auth.TelegramWebAuthManager._resolve_api_keys", lambda self: (12345, "fake"))
    monkeypatch.setattr("dayvault.web_auth.enforce_session_permissions", lambda: None)
    monkeypatch.setattr("dayvault.web_auth.audit_session_permissions", lambda: None)
    monkeypatch.setattr("dayvault.web_auth.icloud_readiness", lambda: {})
    monkeypatch.setattr("dayvault.web_auth.store_apple_credentials", MagicMock())

    provider = MagicMock()
    provider.begin_auth.return_value = {"state": "needs_2fa"}
    monkeypatch.setattr("dayvault.web_auth.ICloudPhotosManager", lambda **kwargs: provider)

    scanned = threading.Event()
    qr = _FakeQRLogin()

    async def wait_for_scan(timeout):
        if not await asyncio.to_thread(scanned.wait, timeout):
            raise asyncio.TimeoutError

    qr.wait = wait_for_scan
    telegram_client = _FakeDayVaultClient()
    telegram_client.client.qr_login = AsyncMock(return_value=qr)
    monkeypatch.setattr("dayvault.web_auth.DayVaultTelegramClient", lambda **kwargs: telegram_client)

    def snapshot():
        return {
            "state": "idle",
            "engine": {
                "icloud_authenticated": app.icloud_auth.snapshot()["state"] == "completed",
                "telegram_connected": app.telegram_auth.snapshot()["state"] == "completed",
                "telegram_account": app.telegram_auth.snapshot()["account"],
            },
        }

    monkeypatch.setattr(app.coordinator, "snapshot", snapshot)
    requests = []
    page.on("request", lambda request: requests.append((request.method, request.url)))

    page.goto(url)
    expect(page.get_by_role("heading", name="Welcome to DayVault")).to_be_visible()
    expect(page.locator("#appHeader")).to_be_hidden()
    page.locator("#setupNameInput").fill(" <Alex> ")
    page.locator("#setupNameInput").press("Enter")
    expect(page.locator("#setupPhotosHeading")).to_have_text("Hi <Alex>, where are your photos?")
    page.reload()
    expect(page.locator("#setupPhotosHeading")).to_be_visible()
    expect(page.locator("#setupToTelegramBtn")).to_be_disabled()
    page.get_by_role("button", name="Skip for now").click()
    expect(page.locator("#syncNowBtn")).to_be_disabled()
    expect(page.locator("#resumeSetupBtn")).to_be_visible()
    assert not app.settings.get()["onboarding_completed"]
    page.locator("#resumeSetupBtn").click()
    page.locator("#connectIcloudBtn").click()
    page.locator("#icAppleIdInput").fill("user@example.com")
    page.locator("#icPasswordInput").fill("test-password")
    page.locator("#icPasswordInput").press("Enter")
    page.locator("#ic2faInput").fill("123 456")
    expect(page.locator("#icloudAccountStatus")).to_have_text("Connected")
    provider.submit_2fa_code.assert_called_once_with("123456")
    try:
        page.locator("#setupToTelegramBtn").click()
        expect(page.locator("#tgQrImg")).to_be_visible()
        page.reload()
        expect(page.get_by_role("heading", name="Connect your Telegram")).to_be_visible()
        expect(page.locator("#tgQrImg")).to_be_visible()
        assert requests.count(("POST", f"{url}/api/auth/telegram/qr")) == 1
        scanned.set()
        expect(page.locator("#heroHeading")).to_have_text("Ready to back up your photos")
        expect(page.locator("#homeGreeting")).to_have_text("Hi, <Alex>")
        expect(page.locator("#telegramAccountStatus")).to_have_text("Connected · @alice_tg")
        expect(page.locator("#homeAutoSwitch")).to_have_attribute("aria-checked", "false")
        assert app.settings.get()["onboarding_completed"]
        assert not app.settings.get()["auto_sync_enabled"]
        assert app.settings.get()["media_source"] == "icloud"
        assert requests.count(("PATCH", f"{url}/api/settings")) == 2

        page.reload()
        expect(page.locator("#heroHeading")).to_be_visible()
        expect(page.locator("#onboardingView")).to_be_hidden()
        page.locator("#homeAutoSwitch").press("Space")
        expect(page.locator("#homeAutoSwitch")).to_have_attribute("aria-checked", "true")
        assert app.settings.get()["auto_sync_enabled"]
    finally:
        scanned.set()


def test_browser_home_backup_settings_gallery_and_keyboard(auth_browser, monkeypatch, tmp_path):
    from PIL import Image

    page, expect, url, app = auth_browser
    page.emulate_media(reduced_motion="reduce")
    app.settings.update({
        "display_name": "Taylor", "onboarding_completed": True, "media_source": "icloud",
        "auto_sync_enabled": True, "automation_paused": True, "schedule": "daily_02",
    })
    asset = tmp_path / "Trip.jpg"
    Image.new("RGB", (24, 16), "purple").save(asset)
    app.tracker.record_upload(
        uuid="browser-gallery-item",
        original_filename=asset.name,
        media_type="photo",
        format="JPG",
        source_sha256="a" * 64,
        capture_date="2025-06-01T12:00:00+00:00",
        original_filesize=asset.stat().st_size,
        exported_path=str(asset),
        telegram_message_id=71,
        status="uploaded",
    )
    app.restore = MagicMock()
    app.restore.snapshot.return_value = {"state": "idle"}
    app.restore.start = AsyncMock(return_value={"state": "started"})
    current = {
        "state": "idle",
        "engine": {"icloud_authenticated": True, "telegram_connected": True},
    }

    def change(state, **progress):
        current.update(state=state, **progress)
        app.events.publish("sync_state", {"state": state})
        return True

    async def start(**kwargs):
        change("running", items_pending=4, items_processed=1, current_item={"filename": "Trip.jpg"})
        return current.copy()

    monkeypatch.setattr(app.coordinator, "snapshot", current.copy)
    monkeypatch.setattr(app.coordinator, "request_start", start, raising=False)
    monkeypatch.setattr(app.coordinator, "request_pause", lambda: change("paused"), raising=False)
    monkeypatch.setattr(app.coordinator, "resume", lambda: change("running"), raising=False)
    monkeypatch.setattr(app.coordinator, "request_cancel", lambda: change("cancelled"), raising=False)
    page.goto(url)
    expect(page.locator("html")).to_have_attribute("data-motion", "reduced")
    expect(page.locator("#heroHeading")).to_have_text("Ready to back up your photos")
    expect(page.locator("#homeBackupCount")).to_have_text("1")
    page.get_by_role("button", name="Back Up Now").press("Enter")
    expect(page.locator("#homeProgressCount")).to_have_text("1 of 4 items")
    expect(page.locator("#homeProgressFile")).to_have_text("Trip.jpg")
    page.get_by_role("button", name="Pause", exact=True).click()
    expect(page.locator("#heroHeading")).to_have_text("Your backup is paused")
    page.get_by_role("button", name="Resume", exact=True).click()
    page.get_by_role("button", name="Stop", exact=True).click()
    expect(page.get_by_role("button", name="Back Up Now")).to_be_enabled()

    change("failed", last_status="failed")
    expect(page.get_by_role("button", name="Try Again")).to_be_enabled()
    page.get_by_role("button", name="Try Again").click()
    change("completed", last_status="completed")
    expect(page.locator("#heroHeading")).to_have_text("Your backup is up to date")

    page.keyboard.press("/")
    expect(page.locator("#ledgerSearchInput")).to_be_focused()
    page.locator("#ledgerSearchInput").fill("missing")
    expect(page.locator("#ledgerEmptyTitle")).to_have_text("No matching backups")
    page.locator("#ledgerSearchInput").fill("Trip")
    expect(page.get_by_role("button", name="Trip.jpg")).to_be_visible()

    page.locator("#openSettingsBtn").press("Enter")
    expect(page.locator("#closeSettingsBtn")).to_be_focused()
    expect(page.locator("#setting-display_name")).to_have_value("Taylor")
    expect(page.locator("#setting-schedule")).to_have_value("daily_02")
    page.locator("#setting-display_name").fill("Taylor J")
    page.locator("#settingsTab-general").press("ArrowDown")
    expect(page.locator("#settingsTab-backup")).to_be_focused()
    page.locator("#setting-upload_mode").select_option("document")
    page.locator("#saveSettingsBtn").click()
    expect(page.locator("#settingsDirtyStatus")).to_have_text("Preferences saved")
    saved = app.settings.get()
    assert saved["display_name"] == "Taylor J"
    assert saved["upload_mode"] == "document"
    assert saved["schedule"] == "daily_02"
    assert saved["auto_sync_enabled"] and saved["automation_paused"]
    assert saved["media_source"] == "icloud" and saved["media_source_chosen"]

    page.locator("#settingsTab-backup").press("ArrowDown")
    expect(page.get_by_text("Custom Telegram API keys", exact=True)).to_be_visible()
    expect(page.locator("#connectionPill")).to_be_hidden()
    page.get_by_text("Custom Telegram API keys", exact=True).click()
    expect(page.locator("#tgApiIdInput")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#openSettingsBtn")).to_be_focused()

    page.get_by_role("button", name="Gallery", exact=True).press("Enter")
    expect(page.locator("#galleryView")).to_be_visible()
    expect(page.locator("#consumerHome")).to_be_hidden()
    cell = page.locator("#galleryTimeline button").first
    cell.press("Enter")
    expect(page.locator("#galleryLightbox")).to_be_visible()
    page.locator("#galleryLbInfoBtn").click()
    page.locator("#galleryInfoRestore").click()
    expect(page.get_by_text("Restore started", exact=True)).to_be_visible()
    app.restore.start.assert_awaited_once()
    page.keyboard.press("Escape")
    page.get_by_role("button", name="Home", exact=True).press("Enter")
    expect(page.locator("#heroHeading")).to_be_visible()

    page.locator("#openSettingsBtn").click()
    page.locator("#rerunSetupBtn").click()
    expect(page.locator("#setupPhotosHeading")).to_have_text("Hi Taylor J, where are your photos?")
    expect(page.locator("#icloudAccountStatus")).to_have_text("Connected")
    assert app.settings.get()["onboarding_completed"]


def test_browser_completed_user_with_expired_session_can_reconnect(auth_browser, monkeypatch):
    page, expect, url, app = auth_browser
    app.settings.update({"display_name": "Taylor", "onboarding_completed": True, "media_source": "icloud"})
    monkeypatch.setattr(app.coordinator, "snapshot", lambda: {
        "state": "failed",
        "auth_required": "icloud",
        "started_at": "2025-01-01T00:00:00+00:00",
        "engine": {"icloud_authenticated": True, "telegram_connected": True},
    })
    monkeypatch.setattr("dayvault.web_auth.icloud_readiness", lambda: {})
    monkeypatch.setattr("dayvault.web_auth.store_apple_credentials", MagicMock())
    provider = MagicMock()
    provider.begin_auth.return_value = {"state": "needs_2fa"}
    monkeypatch.setattr("dayvault.web_auth.ICloudPhotosManager", lambda **kwargs: provider)
    page.goto(url)
    expect(page.locator("#onboardingView")).to_be_hidden()
    expect(page.locator("#syncNowBtn")).to_be_disabled()
    expect(page.locator("#icloudAccountStatus")).to_have_text("Not connected")
    page.locator("#reconnectBtn").click()
    page.locator("#icAppleIdInput").fill("user@example.com")
    page.locator("#icPasswordInput").fill("test-password")
    page.locator("#icPasswordInput").press("Enter")
    page.locator("#ic2faInput").fill("123456")
    expect(page.locator("#icloudAccountStatus")).to_have_text("Connected")
    expect(page.get_by_role("button", name="Try Again")).to_be_enabled()
    page.reload()
    expect(page.get_by_role("button", name="Try Again")).to_be_enabled()
    assert app.settings.get()["media_source"] == "icloud"


@pytest.mark.parametrize(
    ("icloud", "saved_settings", "expected_source"),
    [
        (False, {}, "gphotos"),
        (True, {}, "both"),
        (True, {"media_source": "icloud"}, "icloud"),
        (True, {"auto_sync_enabled": True}, "icloud"),
    ],
)
def test_setup_completion_uses_existing_sessions_without_changing_preferences(
    auth_web_server, monkeypatch, icloud, saved_settings, expected_source,
):
    host, port, app = auth_web_server
    app.settings.update({"display_name": "Alex", **saved_settings})
    monkeypatch.setattr(app.coordinator, "snapshot", lambda: {
        "state": "idle",
        "engine": {
            "icloud_authenticated": icloud,
            "gphotos_authenticated": True,
            "telegram_connected": True,
        },
    })
    status, payload = _http_json(host, port, "PATCH", "/api/settings", {"onboarding_completed": True})

    assert status == 200
    assert payload["settings"]["onboarding_completed"]
    assert payload["settings"]["media_source"] == expected_source
    assert payload["settings"]["auto_sync_enabled"] == saved_settings.get("auto_sync_enabled", False)



def test_browser_usb_setup_keeps_preview_and_can_enable_auto_backup_while_unplugged(auth_browser, monkeypatch):
    from dayvault.coordinator import DayVaultEngine

    page, expect, url, app = auth_browser
    app.settings.update({"display_name": "Alex", "upload_mode": "document"})
    app.engine = DayVaultEngine(tracker=app.tracker, staging_dir=app.staging_dir)
    monkeypatch.setattr(app.coordinator, "snapshot", lambda: {"state": "idle", "engine": {}})
    usb = {"usb_connected": False, "usb_device": None, "usb_setup_error": None, "usb_checking": False}
    monkeypatch.setattr(app, "usb_status", lambda: usb.copy())
    monkeypatch.setattr("dayvault.web_server.telegram_readiness", lambda: {"has_keys": True, "has_session": True})
    monkeypatch.setattr("dayvault.web_server.icloud_readiness", lambda: {})
    monkeypatch.setattr("dayvault.daemon.agent_status", lambda: {})

    page.goto(url)
    page.get_by_role("button", name="Use USB Plug-In").click()
    expect(page.locator("#usbAccountStatus")).to_have_text("Connect your iPhone or camera via USB.")
    page.locator("#setupToTelegramBtn").click()
    expect(page.locator("#consumerHome")).to_be_visible()
    expect(page.locator("#homeAutoSwitch")).to_be_enabled()
    expect(page.locator("#syncNowBtn")).to_be_disabled()

    usb.update(usb_connected=True, usb_device="Test iPhone")
    expect(page.locator("#syncNowBtn")).to_be_enabled(timeout=8000)
    page.locator("#openSettingsBtn").click()
    page.locator("#settingsTab-backup").click()
    expect(page.locator("#setting-upload_mode")).to_have_value("preview")
    expect(page.locator("#setting-upload_mode")).to_be_disabled()
    assert app.settings.get()["upload_mode"] == "document"
