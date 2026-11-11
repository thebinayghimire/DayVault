"""
Tests for dayvault.tracker and dayvault.uploader
"""

import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from telethon.tl.types import MessageMediaPhoto, PhotoSize

from dayvault.tracker import UploadTracker
from dayvault.uploader import UploadSession


def test_tracker_records_and_migrates(tmp_path):
    db_path = tmp_path / "test_dayvault.db"
    tracker = UploadTracker(db_path=db_path)

    row_id = tracker.record_upload(
        uuid="UUID-TEST-1",
        original_filename="IMG_0001.JPG",
        media_type="photo",
        format="JPG",
        capture_date="2026-10-27T12:00:00",
        original_filesize=1024,
        source_sha256="a" * 64,
        upload_mode="preview",
    )
    tracker.update_telegram_delivery(row_id, telegram_message_id=500, telegram_file_id="999", telegram_file_size=512)
    tracker.update_verification(
        row_id,
        downloaded_sha256="b" * 64,
        integrity_match=False,
        recompression_detected=True,
        notes="Preview recompression verified",
        status="verified_preview",
    )

    rec = tracker.get_upload(row_id)
    assert rec["upload_mode"] == "preview"
    assert rec["status"] == "verified_preview"
    assert rec["telegram_message_id"] == 500
    assert rec["recompression_detected"] == 1
    tracker.close()


def test_upload_session_preview_mode_heic_dry_run(tmp_path):
    # Create a real tiny valid PNG and convert to HEIC via sips if possible, or test JPEG directly
    src_jpg = tmp_path / "sample.jpg"
    from PIL import Image
    img = Image.new("RGB", (200, 100), color="blue")
    img.save(src_jpg, "JPEG")

    mock_photo = MagicMock()
    mock_photo.uuid = "UUID-PREVIEW-1"
    mock_photo.original_filename = "sample.jpg"
    mock_photo.ismovie = False
    mock_photo.isphoto = True
    mock_photo.path = str(src_jpg)
    mock_photo.date = datetime.datetime(2026, 10, 27, 16, 0, 0)
    mock_photo.original_filesize = src_jpg.stat().st_size

    def fake_export(dest, edited=False, overwrite=True):
        target = Path(dest) / "sample.jpg"
        target.write_bytes(src_jpg.read_bytes())
        return [str(target)]

    mock_photo.export = fake_export

    db_path = tmp_path / "db.sqlite"
    tracker = UploadTracker(db_path=db_path)
    staging = tmp_path / "staging"

    with patch("dayvault.uploader.ApplePhotosManager") as mock_mgr_cls:
        mock_mgr = mock_mgr_cls.return_value
        mock_mgr.export_original_asset.return_value = {
            "uuid": mock_photo.uuid,
            "original_filename": mock_photo.original_filename,
            "media_type": "photo",
            "source_path": str(src_jpg),
            "exported_path": str(staging / "sample.jpg"),
            "filesize_bytes": src_jpg.stat().st_size,
            "source_sha256": "abc" * 21 + "a",
            "exported_sha256": "abc" * 21 + "a",
            "checksum_verified": True,
            "original_quality_preserved": True,
        }
        staging.mkdir(parents=True, exist_ok=True)
        (staging / "sample.jpg").write_bytes(src_jpg.read_bytes())

        session = UploadSession(
            photo_info=mock_photo,
            tracker=tracker,
            staging_dir=staging,
            upload_mode="preview",
        )
        preview = session.dry_run_preview()
        assert preview["upload_mode"] == "preview"
        assert "force_document=False" in preview["upload_method"]
        assert preview["original_dimensions"] == "200x100"

    tracker.close()


@pytest.mark.asyncio
async def test_upload_session_preview_upload_and_verify_mocked(tmp_path):
    from PIL import Image
    src_jpg = tmp_path / "sample.jpg"
    img = Image.new("RGB", (100, 100), color="red")
    img.save(src_jpg, "JPEG")

    staging = tmp_path / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    staged_jpg = staging / "sample.jpg"
    staged_jpg.write_bytes(src_jpg.read_bytes())

    mock_photo = MagicMock()
    mock_photo.uuid = "UUID-PREVIEW-2"
    mock_photo.original_filename = "sample.jpg"
    mock_photo.ismovie = False
    mock_photo.isphoto = True
    mock_photo.path = str(src_jpg)
    mock_photo.date = datetime.datetime(2026, 10, 27, 16, 0, 0)

    # Create mock Telegram MessageMediaPhoto response
    mock_photo_size = MagicMock(spec=PhotoSize)
    mock_photo_size.size = 1234

    mock_tg_photo = MagicMock()
    mock_tg_photo.id = 777888
    mock_tg_photo.sizes = [mock_photo_size]

    mock_media = MagicMock(spec=MessageMediaPhoto)
    mock_media.photo = mock_tg_photo

    mock_msg = MagicMock()
    mock_msg.id = 42001
    mock_msg.media = mock_media

    mock_client = MagicMock()
    mock_client.client = AsyncMock()
    mock_client.client.send_file.return_value = mock_msg

    # Mock download_media writing a slightly recompressed JPEG
    def fake_download(message, file):
        recomp = Image.new("RGB", (100, 100), color="green")
        recomp.save(file, "JPEG", quality=80)
        return file

    mock_client.client.download_media.side_effect = fake_download

    tracker = UploadTracker(db_path=tmp_path / "db.sqlite")

    with patch("dayvault.uploader.ApplePhotosManager") as mock_mgr_cls:
        from dayvault.photos import compute_sha256
        orig_sha = compute_sha256(staged_jpg)
        mock_mgr_cls.return_value.export_original_asset.return_value = {
            "exported_path": str(staged_jpg),
            "filesize_bytes": staged_jpg.stat().st_size,
            "source_sha256": orig_sha,
            "checksum_verified": True,
        }

        session = UploadSession(
            photo_info=mock_photo,
            tracker=tracker,
            staging_dir=staging,
            upload_mode="preview",
        )
        session.export_original()
        delivery = await session.upload_to_telegram(mock_client)

        assert delivery["telegram_message_id"] == 42001
        assert delivery["delivered_type"] == "photo_preview"
        assert mock_client.client.send_file.call_args.kwargs["force_document"] is False

        verification = await session.verify_integrity(mock_client)
        assert verification["delivered_as_photo_preview"] is True
        assert verification["status"] == "verified_preview"
        assert verification["recompression_detected"] is True

    tracker.close()
