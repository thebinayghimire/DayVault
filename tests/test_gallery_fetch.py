"""
Hermetic tests for dayvault.fetch — the on-demand Telegram media fetcher.

Browsing stays SQLite-first; the fetcher is the only gallery path that touches
Telegram, and only for preview / motion / original downloads.
"""

import asyncio
import os
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.errors import FloodWaitError
from telethon.tl.types import (
    DocumentAttributeFilename,
    MessageMediaDocument,
)

import dayvault.fetch as fetch_module
from dayvault.events import EventBus
from dayvault.fetch import MediaFetcher
from dayvault.tracker import UploadTracker


class LoopThread:
    """Background asyncio loop so ``run_coroutine_threadsafe`` has a target."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=3)
        self.loop.close()


class FakeEngine:
    def __init__(self, telegram):
        self.telegram = telegram

    async def require_telegram(self):
        return self.telegram


def document_message(filename="IMG_1001.HEIC", message_id=555):
    return SimpleNamespace(
        id=message_id,
        media=MessageMediaDocument(
            document=SimpleNamespace(
                id=1000 + message_id,
                attributes=[DocumentAttributeFilename(file_name=filename)],
                mime_type="image/heic",
            )
        ),
    )


class FakeTelegram:
    def __init__(self, messages=None, payloads=None, error=None, active=None):
        self._messages = messages or {}
        self._payloads = payloads or {}
        self.error = error
        self.active = active  # optional concurrency tracker
        self.downloads = 0
        self.client = self
        self.calls = 0

    async def get_messages(self, entity, ids=None):
        message = self._messages.get(int(ids))
        if message is None:
            return None
        return message

    async def download_media(self, message, file=None, progress_callback=None):
        self.calls += 1
        if self.error:
            raise self.error
        if self.active is not None:
            self.active[0] += 1
            self.active[1] = max(self.active[1], self.active[0])
        try:
            key = getattr(message, "id", None)
            payload = self._payloads.get(key, b"payload-bytes-1001")
            Path(file).write_bytes(payload)
            if progress_callback:
                progress_callback(len(payload), len(payload))
            return str(file)
        finally:
            if self.active is not None:
                self.active[0] -= 1


def add_upload(
    tracker,
    *,
    asset_id=None,
    filename="IMG_1001.HEIC",
    message_id=555,
    is_live_photo=False,
    companion_message_id=None,
    companion_filename="IMG_1001.MOV",
):
    return tracker.record_upload(
        uuid=f"fetch-{message_id}",
        original_filename=filename,
        media_type="photo",
        format=Path(filename).suffix.lstrip(".").upper() or "HEIC",
        capture_date="2026-11-24T12:00:00",
        original_filesize=1000,
        source_sha256="a" * 64,
        telegram_message_id=message_id,
        telegram_file_size=1000,
        upload_mode="document",
        status="verified",
        is_live_photo=is_live_photo,
        live_photo_id="LIVE-ID" if is_live_photo else None,
        companion_filename=companion_filename if is_live_photo else None,
        companion_telegram_message_id=companion_message_id if is_live_photo else None,
    )


@pytest.fixture
def tracker(tmp_path):
    instance = UploadTracker(db_path=tmp_path / "dayvault.db")
    yield instance
    instance.close()


@pytest.fixture
def loop_thread():
    lt = LoopThread()
    yield lt
    lt.close()


def make_fetcher(tmp_path, tracker, telegram, loop_thread, max_concurrent=3):
    events = EventBus(history_size=100)
    fetcher = MediaFetcher(
        engine=FakeEngine(telegram),
        tracker=tracker,
        events=events,
        cache_root=tmp_path / "cache",
        loop=loop_thread.loop,
        max_concurrent=max_concurrent,
        clock=time.monotonic,
    )
    return fetcher, events


def wait_until(cond, timeout=10.0, message="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.03)
    raise AssertionError(f"Timed out waiting for {message}")


def wait_for(final_states, fetcher, asset_id, timeout=10.0):
    deadline = time.monotonic() + timeout
    state = None
    while time.monotonic() < deadline:
        state = fetcher.state(asset_id)
        if state and state.get("state") in final_states:
            return state
        time.sleep(0.03)
    raise AssertionError(f"Timed out; last state: {state}")


def test_fetch_downloads_into_private_cache(tmp_path, tracker, loop_thread):
    message = document_message()
    payload = b"payload-bytes-1001"
    telegram = FakeTelegram(messages={555: message}, payloads={555: payload})
    row_id = add_upload(tracker)
    fetcher, events = make_fetcher(tmp_path, tracker, telegram, loop_thread)

    state = fetcher.start(row_id)
    assert state["state"] == "queued"
    final = wait_for({"success"}, fetcher, row_id)

    assert final["state"] == "success"
    target = fetcher.path_for(row_id)
    assert target.exists()
    assert target.read_bytes() == payload
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert fetcher.is_cached(row_id) is True

    types = [event["type"] for event in events.recent(20)]
    assert "media_fetched" in types
    assert "media_fetch_progress" in types

    angela = fetcher.state(row_id)
    assert "path" in angela  # internal state may carry the path

    fetcher.close()


def test_fetch_is_idempotent_single_flight(tmp_path, tracker, loop_thread):
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingTelegram(FakeTelegram):
        async def download_media(self, message, file=None, progress_callback=None):
            self.calls += 1
            Path(file).write_bytes(b"blocking")
            started.set()
            await release.wait()
            return str(file)

    message = document_message()
    telegram = BlockingTelegram(messages={555: message})
    row_id = add_upload(tracker)
    fetcher, _events = make_fetcher(tmp_path, tracker, telegram, loop_thread)

    first = fetcher.start(row_id)
    assert first["state"] in ("queued", "fetching")
    wait_until(started.is_set, timeout=5, message="download start")
    second = fetcher.start(row_id)
    assert second["state"] in ("queued", "fetching")

    loop_thread.loop.call_soon_threadsafe(release.set)
    wait_for({"success"}, fetcher, row_id)
    assert telegram.calls == 1
    fetcher.close()


def test_flood_wait_recovers_and_publishes(tmp_path, tracker, loop_thread, monkeypatch):
    monkeypatch.setattr(fetch_module, "MAX_FLOOD_WAIT_SECONDS", 1)

    class Floody(FakeTelegram):
        async def download_media(self, message, file=None, progress_callback=None):
            self.calls += 1
            if self.calls == 1:
                raise FloodWaitError(request=None, capture=2)
            Path(file).write_bytes(b"after-flood")
            return str(file)

    message = document_message()
    telegram = Floody(messages={555: message})
    row_id = add_upload(tracker)
    fetcher, events = make_fetcher(tmp_path, tracker, telegram, loop_thread)

    fetcher.start(row_id)
    final = wait_for({"success"}, fetcher, row_id, timeout=10)
    assert final["state"] == "success"
    types = [event["type"] for event in events.recent(40)]
    assert "media_flood" in types
    assert telegram.calls == 2
    fetcher.close()


def test_flood_wait_exhausted_surfaces_state(tmp_path, tracker, loop_thread, monkeypatch):
    monkeypatch.setattr(fetch_module, "MAX_FLOOD_WAIT_SECONDS", 1)

    class AlwaysFlood(FakeTelegram):
        async def download_media(self, message, file=None, progress_callback=None):
            raise FloodWaitError(request=None, capture=2)

    message = document_message()
    telegram = AlwaysFlood(messages={555: message})
    row_id = add_upload(tracker)
    fetcher, _events = make_fetcher(tmp_path, tracker, telegram, loop_thread)

    fetcher.start(row_id)
    final = wait_for({"flood"}, fetcher, row_id, timeout=15)
    assert final["retry_after"] == 1
    assert "rate limit" in (final["error"] or "").lower()
    assert fetcher.is_cached(row_id) is False
    fetcher.close()


def test_max_concurrent_downloads_are_respected(tmp_path, tracker, loop_thread):
    active = [0, 0]
    messages = {}
    payloads = {}
    rows = []
    for index in range(6):
        message_id = 555 + index
        messages[message_id] = document_message(
            filename=f"IMG_{index:04d}.JPG", message_id=message_id
        )
        payloads[message_id] = b"x" * 100
        rows.append(
            add_upload(
                tracker, message_id=message_id, filename=f"IMG_{index:04d}.JPG"
            )
        )
    telegram = FakeTelegram(messages=messages, payloads=payloads, active=active)
    fetcher, _events = make_fetcher(
        tmp_path, tracker, telegram, loop_thread, max_concurrent=3
    )

    for row_id in rows:
        fetcher.start(row_id)
    for row_id in rows:
        wait_for({"success"}, fetcher, row_id, timeout=15)

    assert active[1] <= 3
    assert all(fetcher.path_for(row_id).exists() for row_id in rows)
    fetcher.close()


def test_live_photo_fetches_motion_twin(tmp_path, tracker, loop_thread):
    still = document_message(filename="IMG_2001.HEIC", message_id=700)
    motion = document_message(filename="IMG_2001.MOV", message_id=701)
    telegram = FakeTelegram(
        messages={700: still, 701: motion},
        payloads={700: b"still-pixels", 701: b"motion-video"},
    )
    row_id = tracker.record_upload(
        uuid="live-fetch-1",
        original_filename="IMG_2001.HEIC",
        media_type="photo",
        format="HEIC",
        capture_date="2026-11-24T12:00:00",
        original_filesize=500,
        source_sha256="b" * 64,
        telegram_message_id=700,
        telegram_file_size=500,
        upload_mode="document",
        status="verified",
        is_live_photo=True,
        live_photo_id="LIVE-2001",
        companion_filename="IMG_2001.MOV",
        companion_telegram_message_id=701,
    )
    fetcher, _events = make_fetcher(tmp_path, tracker, telegram, loop_thread)

    fetcher.start(row_id)
    final = wait_for({"success"}, fetcher, row_id)
    assert final["state"] == "success"
    still_file = fetcher.path_for(row_id)
    motion_file = fetcher.companion_path_for(row_id)
    assert still_file.read_bytes() == b"still-pixels"
    assert motion_file.read_bytes() == b"motion-video"
    assert stat.S_IMODE(motion_file.stat().st_mode) == 0o600
    fetcher.close()


def test_missing_telegram_message_reports_error(tmp_path, tracker, loop_thread):
    row_id = add_upload(tracker, message_id=None)
    telegram = FakeTelegram(messages={})
    fetcher, _events = make_fetcher(tmp_path, tracker, telegram, loop_thread)

    fetcher.start(row_id)
    final = wait_for({"error"}, fetcher, row_id)
    assert "no telegram message" in (final["error"] or "").lower()
    fetcher.close()


def test_network_error_reports_state_not_exception(tmp_path, tracker, loop_thread):
    message = document_message()

    class Fail(FakeTelegram):
        pass

    telegram = Fail(messages={555: message})
    telegram.error = RuntimeError("network down")
    row_id = add_upload(tracker)
    fetcher, _events = make_fetcher(tmp_path, tracker, telegram, loop_thread)

    state = fetcher.start(row_id)
    assert state["state"] == "queued"
    final = wait_for({"error"}, fetcher, row_id)
    assert "network down" in (final["error"] or "")
    fetcher.close()


# --------------------------------------------------------------------------
# Web-layer integration: on-demand fetch + Range-serving of cached originals
# --------------------------------------------------------------------------
import http.client  # noqa: E402

from dayvault.preview import PreviewCache  # noqa: E402
from dayvault.settings import SettingsStore  # noqa: E402
from dayvault.web_server import WebApp, WebServer  # noqa: E402


class FakeMonitor:
    def get_power_snapshot(self):
        return {"available": True, "source": "AC", "battery_percent": 100}

    def get_network_status(self):
        return "online"

    def get_disk_status(self, path):
        return {"available": True, "free_bytes": 10**9}

    def staging_status(self, path):
        return {"state": "clean", "size_bytes": 0}


@pytest.fixture
def fetch_env(tmp_path, loop_thread):
    tracker = UploadTracker(db_path=tmp_path / "dayvault.db")
    settings = SettingsStore(path=tmp_path / "settings.json")
    message = document_message(filename="IMG_FETCH.JPG", message_id=600)
    payload = b"FULL-ORIGINAL-BYTES-600"
    telegram = FakeTelegram(messages={600: message}, payloads={600: payload})
    app = WebApp(
        tracker=tracker,
        settings=settings,
        events=EventBus(history_size=10),
        coordinator=FakeEngine(telegram),
        monitor=FakeMonitor(),
        staging_dir=tmp_path / "staging",
        engine=FakeEngine(telegram),
        loop=loop_thread.loop,
        preview_cache=PreviewCache(tmp_path / "cache"),
        static_dir=Path(__file__).resolve().parents[1] / "dayvault" / "static",
    )
    (tmp_path / "staging").mkdir(exist_ok=True)
    server = WebServer(
        app, host="127.0.0.1", port=0, lock_path=tmp_path / "web-fetch.lock"
    )
    host, port = server.start()
    yield {
        "app": app,
        "server": server,
        "tracker": tracker,
        "telegram": telegram,
        "port": port,
        "payload": payload,
    }
    server.stop()
    app.close_media_fetcher()
    tracker.close()


def web_request(port, method, path, parse_json=True):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    connection.request(method, path)
    response = connection.getresponse()
    raw = response.read()
    connection.close()
    parsed = None
    if raw and parse_json:
        try:
            parsed = __import__("json").loads(raw)
        except ValueError:
            parsed = raw
    return response, parsed, dict(response.getheaders()), raw


def test_web_fetch_preview_202_then_original_ranges(fetch_env):
    port = fetch_env["port"]
    tracker = fetch_env["tracker"]
    telegram = fetch_env["telegram"]
    payload = fetch_env["payload"]
    row_id = tracker.record_upload(
        uuid="web-fetch-1",
        original_filename="IMG_FETCH.JPG",
        media_type="photo",
        format="JPG",
        capture_date="2026-11-24T12:00:00",
        original_filesize=len(payload),
        source_sha256="c" * 64,
        telegram_message_id=600,
        telegram_file_size=len(payload),
        upload_mode="document",
        status="verified",
    )

    # Deterministically hold the download so the POST observes a pending state.
    gate = asyncio.Event()
    real_download = telegram.download_media

    async def gated_download(message, file=None, progress_callback=None):
        await gate.wait()
        return await real_download(message, file=file, progress_callback=progress_callback)

    telegram.download_media = gated_download
    loop = fetch_env["app"].loop

    # Original is not local yet -> on-demand fetch returns 202 with state.
    response, payload_json, _, _ = web_request(
        port, "POST", f"/api/gallery/assets/{row_id}/fetch"
    )
    assert response.status == 202
    assert payload_json["status"] == "fetching"
    assert payload_json["state"] in ("queued", "fetching")

    # Preview also reports fetching while the bytes are on the wire.
    response2, _, _, raw2 = web_request(
        port, "GET", f"/api/gallery/assets/{row_id}/preview", parse_json=False
    )
    assert response2.status == 202
    assert b'"fetching"' in raw2 or response2.getheader("Retry-After") == "2"

    loop.call_soon_threadsafe(gate.set)
    wait_until(
        lambda: fetch_env["app"].media_fetcher().is_cached(row_id),
        timeout=10,
        message="cached fetch",
    )

    # Detail now reports media_state success and is fetchable.
    response, detail, _, _ = web_request(
        port, "GET", f"/api/gallery/assets/{row_id}"
    )
    assert response.status == 200
    item = detail["item"]
    assert item["telegram_fetchable"] is True
    assert item["media_state"]["state"] == "success"

    # Original serves the fetched bytes verbatim with Range support.
    response, _, headers, full = web_request(
        port, "GET", f"/api/gallery/assets/{row_id}/original", parse_json=False
    )
    assert response.status == 200
    assert full == payload

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    connection.request(
        "GET", f"/api/gallery/assets/{row_id}/original", headers={"Range": "bytes=5-11"}
    )
    response = connection.getresponse()
    raw = response.read()
    connection.close()
    assert response.status == 206
    assert raw == payload[5:12]
    assert response.getheader("Content-Range") == f"bytes 5-11/{len(payload)}"


def test_web_fetch_disabled_without_engine(tmp_path):
    """Without an engine, gallery media stays SQLite-only (no fetcher)."""
    from dayvault.tracker import UploadTracker
    from dayvault.web_server import WebApp

    lt = LoopThread()
    tracker = UploadTracker(db_path=tmp_path / "db.sqlite")
    try:
        app = WebApp(
            tracker=tracker,
            settings=SettingsStore(path=tmp_path / "settings.json"),
            events=EventBus(history_size=4),
            coordinator=object(),
            monitor=FakeMonitor(),
            staging_dir=tmp_path / "staging",
            loop=lt.loop,
            static_dir=Path(__file__).resolve().parents[1] / "dayvault" / "static",
        )
        assert app.media_fetcher() is None
    finally:
        tracker.close()
        lt.close()
