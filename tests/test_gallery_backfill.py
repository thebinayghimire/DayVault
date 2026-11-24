"""
Hermetic tests for the M6 gallery backfill, log redaction and web wiring.

Backfill is SQLite-first and resumable: real JPEGs with and without EXIF are
written to disk, ledger rows point at them via ``exported_path``, and the
runner must create ``asset_meta`` + thumbnails without touching the network.
"""

import asyncio
import json
import logging
import os
import stat
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

import dayvault.backfill as backfill_module
import dayvault.security as security_module
from dayvault.backfill import BackfillBusyError, BackfillRunner
from dayvault.events import EventBus
from dayvault.metadata import META_VERSION, reset_thumb_store
from dayvault.security import (
    GalleryLogFilter,
    install_gallery_log_filter,
    redact_location,
)
from dayvault.tracker import UploadTracker


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------
def make_jpeg(path, size=(320, 240), color=(30, 90, 160), exif=None):
    image = Image.new("RGB", size, color)
    if exif is not None:
        raw = image.getexif()
        for key, value in exif.items():
            raw[key] = value
        image.save(path, exif=raw)
    else:
        image.save(path)
    return Path(path)


def add_upload(tracker, uuid, *, path=None, message_id=None, status="uploaded"):
    return tracker.record_upload(
        uuid=uuid,
        original_filename=f"{uuid}.JPG",
        media_type="photo",
        format="JPG",
        capture_date=None,
        original_filesize=100,
        source_sha256=uuid * 8,
        exported_path=str(path) if path else None,
        telegram_message_id=message_id,
        telegram_file_size=100 if message_id else None,
        upload_mode="document",
        status=status,
    )


class FakeMonitor:
    def __init__(self, power=None, network="online"):
        self._power = power or {"available": True, "source": "AC", "battery_percent": 100}
        self._network = network

    def get_power_snapshot(self):
        return dict(self._power)

    def get_network_status(self):
        return self._network


@pytest.fixture
def tracker(tmp_path, monkeypatch):
    monkeypatch.setenv("DAYVAULT_THUMBS_PATH", str(tmp_path / "thumbs-test.db"))
    reset_thumb_store()
    instance = UploadTracker(db_path=tmp_path / "dayvault.db")
    yield instance
    instance.close()
    reset_thumb_store()


def make_runner(tracker, *, tmp_path, monitor=None, events=None, **kwargs):
    return BackfillRunner(
        tracker,
        monitor=monitor or FakeMonitor(),
        events=events,
        **kwargs,
    )


def meta_row(tracker, asset_id):
    return tracker.get_asset_meta(asset_id)


# ---------------------------------------------------------------------------
# Backfill runner
# ---------------------------------------------------------------------------
def test_backfill_indexes_uploads_missing_metadata(tmp_path, tracker):
    with_exif = make_jpeg(tmp_path / "a.jpg", exif={0x010F: "SampleMaker"})
    without = make_jpeg(tmp_path / "b.jpg")
    row_a = add_upload(tracker, "bf-a", path=with_exif)
    row_b = add_upload(tracker, "bf-b", path=without)

    runner = make_runner(tracker, tmp_path=tmp_path)
    assert set(runner.candidates()) == {row_a, row_b}

    snapshot = runner.run()
    assert snapshot["state"] == "idle"
    assert snapshot["done"] == 2
    assert snapshot["skipped"] == 0
    assert snapshot["failed"] == 0

    meta = meta_row(tracker, row_a)
    assert meta is not None
    assert meta["width"] == 320
    assert meta["height"] == 240
    assert meta["meta_version"] == META_VERSION
    # The row without EXIF still gets dimensions from the file.
    assert meta_row(tracker, row_b)["width"] == 320

    # Thumbnails were written.
    from dayvault.metadata import get_thumb_store

    store = get_thumb_store()
    assert store.get(row_a) is not None
    assert store.get(row_b) is not None


