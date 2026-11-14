"""
Tests for dayvault.icloud
"""

import hashlib
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dayvault.icloud import (
    ICloudAuthError,
    ICloudMediaItem,
    ICloudPhotosManager,
    ICloudZeroStorageUploader,
    stream_icloud_asset_to_file,
)
from dayvault.tracker import UploadTracker


@pytest.fixture
def temp_tracker(tmp_path):
    db_file = tmp_path / "test_dayvault.db"
    tracker = UploadTracker(db_path=db_file)
    yield tracker
    tracker.close()


def test_icloud_media_item():
    mock_asset = MagicMock()
    item = ICloudMediaItem(
        id="asset-12345",
        filename="IMG_9999.MOV",
        size=10485760,
        created=datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc),
        item_type="movie",
        is_video=True,
        asset=mock_asset,
    )
    assert item.id == "asset-12345"
    assert item.extension == "MOV"
    assert item.is_video is True
    assert item.size == 10485760


def test_icloud_photos_manager_session_dir(tmp_path):
    session_dir = tmp_path / "sessions" / "icloud"
    mgr = ICloudPhotosManager(apple_id="test@example.com", session_dir=session_dir)
    assert session_dir.exists()
    assert (session_dir.stat().st_mode & 0o777) == 0o700


def test_icloud_photos_manager_auth_success(tmp_path):
    session_dir = tmp_path / "sessions" / "icloud"
    mgr = ICloudPhotosManager(apple_id="user@icloud.com", session_dir=session_dir)

    mock_service = MagicMock()
    mock_service.requires_2fa = False
    mock_service.requires_2sa = False

    with patch("dayvault.icloud.PyiCloudService", return_value=mock_service):
        api = mgr.authenticate(password="secret123", interactive=False)
        assert api is mock_service
        assert mgr.api is mock_service


def test_icloud_photos_manager_auth_2fa_interactive(tmp_path):
    session_dir = tmp_path / "sessions" / "icloud"
    mgr = ICloudPhotosManager(apple_id="user@icloud.com", session_dir=session_dir)

    mock_service = MagicMock()
    mock_service.requires_2fa = True
    mock_service.requires_2sa = False
    mock_service.validate_2fa_code.return_value = True

    with patch("dayvault.icloud.PyiCloudService", return_value=mock_service), \
         patch("builtins.input", return_value="123456"):
        api = mgr.authenticate(password="secret123", interactive=True)
        assert api is mock_service
        mock_service.validate_2fa_code.assert_called_once_with("123456")


def test_icloud_photos_manager_auth_2fa_non_interactive_raises(tmp_path):
    session_dir = tmp_path / "sessions" / "icloud"
    mgr = ICloudPhotosManager(apple_id="user@icloud.com", session_dir=session_dir)

    mock_service = MagicMock()
    mock_service.requires_2fa = True

    with patch("dayvault.icloud.PyiCloudService", return_value=mock_service):
        with pytest.raises(ICloudAuthError, match="Apple 2FA is required"):
            mgr.authenticate(password="secret123", interactive=False)


def test_icloud_discover_media(tmp_path):
    session_dir = tmp_path / "sessions" / "icloud"
    mgr = ICloudPhotosManager(apple_id="user@icloud.com", session_dir=session_dir)

    photo_asset = MagicMock()
    photo_asset.id = "p-1"
    photo_asset.filename = "IMG_001.HEIC"
    photo_asset.size = 2000000
    photo_asset.created = datetime(2026, 10, 1)
    photo_asset.item_type = "image"

    video_asset = MagicMock()
    video_asset.id = "v-1"
    video_asset.filename = "IMG_002.MOV"
    video_asset.size = 50000000
    video_asset.created = datetime(2026, 10, 2)
    video_asset.item_type = "movie"

    mock_service = MagicMock()
    mock_service.requires_2fa = False
    mock_service.requires_2sa = False
    mock_service.photos.all = [photo_asset, video_asset]
    mock_service.photos.albums.get.side_effect = lambda k: [video_asset] if k == "Videos" else None
    mgr.api = mock_service

    # Discover all
    all_items = mgr.discover_media(media_type="all")
    assert len(all_items) == 2

    # Discover videos only
    videos = mgr.discover_media(media_type="videos")
    assert len(videos) == 1
    assert videos[0].filename == "IMG_002.MOV"
    assert videos[0].is_video is True

    # Discover photos only
    photos = mgr.discover_media(media_type="photos")
    assert len(photos) == 1
    assert photos[0].filename == "IMG_001.HEIC"
    assert photos[0].is_video is False


def test_stream_icloud_asset_to_file(tmp_path):
    mock_asset = MagicMock()
    mock_asset.download_url.return_value = None
    mock_asset.download.return_value = b"test icloud image bytes"

    item = ICloudMediaItem(
        id="item-abc",
        filename="test.jpg",
        size=len(b"test icloud image bytes"),
        created=None,
        item_type="image",
        is_video=False,
        asset=mock_asset,
    )

    dest = tmp_path / "test_out.jpg"
    sha256 = stream_icloud_asset_to_file(item, dest)
    expected_sha256 = hashlib.sha256(b"test icloud image bytes").hexdigest()

    assert sha256 == expected_sha256
    assert dest.exists()
    assert dest.read_bytes() == b"test icloud image bytes"
    assert (dest.stat().st_mode & 0o777) == 0o600


