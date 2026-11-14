"""
Tests for dayvault.coordinator — engine-agnostic orchestration.
"""

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from telethon.errors import FloodWaitError

from dayvault.coordinator import (
    DayVaultEngine,
    ICloudReauthRequired,
    ICLOUD_REAUTH_MESSAGE,
    SyncBusyError,
    SyncCoordinator,
    SyncState,
    TelegramAuthRequired,
)
from dayvault.events import EventBus
from dayvault.icloud import ICloudMediaItem
from dayvault.settings import SettingsStore
from dayvault.system_monitor import PowerStatus
from dayvault.tracker import UploadTracker


def make_item(index: int, size: int = 1000, is_video: bool = False) -> ICloudMediaItem:
    return ICloudMediaItem(
        id=f"uuid-{index}",
        filename=f"IMG_{index:04d}.{'MOV' if is_video else 'HEIC'}",
        size=size,
        created=datetime(2026, 11, index % 28 + 1, tzinfo=timezone.utc),
        item_type="movie" if is_video else "image",
        is_video=is_video,
        asset=MagicMock(),
    )


class FakeMonitor:
    def __init__(self):
        self.power = PowerStatus(
            source="AC", battery_percent=100, charging=True, low_power_mode=False, available=True
        )
        self.network = "online"
        self.free_bytes = 50 * 1024 * 1024 * 1024

    def get_power_status(self):
        return self.power

    def get_network_status(self, force=False):
        return self.network

    def has_space_for(self, path, required_bytes, margin_mb=0):
        return self.free_bytes >= required_bytes + margin_mb * 1024 * 1024, {
            "free_bytes": self.free_bytes,
            "available": True,
        }


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, title, message):
        self.sent.append((title, message))
        return {"ok": True}


class FakeEngine:
    def __init__(self, items):
        self.items = items
        self.uploads = []
        self.previewed = []
        self.upload_errors = []
        self.cancel_after_upload = False
        self.pause_after_upload = False
        self.coordinator = None
        self.ensure_telegram_calls = 0
        self.ensure_icloud_calls = 0
        self.discover_calls = []
        self.upload_delay = 0.0
        self.telegram_error = None
        self.icloud_error = None
        self.attempts = 0

    async def ensure_telegram(self):
        self.ensure_telegram_calls += 1
        if self.telegram_error:
            raise self.telegram_error
        return {"connected": True, "account": "tester"}

    async def ensure_icloud(self):
        self.ensure_icloud_calls += 1
        if self.icloud_error:
            raise self.icloud_error
        return {"authenticated": True}

    async def discover_media(self, media_type):
        self.discover_calls.append(media_type)
        return list(self.items)

    def preview_item(self, item, upload_mode):
        self.previewed.append(item.id)
        return {
            "iCloud_asset_id": item.id,
            "filename": item.filename,
            "upload_mode": upload_mode,
        }

    async def upload_item(
        self,
        item,
        upload_mode,
        *,
        progress_callback=None,
        should_cancel=None,
        sync_session_id=None,
        attempt_number=1,
        verify=False,
    ):
        self.attempts += 1
        if progress_callback:
            progress_callback(
                {
                    "stage": "downloading",
                    "filename": item.filename,
                    "bytes_transferred": 10,
                    "total_bytes": item.size,
                    "percent": 1.0,
                }
            )
        if self.upload_delay:
            await asyncio.sleep(self.upload_delay)
        if self.upload_errors:
            error = self.upload_errors.pop(0)
            if error is not None:
                raise error
        self.uploads.append((item.id, upload_mode, attempt_number))
        if progress_callback:
            progress_callback(
                {
                    "stage": "uploaded",
                    "filename": item.filename,
                    "bytes_transferred": item.size,
                    "total_bytes": item.size,
                    "percent": 100.0,
                    "telegram_message_id": 500 + len(self.uploads),
                }
            )
        if self.coordinator is not None:
            if self.cancel_after_upload:
                self.coordinator._cancel_requested = True
            if self.pause_after_upload:
                self.coordinator.request_pause()
        return {
            "id": item.id,
            "filename": item.filename,
            "status": "uploaded",
            "telegram_message_id": 500 + len(self.uploads),
            "size_bytes": item.size,
            "verification": {"verified": True} if verify else None,
        }

    def status(self):
        return {
            "telegram_connected": True,
            "telegram_account": "tester",
            "icloud_authenticated": True,
        }


