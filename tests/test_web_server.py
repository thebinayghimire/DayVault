"""
Tests for dayvault.web_server — API shape, security controls, SSE.
"""

import asyncio
import http.client
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import Mock

import pytest

from dayvault.events import EventBus
from dayvault.restore import (
    RestoreBusyError,
    RestoreNotFoundError,
    RestoreUnavailableError,
)
from dayvault.settings import SettingsStore
from dayvault.tracker import UploadTracker
from dayvault.web_server import (
    InstanceLock,
    InstanceLockError,
    WebApp,
    WebServer,
)


class FakeEngine:
    def __init__(self):
        self.discover_calls = []

    async def discover_media(self, media_type):
        self.discover_calls.append(media_type)
        return []


class FakeCoordinator:
    def __init__(self):
        self.started = []
        self.busy = False
        self.cancelled = 0
        self.paused = 0
        self.resumed = 0
        self.engine = FakeEngine()
        self._state = "idle"

    def is_running(self):
        return self.busy

    def snapshot(self):
        return {
            "state": "running" if self.busy else self._state,
            "active": self.busy,
            "trigger": None,
            "session_id": None,
            "items_uploaded": 0,
            "items_skipped": 0,
            "items_failed": 0,
            "items_discovered": 0,
            "items_pending": 0,
            "items_processed": 0,
            "bytes_transferred": 0,
            "overall_percent": 0.0,
            "current_item": None,
            "paused": False,
            "pause_reason": None,
            "last_error": None,
            "auth_required": None,
            "report": None,
            "engine": {
                "telegram_connected": True,
                "telegram_account": "tester",
                "icloud_authenticated": True,
            },
        }

    async def request_start(self, trigger="manual", retry_only=False):
        if self.busy:
            from dayvault.coordinator import SyncBusyError

            raise SyncBusyError("busy")
        self.started.append((trigger, retry_only))
        return self.snapshot()

    def request_cancel(self):
        self.cancelled += 1
        return True

    def request_pause(self):
        self.paused += 1
        return True

    def resume(self):
        self.resumed += 1
        return True


class FakeScheduler:
    def __init__(self):
        self.wakes = 0
        self.next_run_at = "2026-11-14T13:00:00+00:00"

    def snapshot(self):
        return {
            "running": True,
            "next_run_at": self.next_run_at,
            "next_run_in_seconds": 3600,
            "last_skip_reason": None,
            "auto_sync_enabled": True,
            "automation_paused": False,
            "schedule": "hourly",
        }

    def prompt_wake(self):
        self.wakes += 1


class FakeMonitor:
    def get_power_snapshot(self):
        return {
            "source": "AC",
            "battery_percent": 100,
            "charging": True,
            "low_power_mode": False,
            "available": True,
        }

    def get_network_status(self, force=False):
        return "online"

    def get_disk_status(self, path):
        return {"available": True, "free_bytes": 10**10, "total_bytes": 10**11}

    def staging_status(self, path):
        return {
            "size_bytes": 0,
            "file_count": 0,
            "transient_files": 0,
            "transient_bytes": 0,
            "state": "clean",
        }

    def emergency_cleanup(self, path):
        return {
            "removed": 2,
            "failed": 0,
            "freed_bytes": 2048,
            "verified": True,
            "errors": [],
        }


class FakeNotifier:
    def __init__(self):
        self.tests = 0

    def test(self):
        self.tests += 1
        return {"ok": True, "error": None}


class FakeRestoreService:
    def __init__(self):
        self.calls = []
        self.error = None

    async def start(self, upload_id, **kwargs):
        if self.error is not None:
            raise self.error
        self.calls.append(upload_id)
        return self.snapshot()

    def snapshot(self):
        return {
            "active": True,
            "state": "pending",
            "restore_id": "restore_test",
            "upload_id": self.calls[-1] if self.calls else None,
            "filename": "IMG_0001.HEIC",
            "stage": "queued",
            "percent": 0.0,
            "bytes_transferred": 0,
            "total_bytes": 100,
            "destination_path": None,
            "started_at": "2026-11-14T10:00:00+00:00",
            "completed_at": None,
            "last_error": None,
            "integrity_match": None,
            "verified": None,
        }


