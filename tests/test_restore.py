"""
Tests for dayvault.restore — verified restore, naming, cleanup, and ledger.
"""

import asyncio
import hashlib
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.tl.types import (
    DocumentAttributeFilename,
    MessageMediaDocument,
    MessageMediaPhoto,
)

from dayvault.events import EventBus
from dayvault.restore import (
    RestoreBusyError,
    RestoreService,
    RestoreUnavailableError,
    restore_filename,
)
from dayvault.tracker import UploadTracker


class FakeEngine:
    def __init__(self, telegram):
        self.telegram = telegram

    async def require_telegram(self):
        return self.telegram


class FakeTelegram:
    def __init__(self, message, content=b"payload", error=None):
        self.message = message
        self.content = content
        self.error = error
        self.client = self
        self.downloads = 0

    async def get_messages(self, entity, ids=None):
        if self.error:
            raise self.error
        if isinstance(self.message, dict):
            return self.message.get(ids)
        return self.message

    async def download_media(self, message, file=None, progress_callback=None):
        if self.error:
            raise self.error
        self.downloads += 1
        path = Path(file)
        if isinstance(self.content, dict):
            payload = self.content.get(getattr(message, "id", None), b"live-data")
        else:
            payload = self.content
        path.write_bytes(payload)
        if progress_callback:
            progress_callback(len(payload), len(payload))
        return str(path)


def document_message(filename="IMG_0001.HEIC", mime_type="image/heic"):
    return SimpleNamespace(
        id=555,
        media=MessageMediaDocument(
            document=SimpleNamespace(
                id=123,
                attributes=[DocumentAttributeFilename(file_name=filename)],
                mime_type=mime_type,
            )
        ),
    )


def photo_message():
    return SimpleNamespace(
        id=555,
        media=MessageMediaPhoto(photo=SimpleNamespace(id=456)),
    )


def add_upload(
    tracker,
    *,
    uuid="asset-1",
    filename="IMG_0001.HEIC",
    content=b"payload",
    upload_mode="document",
    status="verified",
    message_id=555,
    size=None,
):
    return tracker.record_upload(
        uuid=uuid,
        original_filename=filename,
        media_type="photo",
        format=Path(filename).suffix.lstrip(".").upper() or "HEIC",
        capture_date=None,
        original_filesize=len(content),
        source_sha256=hashlib.sha256(content).hexdigest(),
        telegram_message_id=message_id,
        telegram_file_size=len(content) if size is None else size,
        upload_mode=upload_mode,
        status=status,
    )


def make_service(tmp_path, tracker, telegram, monitor=None):
    events = EventBus(history_size=100)
    service = RestoreService(
        tracker=tracker,
        engine=FakeEngine(telegram),
        events=events,
        monitor=monitor,
        restore_dir=tmp_path / "restore",
    )
    return service, events


@pytest.fixture
def tracker(tmp_path):
    instance = UploadTracker(db_path=tmp_path / "dayvault.db")
    yield instance
    instance.close()


@pytest.mark.asyncio
async def test_document_restore_is_verified_and_private(tmp_path, tracker):
    content = b"bit-exact payload"
    row_id = add_upload(tracker, content=content)
    telegram = FakeTelegram(document_message(), content=content)
    service, events = make_service(tmp_path, tracker, telegram)

    result = await service.restore_now(row_id)

    assert result["ok"] is True
    assert result["filename"] == "IMG_0001.HEIC"
    assert result["verified"] is True
    assert result["integrity_match"] is True
    assert result["size_bytes"] == len(content)
    target = Path(result["destination_path"].replace("~", str(Path.home())))
    assert target.exists()
    assert target.read_bytes() == content
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert list(target.parent.glob(".dayvault-restore-*")) == []

    restores, total = tracker.list_restores()
    assert total == 1
    assert restores[0]["status"] == "completed"
    assert restores[0]["integrity_match"] == 1
    assert restores[0]["expected_sha256"] == restores[0]["actual_sha256"]
    assert restores[0]["completed_at"] is not None

    types = [event["type"] for event in events.recent(20)]
    assert "restore_started" in types
    assert "restore_completed" in types


@pytest.mark.asyncio
async def test_conflict_restore_uses_suffix_and_preserves_existing(tmp_path, tracker):
    content = b"new payload"
    row_id = add_upload(tracker, content=content)
    telegram = FakeTelegram(document_message(), content=content)
    service, _events = make_service(tmp_path, tracker, telegram)

    existing = tmp_path / "restore" / "IMG_0001.HEIC"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"old file")

    result = await service.restore_now(row_id)

    assert result["filename"] == "IMG_0001 (1).HEIC"
    assert result["conflict_renamed"] is True
    assert existing.read_bytes() == b"old file"
    assert (existing.parent / "IMG_0001 (1).HEIC").read_bytes() == content
    row = tracker.list_restores()[0][0]
    assert row["conflict_renamed"] == 1
    assert row["filename"] == "IMG_0001 (1).HEIC"
    assert row["destination_path"].endswith("IMG_0001 (1).HEIC")