def test_backfill_is_idempotent_and_resumable(tmp_path, tracker):
    path = make_jpeg(tmp_path / "a.jpg")
    row_a = add_upload(tracker, "bf-idem", path=path)
    runner = make_runner(tracker, tmp_path=tmp_path)
    first = runner.run()
    assert first["done"] == 1
    assert tracker.gallery_backfill_pending() == 0
    assert runner.candidates() == []

    second = runner.run()
    assert second["done"] == 0
    assert second["total"] == 0

    # A brand-new upload appears as a fresh candidate on the next pass.
    row_b = add_upload(tracker, "bf-new", path=make_jpeg(tmp_path / "c.jpg"))
    assert runner.candidates() == [row_b]
    third = runner.run()
    assert third["done"] == 1
    assert meta_row(tracker, row_b) is not None


def test_backfill_limit_bounds_the_pass(tmp_path, tracker):
    for index in range(5):
        add_upload(
            tracker, f"bf-lim-{index}", path=make_jpeg(tmp_path / f"l{index}.jpg")
        )
    runner = make_runner(tracker, tmp_path=tmp_path, limit=2)
    snapshot = runner.run()
    assert snapshot["total"] == 2
    assert snapshot["done"] == 2
    assert tracker.gallery_backfill_pending() == 3


def test_backfill_redownload_refreshes_stale_meta_version(tmp_path, tracker):
    path = make_jpeg(tmp_path / "a.jpg")
    row_a = add_upload(tracker, "bf-stale", path=path)
    make_runner(tracker, tmp_path=tmp_path).run()
    assert tracker.gallery_backfill_pending() == 0

    # Simulate an older extraction whose meta_version predates META_VERSION.
    with tracker._lock:
        tracker.conn.execute(
            "UPDATE asset_meta SET meta_version = 0 WHERE asset_id = ?", (row_a,)
        )

    assert tracker.gallery_backfill_pending() == 0  # default pass ignores stale
    assert tracker.gallery_backfill_pending(redownload=True) == 1

    runner = make_runner(tracker, tmp_path=tmp_path, redownload=True)
    assert runner.candidates() == [row_a]
    snapshot = runner.run()
    assert snapshot["done"] == 1
    assert meta_row(tracker, row_a)["meta_version"] == META_VERSION


def test_backfill_skips_non_local_sources(tmp_path, tracker):
    row = add_upload(tracker, "bf-remote", path=None)  # transient iCloud stream
    row2 = add_upload(tracker, "bf-missing", path=tmp_path / "does-not-exist.jpg")
    runner = make_runner(tracker, tmp_path=tmp_path)
    snapshot = runner.run()
    assert snapshot["done"] == 0
    assert snapshot["skipped"] == 2
    assert snapshot["failed"] == 0
    assert meta_row(tracker, row) is None
    assert meta_row(tracker, row2) is None
    # Skipped rows stay candidates for a future run.
    assert set(runner.candidates()) == {row, row2}


def test_backfill_ignores_uploads_without_success_status(tmp_path, tracker):
    pending = add_upload(
        tracker, "bf-pending", path=make_jpeg(tmp_path / "p.jpg"), status="pending"
    )
    failed = add_upload(
        tracker, "bf-failed", path=make_jpeg(tmp_path / "f.jpg"), status="failed"
    )
    runner = make_runner(tracker, tmp_path=tmp_path)
    assert runner.candidates() == []
    snapshot = runner.run()
    assert snapshot["total"] == 0
    assert meta_row(tracker, pending) is None
    assert meta_row(tracker, failed) is None


def test_backfill_offline_guard_stops_before_processing(tmp_path, tracker):
    add_upload(tracker, "bf-net", path=make_jpeg(tmp_path / "n.jpg"))
    runner = make_runner(
        tracker, tmp_path=tmp_path, monitor=FakeMonitor(network="offline")
    )
    snapshot = runner.run()
    assert snapshot["state"] == "idle"
    assert snapshot["done"] == 0
    assert "offline" in (snapshot["last_error"] or "")
    assert meta_row(tracker, 1) is None


def test_backfill_low_battery_guard_stops_early(tmp_path, tracker):
    add_upload(tracker, "bf-bat", path=make_jpeg(tmp_path / "bat.jpg"))
    runner = make_runner(
        tracker,
        tmp_path=tmp_path,
        monitor=FakeMonitor(
            power={"available": True, "source": "Battery", "battery_percent": 12}
        ),
    )
    snapshot = runner.run()
    assert snapshot["done"] == 0
    assert "battery" in (snapshot["last_error"] or "")

    # On AC power the same runner proceeds.
    runner.monitor = FakeMonitor(
        power={"available": True, "source": "AC", "battery_percent": 12}
    )
    second = runner.run()
    assert second["done"] == 1


