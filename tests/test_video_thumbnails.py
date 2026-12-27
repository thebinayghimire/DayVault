"""
Tests for video thumbnail generation and thumbnail upload integration.
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from dayvault.uploader import generate_video_thumbnail


def test_generate_video_thumbnail_invalid_path(tmp_path):
    """Gracefully returns None when the file does not exist."""
    res = generate_video_thumbnail(tmp_path / "non_existent.mp4", tmp_path)
    assert res is None


def test_generate_video_thumbnail_non_video(tmp_path):
    """Gracefully returns None when given a text file or non-video asset."""
    text_file = tmp_path / "not_a_video.txt"
    text_file.write_text("Hello world")
    res = generate_video_thumbnail(text_file, tmp_path)
    assert res is None


def test_generate_video_thumbnail_real_video(tmp_path):
    """Extracts a valid JPEG thumbnail <= 320x320 from a real video."""
    import os

    env_video = os.environ.get("DAYVAULT_SAMPLE_VIDEO")
    sample_video = (
        Path(env_video).expanduser()
        if env_video
        else Path.home() / ".dayvault" / "export_test" / "sample_video.mp4"
    )
    if not sample_video.exists():
        pytest.skip("sample_video.mp4 not present in export_test")

    dest_dir = tmp_path / "thumbs"
    thumb_path = generate_video_thumbnail(sample_video, dest_dir)
    assert thumb_path is not None
    assert thumb_path.exists()
    assert thumb_path.suffix.lower() == ".jpg"
    assert thumb_path.stat().st_size > 0

    from PIL import Image
    with Image.open(thumb_path) as img:
        assert img.format == "JPEG"
        assert img.width <= 320
        assert img.height <= 320


@pytest.mark.asyncio
async def test_upload_session_video_passes_thumb(tmp_path):
    """UploadSession passes generated thumbnail to Telethon send_file for videos."""
    from dayvault.uploader import UploadSession
    from dayvault.tracker import UploadTracker
    from telethon.tl.types import MessageMediaDocument

    sample_video = tmp_path / "test.mp4"
    sample_video.write_bytes(b"dummy mp4 data")

    tracker = UploadTracker(db_path=tmp_path / "test_thumb.db")

    photo_info = MagicMock()
    photo_info.uuid = "UUID-TEST-THUMB"
    photo_info.filename = "test.mp4"
    photo_info.original_filename = "test.mp4"
    photo_info.path = str(sample_video)
    photo_info.date = None
    photo_info.isphoto = False
    photo_info.ismovie = True

    session = UploadSession(photo_info, tracker=tracker, staging_dir=tmp_path, upload_mode="preview")
    session.exported_path = str(sample_video)
    session.source_sha256 = "dummy_sha"

    fake_msg = MagicMock()
    fake_msg.id = 9999
    fake_msg.media = None

    client = MagicMock()
    client.client.send_file = AsyncMock(return_value=fake_msg)

    fake_thumb = tmp_path / "fake_thumb.jpg"
    fake_thumb.write_bytes(b"fake jpeg")

    with patch("dayvault.uploader.generate_video_thumbnail", return_value=fake_thumb), \
         patch("dayvault.uploader.get_video_display_dimensions_and_duration", return_value=(1920, 1080, 10)):
        await session.upload_to_telegram(client)

    client.client.send_file.assert_called_once()
    kwargs = client.client.send_file.call_args[1]
    assert kwargs.get("thumb") == str(fake_thumb)
    assert kwargs.get("supports_streaming") is True