@pytest.mark.asyncio
async def test_icloud_zero_storage_uploader_lifecycle(tmp_path, temp_tracker):
    staging_dir = tmp_path / "staging"
    uploader = ICloudZeroStorageUploader(
        tracker=temp_tracker,
        staging_dir=staging_dir,
        upload_mode="preview",
    )

    mock_asset = MagicMock()
    mock_asset.download_url.return_value = None
    mock_asset.download.return_value = b"sample video bytes for zero storage"

    item = ICloudMediaItem(
        id="video-unique-99",
        filename="clip.mov",
        size=len(b"sample video bytes for zero storage"),
        created=datetime(2026, 11, 10, tzinfo=timezone.utc),
        item_type="movie",
        is_video=True,
        asset=mock_asset,
    )

    # 1. Test dry-run preview
    preview = uploader.preview_item(item)
    assert preview["iCloud_asset_id"] == "video-unique-99"
    assert preview["media_type"] == "video"
    assert preview["already_uploaded"] is False
    assert "Zero persistent storage" in preview["mac_storage_policy"]
    # Ensure staging dir has 0 files created during dry-run
    assert len(list(staging_dir.glob("*"))) == 0

    # 2. Test live upload with guaranteed transient file deletion
    mock_msg = MagicMock()
    mock_msg.id = 99123
    mock_msg.media = MagicMock()
    mock_msg.media.document = MagicMock()
    mock_msg.media.document.id = 777888
    mock_msg.media.document.size = item.size
    mock_msg.media.document.attributes = []

    mock_client = MagicMock()
    mock_client.client = MagicMock()
    mock_client.client.send_file = AsyncMock(return_value=mock_msg)

    result = await uploader.stream_and_upload(item, mock_client)
    assert result["status"] == "uploaded"
    assert result["telegram_message_id"] == 99123
    assert result["transient_file_deleted"] is True
    assert result["permanent_mac_storage_used"] == "0 MB"

    # CRITICAL: Verify transient file was deleted and no files remain in staging!
    remaining_files = list(staging_dir.glob("transient_*"))
    assert len(remaining_files) == 0, f"Transient files were not cleaned up: {remaining_files}"

    # Verify tracker recorded the upload
    assert temp_tracker.is_uploaded(uuid="video-unique-99") is True


@pytest.mark.asyncio
async def test_icloud_zero_storage_guarantees_cleanup_on_failure(tmp_path, temp_tracker):
    staging_dir = tmp_path / "staging"
    uploader = ICloudZeroStorageUploader(
        tracker=temp_tracker,
        staging_dir=staging_dir,
        upload_mode="document",
    )

    mock_asset = MagicMock()
    mock_asset.download_url.return_value = None
    mock_asset.download.return_value = b"test failure bytes"

    item = ICloudMediaItem(
        id="item-fail-test",
        filename="faulty.jpg",
        size=len(b"test failure bytes"),
        created=None,
        item_type="image",
        is_video=False,
        asset=mock_asset,
    )

    mock_client = MagicMock()
    mock_client.client = MagicMock()
    # Simulate network crash during Telegram upload
    mock_client.client.send_file = AsyncMock(side_effect=ConnectionResetError("Telegram dropped connection"))

    with pytest.raises(ConnectionResetError):
        await uploader.stream_and_upload(item, mock_client)

    # GUARANTEE: Even on upload failure, transient staging file MUST be wiped!
    remaining_files = list(staging_dir.glob("transient_*"))
    assert len(remaining_files) == 0, f"Transient file leaked on failure: {remaining_files}"


def test_icloud_discover_new_media_with_index(tmp_path):
    session_dir = tmp_path / "sessions" / "icloud"
    mgr = ICloudPhotosManager(apple_id="user@icloud.com", session_dir=session_dir)

    a1 = MagicMock(id="p-new-1", filename="new1.jpg", size=100, item_type="image")
    a2 = MagicMock(id="p-new-2", filename="new2.jpg", size=200, item_type="image")
    a3 = MagicMock(id="p-old-3", filename="old3.jpg", size=300, item_type="image")
    a4 = MagicMock(id="p-old-4", filename="old4.jpg", size=400, item_type="image")

    mock_album = MagicMock()
    mock_album._get_photos_at.return_value = [a1, a2, a3, a4]

    mock_service = MagicMock()
    mock_service.photos.all = mock_album
    mock_service.photos.albums.get.return_value = None
    mgr.api = mock_service

    mock_tracker = MagicMock()
    # a1 and a2 are unuploaded, a3 and a4 are already uploaded
    mock_tracker.is_uploaded.side_effect = lambda uid: uid in ("p-old-3", "p-old-4")

    # With consecutive_uploaded_threshold=2, it will break after seeing a3 and a4
    items = mgr.discover_new_media(
        tracker=mock_tracker,
        media_type="photos",
        consecutive_uploaded_threshold=2,
    )

    assert len(items) == 2
    assert items[0].id == "p-new-1"
    assert items[1].id == "p-new-2"


def test_icloud_discover_new_media_fallback(tmp_path):
    session_dir = tmp_path / "sessions" / "icloud"
    mgr = ICloudPhotosManager(apple_id="user@icloud.com", session_dir=session_dir)

    a1 = MagicMock(id="p-1", filename="img1.jpg", size=100, item_type="image")
    a2 = MagicMock(id="p-2", filename="img2.jpg", size=200, item_type="image")

    mock_service = MagicMock()
    # Plain list without _get_photos_at
    mock_service.photos.all = [a1, a2]
    mock_service.photos.albums.get.return_value = None
    mgr.api = mock_service

    mock_tracker = MagicMock()
    mock_tracker.is_uploaded.side_effect = lambda uid: uid == "p-2"

    items = mgr.discover_new_media(tracker=mock_tracker, media_type="photos")
    assert len(items) == 1
    assert items[0].id == "p-1"