@pytest.fixture
def web_env(tmp_path):
    tracker = UploadTracker(db_path=tmp_path / "dayvault.db")
    settings = SettingsStore(path=tmp_path / "settings.json")
    events = EventBus(history_size=100)
    coordinator = FakeCoordinator()
    scheduler = FakeScheduler()
    monitor = FakeMonitor()
    notifier = FakeNotifier()

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    app = WebApp(
        tracker=tracker,
        settings=settings,
        events=events,
        coordinator=coordinator,
        scheduler=scheduler,
        monitor=monitor,
        notifier=notifier,
        staging_dir=tmp_path / "staging",
        loop=loop,
        static_dir=Path(__file__).resolve().parents[1] / "dayvault" / "static",
        version="0.3.0-test",
    )
    (tmp_path / "staging").mkdir()
    server = WebServer(
        app,
        host="127.0.0.1",
        port=0,
        lock_path=tmp_path / "web.lock",
    )
    host, port = server.start()
    yield {
        "app": app,
        "server": server,
        "tracker": tracker,
        "settings": settings,
        "events": events,
        "coordinator": coordinator,
        "scheduler": scheduler,
        "monitor": monitor,
        "notifier": notifier,
        "host": host,
        "port": port,
    }
    server.stop()
    tracker.close()
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=3)
    loop.close()


