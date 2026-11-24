"""
Extended tests for dayvault.tracker — migrations, pagination, metrics, retries,
sync sessions, cleanup recording, and thread safety.
"""

import threading

import pytest

from dayvault.tracker import UploadTracker


@pytest.fixture
def tracker(tmp_path):
    instance = UploadTracker(db_path=tmp_path / "dayvault.db")
    yield instance
    instance.close()


def add(
    tracker,
    uuid,
    *,
    status="uploaded",
    media_type="photo",
    filename=None,
    size=100,
    attempt_count=1,
    message_id=None,
    notes=None,
):
    return tracker.record_upload(
        uuid=uuid,
        original_filename=filename or f"{uuid}.HEIC",
        media_type=media_type,
        format="HEIC" if media_type == "photo" else "MOV",
        capture_date=None,
        original_filesize=size,
        source_sha256=uuid * 8,
        status=status,
        attempt_count=attempt_count,
        telegram_message_id=message_id,
        notes=notes,
    )


def test_schema_contains_new_columns(tracker):
    columns = {
        row[1] for row in tracker.conn.execute("PRAGMA table_info(uploads)").fetchall()
    }
    for name in (
        "uploaded_at",
        "attempt_count",
        "last_error",
        "sync_session_id",
        "cleanup_verified",
        "cleanup_timestamp",
        "is_live_photo",
        "live_photo_id",
        "companion_filename",
        "companion_filesize",
        "companion_sha256",
        "companion_telegram_message_id",
        "companion_telegram_file_id",
    ):
        assert name in columns

    restore_columns = {
        row[1] for row in tracker.conn.execute("PRAGMA table_info(restores)").fetchall()
    }
    for name in ("is_live_photo", "companion_restored_path"):
        assert name in restore_columns

    tables = {
        row[0]
        for row in tracker.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "sync_sessions" in tables


def test_telegram_delivery_sets_uploaded_at_and_status(tracker):
    row_id = add(tracker, "a", status="pending")
    tracker.update_telegram_delivery(row_id, 4242, "file-id", 123)
    row = tracker.get_upload(row_id)
    assert row["status"] == "uploaded"
    assert row["telegram_message_id"] == 4242
    assert row["telegram_file_id"] == "file-id"
    assert row["telegram_file_size"] == 123
    assert row["uploaded_at"] is not None


def test_update_verification_marks_verified(tracker):
    row_id = add(tracker, "b")
    tracker.update_verification(
        row_id,
        downloaded_sha256="a" * 64,
        integrity_match=True,
        recompression_detected=False,
        notes="bit exact",
    )
    row = tracker.get_upload(row_id)
    assert row["status"] == "verified"
    assert row["integrity_match"] == 1
    assert row["recompression_detected"] == 0
    assert row["downloaded_sha256"] == "a" * 64
    assert row["verification_timestamp"] is not None


def test_record_cleanup_persists_verification(tracker):
    row_id = add(tracker, "c", notes="streamed")
    tracker.record_cleanup(row_id, True)
    row = tracker.get_upload(row_id)
    assert row["cleanup_verified"] == 1
    assert row["cleanup_timestamp"] is not None
    assert row["notes"] == "streamed"

    tracker.record_cleanup(row_id, False, "still present")
    row = tracker.get_upload(row_id)
    assert row["cleanup_verified"] == 0
    assert "still present" in row["notes"]


def test_mark_failed_sanitizes_error(tracker):
    row_id = add(tracker, "d")
    tracker.mark_failed(row_id, RuntimeError("password=hunter2"))
    row = tracker.get_upload(row_id)
    assert row["status"] == "failed"
    assert "hunter2" not in row["last_error"]


def test_mark_interrupted(tracker):
    row_id = add(tracker, "e")
    tracker.mark_interrupted(row_id)
    row = tracker.get_upload(row_id)
    assert row["status"] == "interrupted"


def test_reconcile_pending_only_without_telegram_ack(tracker):
    pending = add(tracker, "f", status="pending")
    acknowledged = add(tracker, "g", status="pending", message_id=99)
    count = tracker.reconcile_pending("restart")
    assert count == 1
    assert tracker.get_upload(pending)["status"] == "interrupted"
    assert tracker.get_upload(acknowledged)["status"] == "pending"


def test_prepare_retry_increments_attempts(tracker):
    failed = add(tracker, "h", status="failed", attempt_count=2)
    tracker.mark_failed(failed, "boom")
    assert tracker.prepare_retry(failed) is True
    row = tracker.get_upload(failed)
    assert row["status"] == "pending"
    assert row["attempt_count"] == 3
    assert row["last_error"] is None

    success = add(tracker, "i", status="uploaded")
    assert tracker.prepare_retry(success) is False


def test_retry_excluded_and_eligible(tracker):
    # Exhausted retries.
    exhausted = add(tracker, "j", status="failed", attempt_count=3)
    tracker.mark_failed(exhausted, "boom")
    # Still eligible.
    eligible = add(tracker, "k", status="failed", attempt_count=1)
    tracker.mark_failed(eligible, "boom")
    # Failed but already succeeded elsewhere.
    add(tracker, "l", status="verified")
    add(tracker, "l", status="failed", attempt_count=5)

    excluded = tracker.get_retry_excluded_uuids(3)
    assert "j" in excluded
    assert "k" not in excluded
    assert "l" not in excluded

    rows = tracker.get_eligible_failed(3)
    assert [row["uuid"] for row in rows] == ["k"]


def test_list_uploads_pagination_filters_and_sort(tracker):
    add(tracker, "p1", filename="IMG_1.HEIC", media_type="photo", size=10)
    add(tracker, "v1", filename="VID_1.MOV", media_type="video", size=20, status="failed")
    add(tracker, "p2", filename="IMG_2.HEIC", media_type="photo", size=30, status="verified")
    add(tracker, "p3", filename="IMG_3.HEIC", media_type="photo", size=40, status="interrupted")
    add(tracker, "v2", filename="VID_2.MOV", media_type="video", size=50, status="uploaded")

    items, total = tracker.list_uploads(page=1, limit=2)
    assert total == 5
    assert len(items) == 2

    items, total = tracker.list_uploads(page=3, limit=2)
    assert total == 5
    assert len(items) == 1

    photos, total = tracker.list_uploads(filter_name="photos")
    assert total == 3

    videos, total = tracker.list_uploads(filter_name="videos")
    assert total == 2

    uploaded, total = tracker.list_uploads(filter_name="uploaded")
    assert total == 3  # uploaded + verified

    failed, total = tracker.list_uploads(filter_name="failed")
    assert total == 2  # failed + interrupted

    verified, total = tracker.list_uploads(filter_name="verified")
    assert total == 1

    oldest, _ = tracker.list_uploads(sort="oldest")
    assert oldest[0]["uuid"] == "p1"


def test_list_uploads_search_escapes_like_wildcards(tracker):
    add(tracker, "w1", filename="100%_done.HEIC")
    add(tracker, "w2", filename="ordinary.HEIC")

    items, total = tracker.list_uploads(search="100%")
    assert total == 1
    assert items[0]["uuid"] == "w1"

    items, total = tracker.list_uploads(search="%")
    assert total == 1
    assert items[0]["uuid"] == "w1"

    items, total = tracker.list_uploads(search="ordinary")
    assert total == 1
    assert items[0]["uuid"] == "w2"


def test_list_uploads_searches_telegram_message_id(tracker):
    add(tracker, "m1", message_id=987654)
    add(tracker, "m2", message_id=111111)
    items, total = tracker.list_uploads(search="987654")
    assert total == 1
    assert items[0]["uuid"] == "m1"


def test_get_metrics_only_counts_successes(tracker):
    add(tracker, "s1", media_type="photo", size=100, status="uploaded")
    add(tracker, "s2", media_type="photo", size=200, status="verified")
    add(tracker, "s3", media_type="video", size=300, status="verified_preview")
    add(tracker, "s4", media_type="photo", size=400, status="failed")
    add(tracker, "s5", media_type="video", size=500, status="pending")

    metrics = tracker.get_metrics()
    assert metrics["photos"] == 2
    assert metrics["videos"] == 1
    assert metrics["total"] == 3
    assert metrics["bytes"] == 600
    assert metrics["failed"] == 1
    assert metrics["pending"] == 1
    assert metrics["last_success_timestamp"] is not None


def test_successful_uuid_queries(tracker):
    add(tracker, "ok", status="verified")
    add(tracker, "bad", status="failed")
    assert tracker.get_successful_uuids() == {"ok"}
    assert tracker.is_uploaded(uuid="ok") is True
    assert tracker.is_uploaded(uuid="bad") is False


def test_sync_session_lifecycle(tracker):
    tracker.create_sync_session(
        "sync_1", "scheduled", "preview", "all", started_at="2026-11-14T10:00:00+00:00"
    )
    finished = tracker.finish_sync_session(
        "sync_1",
        status="completed",
        ended_at="2026-11-14T10:01:00+00:00",
        items_discovered=10,
        items_uploaded=4,
        items_skipped=5,
        items_failed=1,
        bytes_transferred=1234,
        report_text="DayVault Sync Report",
    )
    assert finished["status"] == "completed"
    assert finished["duration_seconds"] == 60.0
    assert finished["items_uploaded"] == 4
    assert finished["bytes_transferred"] == 1234
    assert finished["report_text"] == "DayVault Sync Report"

    assert tracker.get_last_sync_session()["id"] == "sync_1"
    assert tracker.get_last_successful_sync()["id"] == "sync_1"
    assert len(tracker.list_sync_sessions()) == 1


def test_sync_session_failure_is_not_successful(tracker):
    tracker.create_sync_session("sync_2", "manual", "preview", "photos")
    tracker.finish_sync_session("sync_2", status="failed", error="password=oops")
    assert tracker.get_last_successful_sync() is None
    session = tracker.get_last_sync_session()
    assert session["status"] == "failed"
    assert "oops" not in (session["error"] or "")


def test_status_counts_and_connection(tracker):
    add(tracker, "x1", status="uploaded")
    add(tracker, "x2", status="failed")
    assert tracker.get_status_counts() == {"uploaded": 1, "failed": 1}
    assert tracker.connection_ok() is True


def test_concurrent_writes_are_serialized(tracker):
    def worker(offset):
        for index in range(10):
            add(tracker, f"t{offset}-{index}")

    threads = [threading.Thread(target=worker, args=(offset,)) for offset in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(tracker.get_all_uploads()) == 40
    assert tracker.connection_ok() is True


def test_live_photo_twin_lifecycle(tracker):
    # Standard item
    add(tracker, "std-1", status="uploaded")

    # Live photo item
    live_row_id = tracker.record_upload(
        uuid="live-uuid-1",
        original_filename="IMG_1001.HEIC",
        media_type="photo",
        format="HEIC",
        capture_date="2026-11-24T10:00:00Z",
        original_filesize=2_500_000,
        source_sha256="still-sha-256",
        is_live_photo=True,
        live_photo_id="APPLE-LIVE-UUID-999",
        companion_filename="IMG_1001.MOV",
        companion_filesize=15_000_000,
        companion_sha256="motion-sha-256",
    )

    row = tracker.get_upload(live_row_id)
    assert row["is_live_photo"] == 1
    assert row["live_photo_id"] == "APPLE-LIVE-UUID-999"
    assert row["companion_filename"] == "IMG_1001.MOV"
    assert row["companion_filesize"] == 15_000_000
    assert row["companion_sha256"] == "motion-sha-256"
    assert row["status"] == "pending"

    # Simulate Telegram dual delivery
    tracker.update_live_photo_delivery(
        row_id=live_row_id,
        telegram_message_id=5001,
        companion_telegram_message_id=5002,
        telegram_file_id="still-file-id",
        telegram_file_size=2_400_000,
        companion_telegram_file_id="motion-file-id",
    )

    updated = tracker.get_upload(live_row_id)
    assert updated["status"] == "uploaded"
    assert updated["telegram_message_id"] == 5001
    assert updated["companion_telegram_message_id"] == 5002
    assert updated["telegram_file_id"] == "still-file-id"
    assert updated["companion_telegram_file_id"] == "motion-file-id"
    assert updated["uploaded_at"] is not None

    # Filter test: live filter
    live_items, total = tracker.list_uploads(filter_name="live")
    assert total == 1
    assert live_items[0]["uuid"] == "live-uuid-1"

    # Restore ledger tracking with live photo
    restore_id = "rest_live_1"
    tracker.create_restore(
        restore_id=restore_id,
        upload_id=live_row_id,
        uuid="live-uuid-1",
        filename="IMG_1001.HEIC",
        destination_path="/tmp/IMG_1001.HEIC",
        is_live_photo=True,
    )
    r_initial = tracker.get_restore(restore_id)
    assert r_initial["is_live_photo"] == 1
    assert r_initial["status"] == "pending"

    tracker.finish_restore(
        restore_id=restore_id,
        status="completed",
        companion_restored_path="/tmp/IMG_1001.MOV",
        bytes_transferred=17_500_000,
        integrity_match=True,
    )
    r_final = tracker.get_restore(restore_id)
    assert r_final["status"] == "completed"
    assert r_final["companion_restored_path"] == "/tmp/IMG_1001.MOV"
    assert r_final["integrity_match"] == 1