@pytest.fixture
def tracker(tmp_path):
    tracker = UploadTracker(db_path=tmp_path / "test.db")
    yield tracker
    tracker.close()


@pytest.fixture
def settings(tmp_path):
    return SettingsStore(path=tmp_path / "settings.json")


@pytest.fixture
def events():
    return EventBus(history_size=200)


def build_coordinator(tmp_path, tracker, settings, events, items):
    engine = FakeEngine(items)
    monitor = FakeMonitor()
    notifier = FakeNotifier()

    async def fast_sleep(_seconds):
        await asyncio.sleep(0)

    coordinator = SyncCoordinator(
        engine=engine,
        tracker=tracker,
        settings=settings,
        events=events,
        monitor=monitor,
        notifier=notifier,
        staging_dir=tmp_path / "staging",
        sleep=fast_sleep,
        jitter=lambda a, b: 0.0,
        pause_poll_seconds=0.001,
    )
    engine.coordinator = coordinator
    return coordinator, engine, monitor, notifier


@pytest.mark.asyncio
async def test_sync_uploads_pending_items_and_skips_known(tmp_path, tracker, settings, events):
    tracker.record_upload(
        uuid="uuid-1",
        original_filename="IMG_0001.HEIC",
        media_type="photo",
        format="HEIC",
        capture_date=None,
        original_filesize=100,
        source_sha256="a" * 64,
        status="verified",
    )
    items = [make_item(1), make_item(2, is_video=True), make_item(3)]
    coordinator, engine, _, _ = build_coordinator(
        tmp_path, tracker, settings, events, items
    )

    await coordinator.request_start(trigger="manual")
    await coordinator.wait()

    status = coordinator.snapshot()
    assert status["state"] == SyncState.COMPLETED
    assert status["last_status"] == "completed"
    assert status["items_discovered"] == 3
    assert status["items_skipped"] == 1
    assert status["items_uploaded"] == 2
    assert status["bytes_transferred"] == 2000
    assert [call[0] for call in engine.uploads] == ["uuid-3", "uuid-2"]
    assert status["current_item"] is None
    assert "DayVault Sync Report" in status["report"]

    sessions = tracker.list_sync_sessions()
    assert len(sessions) == 1
    assert sessions[0]["status"] == "completed"
    assert sessions[0]["items_uploaded"] == 2
    assert sessions[0]["items_skipped"] == 1


@pytest.mark.asyncio
async def test_sync_dry_run_never_uploads(tmp_path, tracker, settings, events):
    settings.update({"dry_run": True})
    coordinator, engine, _, _ = build_coordinator(
        tmp_path, tracker, settings, events, [make_item(1), make_item(2)]
    )

    await coordinator.request_start(trigger="manual")
    await coordinator.wait()

    status = coordinator.snapshot()
    assert status["state"] == SyncState.COMPLETED
    assert engine.uploads == []
    assert engine.ensure_telegram_calls == 0
    assert engine.previewed == ["uuid-2", "uuid-1"]
    assert status["items_processed"] == 2
    preview_events = [
        event for event in events.recent(50) if event["type"] == "sync_preview_item"
    ]
    assert len(preview_events) == 2
    assert "No data transmitted" in status["report"]


