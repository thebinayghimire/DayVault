"""
Tests for dayvault.tracker and dayvault.uploader
"""

import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from telethon.tl.types import (
    DocumentAttributeVideo,
    MessageMediaDocument,
    MessageMediaPhoto,
    PhotoSize,
)

from dayvault.tracker import UploadTracker
from dayvault.uploader import UploadSession, BatchUploadSession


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


@pytest.mark.asyncio
async def test_batch_upload_session_album(tmp_path):
    from PIL import Image
    from dayvault.photos import compute_sha256

    staging = tmp_path / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    photos = []
    export_returns = []
    mock_msgs = []

    for i in range(5):
        p_file = staging / f"img_{i}.jpg"
        Image.new("RGB", (120, 120), color=(i * 40, 100, 150)).save(p_file, "JPEG")
        sha = compute_sha256(p_file)

        mp = MagicMock()
        mp.uuid = f"UUID-BATCH-{i}"
        mp.original_filename = f"img_{i}.jpg"
        mp.ismovie = False
        mp.isphoto = True
        mp.path = str(p_file)
        mp.date = datetime.datetime(2026, 10, 27, 12, i, 0)
        photos.append(mp)

        export_returns.append({
            "exported_path": str(p_file),
            "filesize_bytes": p_file.stat().st_size,
            "source_sha256": sha,
            "checksum_verified": True,
        })

        psz = MagicMock(spec=PhotoSize)
        psz.size = 500 + i
        tg_photo = MagicMock()
        tg_photo.id = 9000 + i
        tg_photo.sizes = [psz]
        media = MagicMock(spec=MessageMediaPhoto)
        media.photo = tg_photo
        msg = MagicMock()
        msg.id = 50000 + i
        msg.grouped_id = 7777777
        msg.media = media
        mock_msgs.append(msg)

    mock_client = MagicMock()
    mock_client.client = AsyncMock()
    mock_client.client.send_file.return_value = mock_msgs

    def fake_download(message, file):
        Image.new("RGB", (120, 120), color="white").save(file, "JPEG", quality=85)
        return file

    mock_client.client.download_media.side_effect = fake_download
    tracker = UploadTracker(db_path=tmp_path / "batch_db.sqlite")

    with patch("dayvault.uploader.ApplePhotosManager") as mock_mgr_cls:
        mock_mgr_cls.return_value.export_original_asset.side_effect = export_returns
        batch = BatchUploadSession(
            photo_infos=photos,
            tracker=tracker,
            staging_dir=staging,
            upload_mode="preview",
        )
        batch.prepare_all()
        deliveries = await batch.upload_album(mock_client)

        assert len(deliveries) == 5
        assert all(d["grouped_id"] == 7777777 for d in deliveries)
        assert mock_client.client.send_file.call_args.kwargs["force_document"] is False

        verifications = await batch.verify_all(mock_client)
        assert len(verifications) == 5
        assert all(v["delivered_as_photo_preview"] for v in verifications)
        assert len(tracker.get_all_uploads(status="verified_preview")) == 5

    tracker.close()


def test_video_display_dimensions_orientation(tmp_path):
    from dayvault.uploader import get_video_display_dimensions_and_duration

    # Test fallback on non-existent / empty file
    empty_file = tmp_path / "empty.mov"
    empty_file.write_bytes(b"")
    w, h, duration = get_video_display_dimensions_and_duration(empty_file)
    assert w == 1920
    assert h == 1080
    assert duration >= 1

    # Test sample video if exists
    sample_video = Path.home() / ".dayvault" / "export_test" / "sample_video.mp4"
    if sample_video.exists():
        w, h, duration = get_video_display_dimensions_and_duration(sample_video)
        assert w == 320
        assert h == 240
        assert duration >= 1


@pytest.mark.asyncio
async def test_upload_session_live_photo_twin_upload_mocked(tmp_path):
    from PIL import Image

    staging = tmp_path / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    staged_heic = staging / "IMG_7777.HEIC"
    img = Image.new("RGB", (100, 100), color="blue")
    img.save(staged_heic, "JPEG")

    staged_mov = staging / "IMG_7777.MOV"
    staged_mov.write_bytes(b"MOCK-QUICKTIME-VIDEO-BYTES-7777")

    mock_photo = MagicMock()
    mock_photo.uuid = "LIVE-PHOTO-UUID-7777"
    mock_photo.original_filename = "IMG_7777.HEIC"
    mock_photo.ismovie = False
    mock_photo.isphoto = True
    mock_photo.live_photo = True
    mock_photo.path = str(staged_heic)
    mock_photo.path_live_photo = str(staged_mov)
    mock_photo.date = datetime.datetime(2026, 11, 24, 11, 0, 0)

    # Mock msg 1 (photo)
    mock_photo_size = MagicMock(spec=PhotoSize)
    mock_photo_size.size = 2000
    mock_tg_photo = MagicMock()
    mock_tg_photo.id = 111222
    mock_tg_photo.sizes = [mock_photo_size]
    mock_media_photo = MagicMock(spec=MessageMediaPhoto)
    mock_media_photo.photo = mock_tg_photo
    mock_msg_photo = MagicMock()
    mock_msg_photo.id = 88001
    mock_msg_photo.media = mock_media_photo

    # Mock msg 2 (video companion)
    mock_doc = MagicMock()
    mock_doc.id = 333444
    mock_doc.size = 50000
    mock_doc.attributes = [DocumentAttributeVideo(duration=3, w=1920, h=1080, supports_streaming=True)]
    mock_media_doc = MagicMock(spec=MessageMediaDocument)
    mock_media_doc.document = mock_doc
    mock_msg_video = MagicMock()
    mock_msg_video.id = 88002
    mock_msg_video.media = mock_media_doc

    mock_client = MagicMock()
    mock_client.client = AsyncMock()
    mock_client.client.send_file.side_effect = [mock_msg_photo, mock_msg_video]

    tracker = UploadTracker(db_path=tmp_path / "live_db.sqlite")

    with patch("dayvault.uploader.ApplePhotosManager") as mock_mgr_cls:
        from dayvault.photos import compute_sha256
        mock_mgr_cls.return_value.export_original_asset.return_value = {
            "uuid": mock_photo.uuid,
            "original_filename": mock_photo.original_filename,
            "media_type": "photo",
            "source_path": str(staged_heic),
            "exported_path": str(staged_heic),
            "filesize_bytes": staged_heic.stat().st_size,
            "source_sha256": compute_sha256(staged_heic),
            "exported_sha256": compute_sha256(staged_heic),
            "checksum_verified": True,
            "original_quality_preserved": True,
            "creation_date": mock_photo.date.isoformat(),
            "is_live_photo": True,
            "live_photo_id": "MOCK-CONTENT-ID-7777",
            "companion_source_path": str(staged_mov),
            "companion_exported_path": str(staged_mov),
            "companion_filesize_bytes": staged_mov.stat().st_size,
            "companion_sha256": compute_sha256(staged_mov),
        }

        session = UploadSession(
            photo_info=mock_photo,
            tracker=tracker,
            staging_dir=staging,
            upload_mode="document",
        )
        session.export_original()
        delivery = await session.upload_to_telegram(mock_client)

        assert delivery["telegram_message_id"] == 88001
        assert delivery["companion_telegram_message_id"] == 88002

        row = tracker.get_upload(session.row_id)
        assert row["is_live_photo"] == 1
        assert row["live_photo_id"] == "MOCK-CONTENT-ID-7777"
        assert row["telegram_message_id"] == 88001
        assert row["companion_telegram_message_id"] == 88002
        assert row["status"] == "uploaded"

    tracker.close()

