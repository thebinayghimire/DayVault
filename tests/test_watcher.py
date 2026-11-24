"""
Tests for dayvault.watcher — macOS kqueue reactive WAL watcher with debounce.
"""

import time
from unittest.mock import MagicMock
from pathlib import Path

import pytest
from dayvault.watcher import PhotosWALWatcher


def test_watcher_lifecycle_start_stop(tmp_path):
    wal_file = tmp_path / "Photos.sqlite-wal"
    wal_file.write_bytes(b"init")

    callback = MagicMock()
    watcher = PhotosWALWatcher(
        callback=callback,
        wal_path=wal_file,
        database_dir=tmp_path,
        debounce_seconds=0.2,
    )

    status_initial = watcher.status()
    assert status_initial["running"] is False
    assert status_initial["wal_exists"] is True
    assert status_initial["debounce_seconds"] == 0.2

    watcher.start()
    assert watcher.is_running() is True
    time.sleep(0.05)

    watcher.stop()
    assert watcher.is_running() is False


def test_watcher_detects_wal_write_and_debounces(tmp_path):
    wal_file = tmp_path / "Photos.sqlite-wal"
    wal_file.write_bytes(b"initial-header")

    callback = MagicMock()
    watcher = PhotosWALWatcher(
        callback=callback,
        wal_path=wal_file,
        database_dir=tmp_path,
        debounce_seconds=0.2,
    )

    watcher.start()
    try:
        time.sleep(0.1)

        # Rapidly write to the WAL file 4 times
        for i in range(4):
            with open(wal_file, "ab") as f:
                f.write(f"wal-frame-{i}\n".encode())
                f.flush()
            time.sleep(0.03)

        # Total elapsed is ~0.12s, which is within the 0.2s debounce window
        assert callback.call_count == 0

        # Wait for debounce window to settle (> 0.25s)
        time.sleep(0.35)

        # Should have coalesced into exactly ONE trigger
        assert callback.call_count == 1
        callback.assert_called_with("fsevents")

        st = watcher.status()
        assert st["trigger_count"] == 1
        assert st["last_event_at"] is not None
    finally:
        watcher.stop()


def test_watcher_manual_trigger_now(tmp_path):
    wal_file = tmp_path / "Photos.sqlite-wal"
    wal_file.write_bytes(b"")

    callback = MagicMock()
    watcher = PhotosWALWatcher(
        callback=callback,
        wal_path=wal_file,
        database_dir=tmp_path,
        debounce_seconds=0.1,
    )

    watcher.trigger_now()
    time.sleep(0.2)
    assert callback.call_count == 1


def test_watcher_fallback_polling(tmp_path):
    wal_file = tmp_path / "Photos.sqlite-wal"
    wal_file.write_bytes(b"first")

    callback = MagicMock()
    watcher = PhotosWALWatcher(
        callback=callback,
        wal_path=wal_file,
        database_dir=tmp_path,
        debounce_seconds=0.1,
    )

    # Directly test the fallback polling path
    import threading
    t = threading.Thread(target=watcher._run_fallback_polling, daemon=True)
    t.start()
    try:
        time.sleep(0.1)
        # Update file mtime and content
        time.sleep(0.02)
        wal_file.write_bytes(b"second-content")
        time.sleep(0.25)
        assert callback.call_count >= 1
    finally:
        watcher._stop_event.set()
        t.join(timeout=1.0)