def test_backfill_cancellation_stops_between_assets(tmp_path, tracker):
    rows = [
        add_upload(tracker, f"bf-can-{i}", path=make_jpeg(tmp_path / f"k{i}.jpg"))
        for i in range(4)
    ]
    runner = make_runner(tracker, tmp_path=tmp_path)

    def cancel_after_first(snapshot):
        if snapshot["done"] >= 1:
            runner.request_cancel()

    runner._progress = cancel_after_first
    snapshot = runner.run()
    assert snapshot["last_error"] == "cancelled"
    assert 1 <= snapshot["done"] < 4
    # Remaining assets are still candidates for the next pass.
    remaining = runner.candidates()
    assert 0 < len(remaining) < 4
    assert set(remaining).isdisjoint(rows[: snapshot["done"]])


def test_backfill_publishes_sse_events(tmp_path, tracker):
    for index in range(3):
        add_upload(tracker, f"bf-ev-{index}", path=make_jpeg(tmp_path / f"e{index}.jpg"))
    events = EventBus(history_size=50)
    runner = make_runner(tracker, tmp_path=tmp_path, events=events)
    snapshot = runner.run()
    assert snapshot["done"] == 3

    types = [event["type"] for event in events.recent(50)]
    assert "backfill_started" in types
    assert "backfill_progress" in types
    assert "backfill_completed" in types
    completed = [e for e in events.recent(50) if e["type"] == "backfill_completed"][0]
    assert completed["data"]["done"] == 3


def test_backfill_busy_guard(tmp_path, tracker):
    runner = make_runner(tracker, tmp_path=tmp_path)
    with tracker._lock:
        tracker.conn.execute("SELECT 1")  # no-op; just exercise lock path
    runner._update(active=True)
    with pytest.raises(BackfillBusyError):
        runner.run()


def test_backfill_cli_prints_summary_and_cache_clear(tmp_path, tracker, monkeypatch, capsys):
    from types import SimpleNamespace

    from dayvault.cli import cmd_backfill_metadata, cmd_cache_clear

    add_upload(tracker, "bf-cli", path=make_jpeg(tmp_path / "cli.jpg"))

    class FakeSystemMonitor:
        def get_power_snapshot(self):
            return {"available": True, "source": "AC", "battery_percent": 100}

        def get_network_status(self):
            return "online"

    # Patch the classes the CLI functions import lazily so they run against
    # the hermetic tracker and never touch ~/.dayvault.
    monkeypatch.setattr("dayvault.tracker.UploadTracker", lambda: tracker)
    monkeypatch.setattr("dayvault.system_monitor.SystemMonitor", FakeSystemMonitor)
    monkeypatch.setattr(
        "dayvault.preview.clear_all_caches",
        lambda: {
            "thumbs": {"removed": 3, "freed_bytes": 900},
            "previews": {"removed": 5, "freed_bytes": 1200},
        },
    )

    args = SimpleNamespace(limit=10, redownload=False, json=False)
    cmd_backfill_metadata(args)
    out = capsys.readouterr().out
    assert "Completed: 1" in out
    assert "Remaining: 0" in out

    cmd_cache_clear(args)
    out2 = capsys.readouterr().out
    assert "gallery cache clear" in out2.lower()
    assert "removed 3" in out2
    assert "rebuildable" in out2.lower()


# ---------------------------------------------------------------------------
# Log redaction
# ---------------------------------------------------------------------------
def test_redact_location_masks_coordinates_and_places():
    text = (
        "Uploaded IMG_20241124_123456.jpg at lat=27.671 lon=85.429 "
        "place=Bhaktapur city=Kathmandu with coords 27.717245, 85.323961"
    )
    scrubbed = redact_location(text)
    assert "27.671" not in scrubbed
    assert "85.429" not in scrubbed
    assert "Bhaktapur" not in scrubbed
    assert "Kathmandu" not in scrubbed
    assert "27.717245, 85.323961" not in scrubbed
    assert "[REDACTED]" in scrubbed
    # The filename survives untouched.
    assert "IMG_20241124_123456.jpg" in scrubbed