def http_request(port, method, path, body=None, headers=None, host=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    request_headers = dict(headers or {})
    if host:
        request_headers["Host"] = host
    payload = None
    if body is not None:
        payload = json.dumps(body)
        request_headers.setdefault("Content-Type", "application/json")
    connection.request(method, path, body=payload, headers=request_headers)
    response = connection.getresponse()
    raw = response.read()
    connection.close()
    parsed = None
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = raw
    return response, parsed, dict(response.getheaders())


def test_health_and_security_headers(web_env):
    response, payload, headers = http_request(web_env["port"], "GET", "/api/health")
    assert response.status == 200
    assert payload["ok"] is True
    assert payload["version"] == "0.3.0-test"
    assert "default-src 'self'" in headers["Content-Security-Policy"]
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert "Python" not in headers.get("Server", "")


def test_static_dashboard_is_served(web_env):
    response, body, headers = http_request(web_env["port"], "GET", "/")
    assert response.status == 200
    assert "text/html" in headers["Content-Type"]
    assert b"DayVault" in body
    assert b"themeToggleBtn" in body

    css_response, css_body, css_headers = http_request(web_env["port"], "GET", "/style.css")
    assert css_response.status == 200
    assert "text/css" in css_headers["Content-Type"]
    assert b"--accent" in css_body
    assert b'data-theme="light"' in css_body

    js_response, js_body, js_headers = http_request(web_env["port"], "GET", "/app.js")
    assert js_response.status == 200
    assert "javascript" in js_headers["Content-Type"]
    assert b"EventSource" in js_body
    assert b"THEME_STORAGE_KEY" in js_body


@pytest.mark.parametrize(
    ("filename", "marker"),
    [
        ("motion-tokens.css", b"--motion-duration"),
        ("motion-components.css", b"data-reveal"),
        ("motion-responsive.css", b"prefers-reduced-motion"),
        ("motion-engine.js", b"DayVaultMotion"),
        ("motion-interactions.js", b"pressTimers"),
        ("motion-scroll.js", b"IntersectionObserver"),
        ("motion-navigation.js", b"revealPane"),
        ("motion-feedback.js", b"staggerRows"),
    ],
)
def test_motion_assets_are_served(web_env, filename, marker):
    expected_type = "javascript" if filename.endswith(".js") else "text/css"
    for prefix in ("/", "/static/"):
        response, body, headers = http_request(web_env["port"], "GET", f"{prefix}{filename}")
        assert response.status == 200
        assert expected_type in headers["Content-Type"]
        assert marker in body


@pytest.mark.parametrize(
    ("filename", "marker"),
    [
        ("motion-tokens.css", b"--motion-duration"),
        ("motion-components.css", b"data-reveal"),
        ("motion-responsive.css", b"prefers-reduced-motion"),
        ("motion-engine.js", b"DayVaultMotion"),
        ("motion-interactions.js", b"pressTimers"),
        ("motion-scroll.js", b"IntersectionObserver"),
        ("motion-navigation.js", b"revealPane"),
        ("motion-feedback.js", b"staggerRows"),
    ],
)
def test_motion_assets_are_served(web_env, filename, marker):
    expected_type = "javascript" if filename.endswith(".js") else "text/css"
    for prefix in ("/", "/static/"):
        response, body, headers = http_request(web_env["port"], "GET", f"{prefix}{filename}")
        assert response.status == 200
        assert expected_type in headers["Content-Type"]
        assert marker in body


def test_status_endpoint_shape(web_env):
    response, payload, _ = http_request(web_env["port"], "GET", "/api/status")
    assert response.status == 200
    assert payload["ok"] is True
    for key in ("sync", "scheduler", "metrics", "system", "settings", "options", "inventory"):
        assert key in payload
    assert payload["sync"]["engine"]["telegram_connected"] is True
    assert payload["metrics"]["total"] == 0


def test_uploads_pagination_and_filters(web_env):
    tracker = web_env["tracker"]
    for index in range(3):
        tracker.record_upload(
            uuid=f"u-{index}",
            original_filename=f"IMG_{index}.HEIC",
            media_type="photo" if index != 1 else "video",
            format="HEIC" if index != 1 else "MOV",
            capture_date=None,
            original_filesize=1000 + index,
            source_sha256=str(index) * 64,
            status="verified",
        )
    response, payload, _ = http_request(web_env["port"], "GET", "/api/uploads?limit=2&page=1")
    assert response.status == 200
    assert payload["total"] == 3
    assert payload["pages"] == 2
    assert len(payload["items"]) == 2

    response, payload, _ = http_request(web_env["port"], "GET", "/api/uploads?filter=videos")
    assert response.status == 200
    assert payload["total"] == 1
    assert payload["items"][0]["media_type"] == "video"

    response, payload, _ = http_request(web_env["port"], "GET", "/api/uploads?search=IMG_2")
    assert response.status == 200
    assert payload["total"] == 1

    response, payload, _ = http_request(web_env["port"], "GET", "/api/uploads?filter=bogus")
    assert response.status == 400


def test_upload_detail_and_missing(web_env):
    tracker = web_env["tracker"]
    row_id = tracker.record_upload(
        uuid="detail-1",
        original_filename="IMG_detail.HEIC",
        media_type="photo",
        format="HEIC",
        capture_date=None,
        original_filesize=500,
        source_sha256="a" * 64,
        status="uploaded",
    )
    response, payload, _ = http_request(web_env["port"], "GET", f"/api/uploads/{row_id}")
    assert response.status == 200
    assert payload["item"]["uuid"] == "detail-1"

    response, payload, _ = http_request(web_env["port"], "GET", "/api/uploads/999999")
    assert response.status == 404

    response, payload, _ = http_request(web_env["port"], "GET", "/api/uploads/not-a-number")
    assert response.status == 404


def test_upload_detail_includes_restore_history(web_env):
    tracker = web_env["tracker"]
    row_id = tracker.record_upload(
        uuid="detail-restore",
        original_filename="IMG_restore.HEIC",
        media_type="photo",
        format="HEIC",
        capture_date=None,
        original_filesize=500,
        source_sha256="a" * 64,
        status="verified",
        telegram_message_id=4321,
    )
    tracker.create_restore(
        "restore_detail",
        upload_id=row_id,
        uuid="detail-restore",
        filename="IMG_restore.HEIC",
        destination_path="/tmp/IMG_restore.HEIC",
        expected_sha256="a" * 64,
        verify_required=True,
        started_at="2026-11-14T10:00:00+00:00",
    )
    tracker.finish_restore(
        "restore_detail",
        "completed",
        actual_sha256="a" * 64,
        bytes_transferred=500,
        integrity_match=True,
    )

    response, payload, _ = http_request(
        web_env["port"], "GET", f"/api/uploads/{row_id}"
    )
    assert response.status == 200
    assert len(payload["restores"]) == 1
    assert payload["restores"][0]["id"] == "restore_detail"
    assert payload["restores"][0]["status"] == "completed"
    assert payload["restores"][0]["integrity_match"] == 1


def test_restore_ledger_endpoints(web_env):
    tracker = web_env["tracker"]
    for index in range(3):
        tracker.create_restore(
            f"restore_{index}",
            upload_id=1,
            uuid=f"u-{index}",
            filename=f"IMG_{index}.JPG",
            destination_path=f"/tmp/IMG_{index}.JPG",
            started_at=f"2026-11-14T10:0{index}:00+00:00",
        )
    tracker.finish_restore(
        "restore_2",
        "completed",
        actual_sha256="b" * 64,
        bytes_transferred=1234,
        integrity_match=True,
    )

    response, payload, _ = http_request(
        web_env["port"], "GET", "/api/restores?limit=2&page=1"
    )
    assert response.status == 200
    assert payload["ok"] is True
    assert payload["total"] == 3
    assert payload["pages"] == 2
    assert len(payload["items"]) == 2
    assert payload["items"][0]["id"] == "restore_2"
    assert payload["items"][0]["bytes_transferred"] == 1234

    response, payload, _ = http_request(
        web_env["port"], "GET", "/api/restores?limit=2&page=2"
    )
    assert response.status == 200
    assert len(payload["items"]) == 1
    assert payload["items"][0]["id"] == "restore_0"

    response, payload, _ = http_request(
        web_env["port"], "GET", "/api/restores/restore_2"
    )
    assert response.status == 200
    assert payload["restore"]["status"] == "completed"
    assert payload["restore"]["integrity_match"] == 1

    response, payload, _ = http_request(
        web_env["port"], "GET", "/api/restores/missing"
    )
    assert response.status == 404

    response, payload, _ = http_request(
        web_env["port"], "GET", "/api/restores?page=not-a-number"
    )
    assert response.status == 400


def test_restore_api_sanitizes_ledger_output(web_env):
    tracker = web_env["tracker"]
    tracker.create_restore(
        "restore_unsafe",
        upload_id=1,
        uuid="u-unsafe",
        filename="bad\nname.jpg",
        destination_path="/tmp/x",
        expected_sha256="a" * 200,
        started_at="2026-11-14T10:00:00+00:00",
    )
    tracker.finish_restore(
        "restore_unsafe",
        "failed",
        error="token=super-secret failed\nline",
        notes="n" * 600,
    )

    response, payload, _ = http_request(
        web_env["port"], "GET", "/api/restores/restore_unsafe"
    )
    assert response.status == 200
    item = payload["restore"]
    assert "\n" not in item["filename"]
    assert len(item["expected_sha256"]) == 128
    assert "\n" not in item["error"]
    assert "super-secret" not in item["error"]
    assert len(item["notes"]) <= 500


def test_restore_start_endpoint(web_env):
    tracker = web_env["tracker"]
    row_id = tracker.record_upload(
        uuid="restorable",
        original_filename="IMG_restorable.HEIC",
        media_type="photo",
        format="HEIC",
        capture_date=None,
        original_filesize=100,
        source_sha256="c" * 64,
        status="verified",
        telegram_message_id=9876,
    )
    fake = FakeRestoreService()
    web_env["app"].restore = fake

    response, payload, _ = http_request(
        web_env["port"], "POST", f"/api/uploads/{row_id}/restore"
    )
    assert response.status == 202
    assert payload["ok"] is True
    assert payload["restore"]["state"] == "pending"
    assert fake.calls == [row_id]

    fake.error = RestoreNotFoundError("Backup not found.")
    response, payload, _ = http_request(
        web_env["port"], "POST", "/api/uploads/99999/restore"
    )
    assert response.status == 404

    fake.error = RestoreUnavailableError(
        "Only successfully uploaded backups can be restored."
    )
    response, payload, _ = http_request(
        web_env["port"], "POST", f"/api/uploads/{row_id}/restore"
    )
    assert response.status == 409
    assert "successfully uploaded" in payload["error"]

    fake.error = RestoreBusyError("A restore is already running.")
    response, payload, _ = http_request(
        web_env["port"], "POST", f"/api/uploads/{row_id}/restore"
    )
    assert response.status == 409
    assert "already running" in payload["error"]

    fake.error = None
    for path in (
        "/api/uploads/not-a-number/restore",
        "/api/uploads/1/extra/restore",
        "/api/uploads//restore",
    ):
        response, payload, _ = http_request(web_env["port"], "POST", path)
        assert response.status == 404


def test_restore_start_unavailable_without_service(web_env):
    response, payload, _ = http_request(
        web_env["port"], "POST", "/api/uploads/1/restore"
    )
    assert response.status == 503


def test_status_includes_restore_snapshot(web_env):
    web_env["app"].restore = FakeRestoreService()
    response, payload, _ = http_request(web_env["port"], "GET", "/api/status")
    assert response.status == 200
    assert payload["restore"]["state"] == "pending"


def test_settings_get_and_update(web_env):
    response, payload, _ = http_request(web_env["port"], "GET", "/api/settings")
    assert response.status == 200
    assert payload["settings"]["auto_sync_enabled"] is False
    assert any(option["value"] == "hourly" for option in payload["options"]["schedules"])

    response, payload, _ = http_request(
        web_env["port"],
        "PATCH",
        "/api/settings",
        body={"auto_sync_enabled": True, "schedule": "every_6h"},
    )
    assert response.status == 200
    assert payload["settings"]["auto_sync_enabled"] is True
    assert payload["settings"]["schedule"] == "every_6h"
    assert web_env["settings"].get()["schedule"] == "every_6h"
    assert web_env["scheduler"].wakes == 1

    response, payload, _ = http_request(
        web_env["port"], "PATCH", "/api/settings", body={"schedule": "bogus"}
    )
    assert response.status == 400
    assert "schedule" in payload["error"]


def test_onboarding_settings_are_available_in_status(web_env, monkeypatch):
    monkeypatch.setattr(
        "dayvault.web_server.DayVaultRequestHandler._gphotos_health_summary",
        lambda self, engine: {"authenticated": False},
    )
    port = web_env["port"]
    response, payload, _ = http_request(port, "GET", "/api/sources/status")
    assert response.status == 200
    assert payload["display_name"] == ""
    assert payload["onboarding_completed"] is False

    response, payload, _ = http_request(
        port, "PATCH", "/api/settings",
        body={"display_name": "  Alex  ", "onboarding_completed": True},
    )
    assert response.status == 200
    assert payload["settings"]["display_name"] == "Alex"
    assert payload["settings"]["onboarding_completed"] is True

    response, payload, _ = http_request(
        port, "PATCH", "/api/settings",
        body={"display_name": "Changed", "onboarding_completed": 1},
    )
    assert response.status == 400
    assert "onboarding_completed" in payload["error"]

    response, payload, _ = http_request(port, "GET", "/api/sources/status")
    assert response.status == 200
    assert payload["display_name"] == "Alex"
    assert payload["onboarding_completed"] is True
    response, payload, _ = http_request(port, "GET", "/api/status")
    assert response.status == 200
    assert payload["settings"]["display_name"] == "Alex"
    assert payload["settings"]["onboarding_completed"] is True


@pytest.mark.parametrize(
    ("first", "apple_state", "verification_route"),
    [
        ("icloud", "completed", None),
        ("gphotos", "needs_2fa", "/api/auth/icloud/2fa"),
        ("icloud", "needs_2sa", "/api/auth/icloud/2sa/verify"),
    ],
)
def test_source_selection_follows_successful_web_auth(
    web_env, monkeypatch, first, apple_state, verification_route
):
    app = web_env["app"]
    port = web_env["port"]
    # Keep engine readiness empty so the callbacks have to record successful
    # connections before the engine picks them up.
    coordinator_snapshot = app.coordinator.snapshot

    def snapshot():
        return {**coordinator_snapshot(), "engine": {}}

    monkeypatch.setattr(app.coordinator, "snapshot", snapshot)
    monkeypatch.setattr("dayvault.web_auth.icloud_readiness", lambda: {})
    monkeypatch.setattr("dayvault.web_auth.store_apple_credentials", Mock())
    apple = Mock()
    apple.begin_auth.return_value = {"state": apple_state}
    monkeypatch.setattr("dayvault.web_auth.ICloudPhotosManager", Mock(return_value=apple))
    google = Mock()
    google._profile_has_cookies.return_value = False
    google.authenticate.return_value = True
    monkeypatch.setattr(
        "dayvault.sources.gphotos_source.GooglePhotosManager", Mock(return_value=google)
    )

    published = app.events.publish
    auth_events = {
        name: threading.Event()
        for name in (
            "icloud_auth_completed", "icloud_auth_needs_2fa", "icloud_auth_needs_2sa",
            "gphotos_auth_completed", "gphotos_auth_failed",
        )
    }

    def publish(event_type, *args, **kwargs):
        published(event_type, *args, **kwargs)
        if event_type in auth_events:
            auth_events[event_type].set()

    monkeypatch.setattr(app.events, "publish", publish)
    sources = ("icloud", "gphotos") if first == "icloud" else ("gphotos", "icloud")
    for source in sources:
        if source == "icloud":
            before_auth = app.settings.get()
            response, _, _ = http_request(
                port, "POST", "/api/auth/icloud/start",
                body={"apple_id": "photos@example.com", "password": "test-password"},
            )
            assert response.status == 202
            if verification_route:
                assert auth_events[f"icloud_auth_{apple_state}"].wait(3)
                assert app.settings.get() == before_auth
                response, payload, _ = http_request(
                    port, "POST", verification_route, body={"code": "123456"},
                )
                assert response.status == 200
                assert payload["state"] == "completed"
        else:
            before_auth = app.settings.get()
            google.authenticate.return_value = False
            response, _, _ = http_request(port, "POST", "/api/gphotos/connect")
            assert response.status == 202
            assert auth_events["gphotos_auth_failed"].wait(3)
            assert app.settings.get() == before_auth
            google.authenticate.return_value = True
            response, _, _ = http_request(port, "POST", "/api/gphotos/connect")
            assert response.status == 202

        assert auth_events[f"{source}_auth_completed"].wait(3)
        response, payload, _ = http_request(port, "GET", "/api/sources/status")
        assert response.status == 200
        assert payload["media_source"] == (first if source == first else "both")
        assert payload["media_source_chosen"] is True


def test_settings_requires_json_and_limits_body(web_env):
    connection = http.client.HTTPConnection("127.0.0.1", web_env["port"], timeout=5)
    connection.request(
        "PATCH",
        "/api/settings",
        body='{"dry_run": true}',
        headers={"Content-Type": "text/plain"},
    )
    response = connection.getresponse()
    response.read()
    connection.close()
    assert response.status == 415

    oversized = b'{"dry_run": true, "padding": "' + b"x" * (1024 * 1024 + 10) + b'"}'
    connection = http.client.HTTPConnection("127.0.0.1", web_env["port"], timeout=5)
    connection.request(
        "PATCH",
        "/api/settings",
        body=oversized,
        headers={"Content-Type": "application/json"},
    )
    response = connection.getresponse()
    response.read()
    connection.close()
    assert response.status == 413


def test_sync_controls(web_env):
    response, payload, _ = http_request(web_env["port"], "POST", "/api/sync/start")
    assert response.status == 202
    assert web_env["coordinator"].started == [("manual", False)]

    response, payload, _ = http_request(web_env["port"], "POST", "/api/sync/retry-failed")
    assert response.status == 202
    assert web_env["coordinator"].started[-1] == ("retry", True)

    response, payload, _ = http_request(web_env["port"], "POST", "/api/sync/cancel")
    assert response.status == 200
    assert web_env["coordinator"].cancelled == 1

    response, payload, _ = http_request(web_env["port"], "POST", "/api/sync/pause")
    assert response.status == 200
    response, payload, _ = http_request(web_env["port"], "POST", "/api/sync/resume")
    assert response.status == 200
    assert web_env["coordinator"].paused == 1
    assert web_env["coordinator"].resumed == 1


def test_sync_busy_returns_conflict(web_env):
    web_env["coordinator"].busy = True
    response, payload, _ = http_request(web_env["port"], "POST", "/api/sync/start")
    assert response.status == 409
    assert "already running" in payload["error"].lower()


def test_host_header_validation_blocks_rebinding(web_env):
    response, payload, _ = http_request(
        web_env["port"], "GET", "/api/health", host="evil.example.com"
    )
    assert response.status == 403

    response, payload, _ = http_request(
        web_env["port"], "GET", "/api/health", host=f"127.0.0.1:{web_env['port'] + 1}"
    )
    assert response.status == 403


def test_origin_and_sec_fetch_validation(web_env):
    response, payload, _ = http_request(
        web_env["port"],
        "POST",
        "/api/sync/start",
        headers={"Origin": "http://evil.example.com"},
    )
    assert response.status == 403
    assert web_env["coordinator"].started == []

    response, payload, _ = http_request(
        web_env["port"],
        "POST",
        "/api/sync/start",
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert response.status == 403

    response, payload, _ = http_request(
        web_env["port"],
        "POST",
        "/api/sync/start",
        headers={"Origin": f"http://127.0.0.1:{web_env['port']}"},
    )
    assert response.status == 202


def test_static_path_traversal_blocked(web_env):
    for path in ("/../pyproject.toml", "/static/../pyproject.toml", "/%2e%2e/pyproject.toml"):
        response, payload, _ = http_request(web_env["port"], "GET", path)
        assert response.status == 404


def test_diagnostics_does_not_leak_home_path(web_env):
    response, payload, _ = http_request(web_env["port"], "GET", "/api/diagnostics")
    assert response.status == 200
    diagnostics = payload["diagnostics"]
    assert "database" in diagnostics
    serialized = json.dumps(payload)
    assert str(Path.home()) not in serialized
    assert "api_hash" not in serialized
    assert "password" not in serialized.lower()


def test_notification_test_endpoint(web_env):
    response, payload, _ = http_request(web_env["port"], "POST", "/api/notifications/test")
    assert response.status == 200
    assert payload["ok"] is True
    assert web_env["notifier"].tests == 1


def test_staging_cleanup_endpoint(web_env):
    response, payload, _ = http_request(web_env["port"], "POST", "/api/staging/cleanup")
    assert response.status == 200
    assert payload["removed"] == 2
    assert payload["verified"] is True


def test_inventory_refresh_is_scheduled(web_env):
    response, payload, _ = http_request(web_env["port"], "POST", "/api/inventory/refresh")
    assert response.status == 202
    deadline = time.time() + 3
    while time.time() < deadline:
        if web_env["coordinator"].engine.discover_calls:
            break
        time.sleep(0.02)
    assert web_env["coordinator"].engine.discover_calls == ["all"]


def test_sse_streams_published_events(web_env):
    connection = http.client.HTTPConnection("127.0.0.1", web_env["port"], timeout=5)
    connection.connect()
    sock = connection.sock
    connection.request("GET", "/api/sync/events", headers={"Accept": "text/event-stream"})
    response = connection.getresponse()
    assert response.status == 200
    assert "text/event-stream" in response.getheader("Content-Type")
    sock.settimeout(5)

    # The handler subscribes before emitting the retry directive, so waiting for
    # it guarantees the live subscription exists before we publish.
    deadline = time.time() + 5
    saw_retry = False
    while time.time() < deadline:
        line = response.fp.readline()
        if not line:
            break
        if line.decode("utf-8", errors="replace").strip().startswith("retry:"):
            saw_retry = True
            break
    assert saw_retry

    web_env["events"].publish("sync_test", {"message": "hello"})
    data_line = None
    deadline = time.time() + 5
    while time.time() < deadline:
        line = response.fp.readline()
        if not line:
            break
        decoded = line.decode("utf-8", errors="replace").strip()
        if decoded.startswith("data:"):
            data_line = decoded
            break
    connection.close()
    assert data_line is not None
    event = json.loads(data_line[len("data:"):].strip())
    assert event["type"] == "sync_test"
    assert event["data"]["message"] == "hello"


def test_instance_lock_prevents_second_process(tmp_path):
    lock_path = tmp_path / "dayvault.lock"
    first = InstanceLock(lock_path)
    first.acquire()
    second = InstanceLock(lock_path)
    with pytest.raises(InstanceLockError):
        second.acquire()
    first.release()
    second.acquire()
    second.release()


def test_method_not_allowed(web_env):
    response, payload, _ = http_request(web_env["port"], "POST", "/api/health")
    assert response.status == 404


def test_web_server_port_fallback_when_port_in_use(tmp_path, web_env):
    import errno
    import socket

    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = blocker.getsockname()[1]

    try:
        # Strict mode (default) raises EADDRINUSE and releases lock
        strict_lock = tmp_path / "strict.lock"
        strict_server = WebServer(
            web_env["app"],
            host="127.0.0.1",
            port=busy_port,
            lock_path=strict_lock,
            allow_port_fallback=False,
        )
        with pytest.raises(OSError) as exc_info:
            strict_server.start()
        assert exc_info.value.errno == errno.EADDRINUSE
        # Lock should be released so another instance can acquire it
        probe_lock = InstanceLock(strict_lock)
        probe_lock.acquire()
        probe_lock.release()

        # Fallback mode binds to a free port automatically
        fallback_server = WebServer(
            web_env["app"],
            host="127.0.0.1",
            port=busy_port,
            lock_path=tmp_path / "fallback.lock",
            allow_port_fallback=True,
        )
        try:
            host, actual_port = fallback_server.start()
            assert host == "127.0.0.1"
            assert actual_port != busy_port
            assert actual_port > 0
            status, body, _ = http_request(actual_port, "GET", "/api/health")
            assert status.status == 200
            assert body["ok"] is True
        finally:
            fallback_server.stop()
    finally:
        blocker.close()


def test_usb_auto_backup_requires_the_setup_tools(web_env):
    from types import SimpleNamespace

    settings = web_env["settings"]
    settings.update({"media_source": "usb"})
    manager = SimpleNamespace(setup_issue=lambda: "Install the tools with xcode-select --install.")
    web_env["app"].engine = SimpleNamespace(get_usb_manager=lambda: manager)

    for method, endpoint, body in (
        ("POST", "/api/sync/auto", {"mode": "enabled"}),
        ("PATCH", "/api/settings", {"auto_sync_enabled": True}),
    ):
        response, payload, _ = http_request(web_env["port"], method, endpoint, body=body)
        assert response.status == 409
        assert "xcode-select --install" in payload["error"]
        assert not settings.get()["auto_sync_enabled"]

    manager.setup_issue = lambda: None
    response, payload, _ = http_request(
        web_env["port"], "POST", "/api/sync/auto", body={"mode": "enabled"},
    )
    assert response.status == 200
    assert payload["settings"]["auto_sync_enabled"]