@pytest.mark.asyncio
async def test_preview_photo_restores_as_jpeg(tmp_path, tracker):
    heic = b"heic-original"
    jpeg = b"jpeg-preview"
    row_id = add_upload(
        tracker,
        filename="IMG_0002.HEIC",
        content=heic,
        upload_mode="preview",
        status="verified_preview",
    )
    telegram = FakeTelegram(photo_message(), content=jpeg)
    service, _events = make_service(tmp_path, tracker, telegram)

    result = await service.restore_now(row_id)

    assert result["filename"] == "IMG_0002.jpg"
    assert result["preview"] is True
    assert result["integrity_match"] is False
    assert result["verified"] is False
    target = tmp_path / "restore" / "IMG_0002.jpg"
    assert target.read_bytes() == jpeg
    row = tracker.list_restores()[0][0]
    assert row["verify_required"] == 0
    assert "preview-mode" in (row["notes"] or "")


@pytest.mark.asyncio
async def test_document_checksum_mismatch_keeps_file_and_marks_unverified(
    tmp_path, tracker
):
    original = b"original"
    altered = b"telegram altered this"
    row_id = add_upload(tracker, content=original)
    telegram = FakeTelegram(document_message(), content=altered)
    service, _events = make_service(tmp_path, tracker, telegram)

    result = await service.restore_now(row_id)

    assert result["ok"] is True
    assert result["integrity_match"] is False
    assert result["verified"] is False
    target = tmp_path / "restore" / "IMG_0001.HEIC"
    assert target.read_bytes() == altered
    row = tracker.list_restores()[0][0]
    assert row["status"] == "completed"
    assert row["integrity_match"] == 0
    assert "does not match" in (row["notes"] or "")


@pytest.mark.asyncio
async def test_download_failure_cleans_temp_and_records_failure(tmp_path, tracker):
    row_id = add_upload(tracker)
    telegram = FakeTelegram(document_message(), error=RuntimeError("network down"))
    service, events = make_service(tmp_path, tracker, telegram)

    with pytest.raises(RuntimeError):
        await service.restore_now(row_id)

    restore_dir = tmp_path / "restore"
    assert list(restore_dir.iterdir()) == []
    restores, total = tracker.list_restores()
    assert total == 1
    assert restores[0]["status"] == "failed"
    assert "network down" in (restores[0]["error"] or "")
    types = [event["type"] for event in events.recent(20)]
    assert "restore_failed" in types


@pytest.mark.asyncio
async def test_missing_message_id_is_rejected(tmp_path, tracker):
    row_id = add_upload(tracker, message_id=None)
    service, _events = make_service(
        tmp_path, tracker, FakeTelegram(document_message())
    )

    with pytest.raises(RestoreUnavailableError):
        await service.restore_now(row_id)
    assert tracker.list_restores()[1] == 0


@pytest.mark.asyncio
async def test_busy_service_rejects_second_restore(tmp_path, tracker):
    row_id = add_upload(tracker)
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingTelegram(FakeTelegram):
        async def download_media(self, message, file=None, progress_callback=None):
            Path(file).write_bytes(self.content)
            started.set()
            await release.wait()
            return str(file)

    telegram = BlockingTelegram(document_message())
    service, _events = make_service(tmp_path, tracker, telegram)

    first = await service.start(row_id, dest_dir=tmp_path / "restore")
    assert first["active"] is True
    await started.wait()
    with pytest.raises(RestoreBusyError):
        await service.start(row_id, dest_dir=tmp_path / "restore")
    release.set()
    await service._task
    assert tracker.list_restores()[0][0]["status"] == "completed"


@pytest.mark.asyncio
async def test_cancel_cleans_temp_and_records_failure(tmp_path, tracker):
    row_id = add_upload(tracker)
    started = asyncio.Event()

    class BlockingTelegram(FakeTelegram):
        async def download_media(self, message, file=None, progress_callback=None):
            Path(file).write_bytes(b"partial")
            started.set()
            await asyncio.Event().wait()

    service, _events = make_service(
        tmp_path, tracker, BlockingTelegram(document_message())
    )
    await service.start(row_id, dest_dir=tmp_path / "restore")
    await started.wait()
    await service.close()

    restore_dir = tmp_path / "restore"
    assert list(restore_dir.glob(".dayvault-restore-*")) == []
    restores, total = tracker.list_restores()
    assert total == 1
    assert restores[0]["status"] == "failed"
    assert "cancelled" in (restores[0]["error"] or "").lower()