def test_redact_location_leaves_plain_filenames_and_integer_pairs():
    # Integer pairs and plain filenames are never mistaken for coordinates.
    text = "Stored IMG_20241124_123456.jpg sizes 1024, 768 at 400x300"
    assert redact_location(text) == text
    # Decimal pairs that look like coordinates are still caught (a version
    # pair such as "1.4, 3.2" is intentionally redacted too: conservative).
    assert "[REDACTED]" in redact_location("found 27.717245,85.323961 here")


def test_gallery_log_filter_scrubs_info_but_keeps_debug(tmp_path):
    logger = logging.getLogger("dayvault.gallery.test")
    logger.setLevel(logging.DEBUG)
    filter_instance = GalleryLogFilter()
    logger.addFilter(filter_instance)
    try:
        records = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(record.getMessage())
        logger.addHandler(handler)

        logger.info("lat=27.671 lon=85.429 place=Bhaktapur file IMG_1.jpg")
        logger.debug("debug keeps lat=27.671 place=Bhaktapur intact")
        logger.info("Plain filename IMG_20241124_123456.jpg uploaded")
        assert "27.671" not in records[0]
        assert "Bhaktapur" not in records[0]
        assert "[REDACTED]" in records[0]
        assert records[1] == "debug keeps lat=27.671 place=Bhaktapur intact"
        assert records[2] == "Plain filename IMG_20241124_123456.jpg uploaded"
    finally:
        logger.removeFilter(filter_instance)
        for handler in list(logger.handlers):
            logger.removeHandler(handler)


def test_install_gallery_log_filter_is_idempotent():
    logger = logging.getLogger("dayvault.install.test")
    for existing in list(logger.filters):
        logger.removeFilter(existing)
    install_gallery_log_filter(logger)
    install_gallery_log_filter(logger)
    count = sum(1 for f in logger.filters if isinstance(f, GalleryLogFilter))
    assert count == 1
    for f in list(logger.filters):
        logger.removeFilter(f)


# ---------------------------------------------------------------------------
# Web layer
# ---------------------------------------------------------------------------
def test_web_backfill_state_and_start(tmp_path, tracker, monkeypatch):
    import http.client

    from dayvault.settings import SettingsStore
    from dayvault.web_server import WebApp, WebServer

    add_upload(tracker, "bf-web", path=make_jpeg(tmp_path / "w.jpg"))

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    class FakeCoordinator:
        def is_running(self):
            return False

    class FakeMonitor:
        def get_power_snapshot(self):
            return {"available": True, "source": "AC", "battery_percent": 100}

        def get_network_status(self):
            return "online"

    app = WebApp(
        tracker=tracker,
        settings=SettingsStore(path=tmp_path / "settings.json"),
        events=EventBus(history_size=20),
        coordinator=FakeCoordinator(),
        monitor=FakeMonitor(),
        staging_dir=tmp_path / "staging",
        engine=None,
        loop=loop,
        static_dir=Path(__file__).resolve().parents[1] / "dayvault" / "static",
    )
    (tmp_path / "staging").mkdir(exist_ok=True)
    server = WebServer(app, host="127.0.0.1", port=0, lock_path=tmp_path / "bf.lock")
    host, port = server.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        connection.request("GET", "/api/gallery/backfill")
        response = connection.getresponse()
        payload = json.loads(response.read())
        connection.close()
        assert response.status == 200
        assert payload["backfill"]["state"] == "idle"
        assert payload["backfill"]["pending"] == 1

        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        connection.request("POST", "/api/gallery/backfill?limit=10")
        response = connection.getresponse()
        payload = json.loads(response.read())
        connection.close()
        assert response.status == 202
        assert payload["backfill"]["state"] in ("running", "idle")

        deadline = time.monotonic() + 10
        pending = -1
        while time.monotonic() < deadline:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
            connection.request("GET", "/api/gallery/backfill")
            response = connection.getresponse()
            payload = json.loads(response.read())
            connection.close()
            pending = payload["backfill"]["pending"]
            if pending == 0:
                break
            time.sleep(0.05)
        assert pending == 0
        assert meta_row(tracker, 1) is not None
    finally:
        server.stop()
        app.close_media_fetcher()
        tracker.close()
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=3)
        loop.close()