@pytest.mark.asyncio
async def test_cancel_stops_after_current_item(tmp_path, tracker, settings, events):
    settings.update({"max_items_per_session": 0})
    coordinator, engine, _, _ = build_coordinator(
        tmp_path, tracker, settings, events, [make_item(1), make_item(2), make_item(3)]
    )
    engine.cancel_after_upload = True

    await coordinator.request_start(trigger="manual")
    await coordinator.wait()

    status = coordinator.snapshot()
    assert len(engine.uploads) == 1
    assert status["last_status"] == "cancelled"
    assert status["state"] == SyncState.CANCELLED
    assert tracker.list_sync_sessions()[0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_retry_then_success(tmp_path, tracker, settings, events):
    settings.update({"max_retries": 2, "retry_delay_seconds": 5})
    coordinator, engine, _, _ = build_coordinator(
        tmp_path, tracker, settings, events, [make_item(1)]
    )
    engine.upload_errors = [RuntimeError("temporary network error")]

    await coordinator.request_start(trigger="manual")
    await coordinator.wait()

    status = coordinator.snapshot()
    assert status["state"] == SyncState.COMPLETED
    assert status["items_uploaded"] == 1
    assert status["items_failed"] == 0
    assert engine.attempts == 2
    retry_events = [
        event for event in events.recent(100) if event["type"] == "sync_item_retry"
    ]
    assert len(retry_events) == 1
    assert retry_events[0]["data"]["attempt"] == 1


@pytest.mark.asyncio
async def test_flood_wait_is_respected_without_consuming_retry(tmp_path, tracker, settings, events):
    settings.update({"max_retries": 0})
    coordinator, engine, _, _ = build_coordinator(
        tmp_path, tracker, settings, events, [make_item(1)]
    )
    engine.upload_errors = [FloodWaitError(request=None, capture=3)]

    await coordinator.request_start(trigger="manual")
    await coordinator.wait()

    status = coordinator.snapshot()
    assert status["items_uploaded"] == 1
    assert engine.attempts == 2
    waits = [event for event in events.recent(100) if event["type"] == "retry_wait"]
    assert waits and waits[0]["data"]["seconds"] == 3


@pytest.mark.asyncio
async def test_auth_failure_reports_required_action(tmp_path, tracker, settings, events):
    coordinator, engine, _, _ = build_coordinator(
        tmp_path, tracker, settings, events, [make_item(1)]
    )
    engine.icloud_error = ICloudReauthRequired(ICLOUD_REAUTH_MESSAGE)

    await coordinator.request_start(trigger="manual")
    await coordinator.wait()

    status = coordinator.snapshot()
    assert status["state"] == SyncState.FAILED
    assert status["auth_required"] == "icloud"
    assert "dayvault icloud-auth" in status["last_error"]
    assert engine.uploads == []
    auth_events = [
        event for event in events.recent(50) if event["type"] == "auth_required"
    ]
    assert auth_events[0]["data"]["provider"] == "icloud"
    assert tracker.list_sync_sessions()[0]["status"] == "failed"


@pytest.mark.asyncio
async def test_telegram_auth_failure(tmp_path, tracker, settings, events):
    coordinator, engine, _, _ = build_coordinator(
        tmp_path, tracker, settings, events, [make_item(1)]
    )
    engine.telegram_error = TelegramAuthRequired("no telegram")

    await coordinator.request_start(trigger="manual")
    await coordinator.wait()

    status = coordinator.snapshot()
    assert status["auth_required"] == "telegram"
    assert engine.ensure_icloud_calls == 0


@pytest.mark.asyncio
async def test_pause_then_resume(tmp_path, tracker, settings, events):
    coordinator, engine, _, _ = build_coordinator(
        tmp_path, tracker, settings, events, [make_item(1), make_item(2)]
    )
    engine.pause_after_upload = True

    async def resume_later():
        while not coordinator._pause_requested:
            await asyncio.sleep(0.002)
        await asyncio.sleep(0.01)
        assert coordinator.resume() is True

    rescue = asyncio.create_task(resume_later())
    await coordinator.request_start(trigger="manual")
    await coordinator.wait()
    await rescue

    status = coordinator.snapshot()
    assert status["state"] == SyncState.COMPLETED
    assert status["items_uploaded"] == 2
    assert status["paused"] is False
    types = {event["type"] for event in events.recent(100)}
    assert "sync_pausing" in types
    assert "sync_resumed" in types


@pytest.mark.asyncio
async def test_busy_session_is_rejected(tmp_path, tracker, settings, events):
    coordinator, engine, _, _ = build_coordinator(
        tmp_path, tracker, settings, events, [make_item(1)]
    )
    engine.upload_delay = 0.05

    await coordinator.request_start(trigger="manual")
    with pytest.raises(SyncBusyError):
        await coordinator.request_start(trigger="manual")
    assert coordinator.is_running() is True
    await coordinator.wait()
    assert coordinator.is_running() is False
    assert len(tracker.list_sync_sessions()) == 1


@pytest.mark.asyncio
async def test_low_battery_preflight_skips_session(tmp_path, tracker, settings, events):
    settings.update({"battery_pause_enabled": True, "battery_threshold": 30})
    coordinator, engine, monitor, _ = build_coordinator(
        tmp_path, tracker, settings, events, [make_item(1)]
    )
    monitor.power = PowerStatus(
        source="Battery", battery_percent=10, charging=False, low_power_mode=False, available=True
    )

    await coordinator.request_start(trigger="manual")
    await coordinator.wait()

    status = coordinator.snapshot()
    assert status["last_status"] == "skipped"
    assert status["state"] == SyncState.IDLE
    assert engine.uploads == []
    assert engine.discover_calls == []
    assert tracker.list_sync_sessions()[0]["status"] == "skipped"


@pytest.mark.asyncio
async def test_progress_callback_updates_snapshot(tmp_path, tracker, settings, events):
    coordinator, engine, _, _ = build_coordinator(
        tmp_path, tracker, settings, events, [make_item(1)]
    )
    seen = []
    original = coordinator._on_progress
    coordinator._on_progress = lambda payload: (seen.append(payload), original(payload))[1]

    await coordinator.request_start(trigger="manual")
    await coordinator.wait()

    stages = [payload["stage"] for payload in seen]
    assert "downloading" in stages
    assert "uploaded" in stages
    progress_events = [
        event for event in events.recent(100) if event["type"] == "sync_progress"
    ]
    assert progress_events


@pytest.mark.asyncio
async def test_no_items_still_completes(tmp_path, tracker, settings, events):
    coordinator, engine, _, _ = build_coordinator(tmp_path, tracker, settings, events, [])

    await coordinator.request_start(trigger="manual")
    await coordinator.wait()

    status = coordinator.snapshot()
    assert status["last_status"] == "completed"
    assert status["items_uploaded"] == 0
    assert status["overall_percent"] == 100.0


@pytest.mark.asyncio
async def test_retry_only_targets_eligible_failed(tmp_path, tracker, settings, events):
    settings.update({"max_retries": 3})
    failed_id = tracker.record_upload(
        uuid="uuid-1",
        original_filename="IMG_0001.HEIC",
        media_type="photo",
        format="HEIC",
        capture_date=None,
        original_filesize=100,
        source_sha256="b" * 64,
        status="failed",
    )
    tracker.mark_failed(failed_id, "boom")
    items = [make_item(1), make_item(2)]
    coordinator, engine, _, _ = build_coordinator(
        tmp_path, tracker, settings, events, items
    )

    await coordinator.request_start(trigger="manual", retry_only=True)
    await coordinator.wait()

    assert [call[0] for call in engine.uploads] == ["uuid-1"]
    status = coordinator.snapshot()
    assert status["items_skipped"] == 1


@pytest.mark.asyncio
async def test_realtime_trigger_uses_discover_new_media(tmp_path, tracker, settings, events):
    items = [make_item(1)]
    coordinator, engine, _, _ = build_coordinator(tmp_path, tracker, settings, events, items)

    new_media_called = []
    async def fake_discover_new(trk, media_type, limit=None):
        new_media_called.append((media_type, limit))
        return list(items)

    engine.discover_new_media = fake_discover_new

    await coordinator.request_start(trigger="realtime")
    await coordinator.wait()

    assert len(new_media_called) == 1
    assert [call[0] for call in engine.uploads] == ["uuid-1"]
    assert coordinator.snapshot()["state"] == "completed"