def test_restore_filename_sanitizes_paths():
    row = {"original_filename": "../../evil/IMG_0001.HEIC", "upload_mode": "document"}
    message = document_message(filename="../../etc/passwd")
    assert restore_filename(row, message) == "passwd"

    row = {"original_filename": "../../evil/IMG_0001.HEIC", "upload_mode": "preview"}
    message = SimpleNamespace(media=MessageMediaPhoto(photo=SimpleNamespace(id=1)))
    assert restore_filename(row, message) == "IMG_0001.jpg"


@pytest.mark.asyncio
async def test_existing_destination_permissions_are_preserved(tmp_path, tracker):
    content = b"payload"
    row_id = add_upload(tracker, content=content)
    dest = tmp_path / "shared-folder"
    dest.mkdir()
    os.chmod(dest, 0o755)
    service, _events = make_service(
        tmp_path, tracker, FakeTelegram(document_message(), content=content)
    )

    result = await service.restore_now(row_id, dest_dir=dest)

    assert stat.S_IMODE(dest.stat().st_mode) == 0o755
    target = Path(result["destination_path"])
    assert target.parent == dest
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_restore_ledger_pagination_and_sanitized_errors(tracker):
    for index in range(3):
        tracker.create_restore(
            f"restore_{index}",
            upload_id=1,
            uuid=f"asset-{index}",
            filename=f"IMG_{index}.JPG",
            destination_path=f"/tmp/IMG_{index}.JPG",
            started_at=f"2026-11-14T10:0{index}:00+00:00",
        )
    page, total = tracker.list_restores(page=2, limit=2)
    assert total == 3
    assert len(page) == 1

    tracker.finish_restore(
        "restore_2", "failed", error="token=super-secret failed"
    )
    row = tracker.get_restore("restore_2")
    assert row["status"] == "failed"
    assert "super-secret" not in (row["error"] or "")


@pytest.mark.asyncio
async def test_disk_space_guard_blocks_restore(tmp_path, tracker):
    row_id = add_upload(tracker)

    class NoSpaceMonitor:
        def has_space_for(self, path, required, margin_mb=0):
            return False, {"available": True, "free_bytes": 0}

    service, _events = make_service(
        tmp_path, tracker, FakeTelegram(document_message()), monitor=NoSpaceMonitor()
    )
    from dayvault.restore import RestoreError

    with pytest.raises(RestoreError, match="disk space"):
        await service.restore_now(row_id)
    assert tracker.list_restores()[1] == 0


@pytest.mark.asyncio
async def test_live_photo_restore_downloads_both_and_rebinds(tmp_path, tracker):
    still_msg = document_message(filename="IMG_9999.HEIC")
    still_msg.id = 555
    companion_msg = document_message(filename="IMG_9999.MOV", mime_type="video/quicktime")
    companion_msg.id = 556

    fake_tg = FakeTelegram(
        message={555: still_msg, 556: companion_msg},
        content={555: b"STILL-PIXELS-9999", 556: b"MOTION-VIDEO-9999"},
    )

    row_id = tracker.record_upload(
        uuid="live-restore-1",
        original_filename="IMG_9999.HEIC",
        media_type="photo",
        format="HEIC",
        capture_date="2026-11-24T12:00:00",
        original_filesize=len(b"STILL-PIXELS-9999"),
        source_sha256=hashlib.sha256(b"STILL-PIXELS-9999").hexdigest(),
        telegram_message_id=555,
        status="verified",
        upload_mode="document",
        is_live_photo=True,
        live_photo_id="APPLE-LIVE-UUID-RESTORE-TEST",
        companion_filename="IMG_9999.MOV",
        companion_filesize=len(b"MOTION-VIDEO-9999"),
        companion_sha256=hashlib.sha256(b"MOTION-VIDEO-9999").hexdigest(),
        companion_telegram_message_id=556,
    )

    dest_folder = tmp_path / "Recovered"
    service, events = make_service(tmp_path, tracker, fake_tg)

    result = await service.restore_now(row_id, dest_dir=dest_folder)
    assert result["ok"] is True
    assert result["is_live_photo"] is True
    assert result["companion_path"] is not None

    still_file = Path(result["destination_path"])
    comp_file = Path(result["companion_path"])

    assert still_file.exists()
    assert comp_file.exists()
    assert still_file.name == "IMG_9999.HEIC"
    assert comp_file.name == "IMG_9999.MOV"
    assert fake_tg.downloads == 2

    # Check restore ledger entry
    restore_row = tracker.get_restore(result["restore_id"])
    assert restore_row["status"] == "completed"
    assert restore_row["is_live_photo"] == 1
    assert restore_row["companion_restored_path"] == str(comp_file)

