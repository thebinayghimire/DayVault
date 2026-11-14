"""
Extended iCloud pipeline tests — zero-storage guarantees, cancellation,
cleanup verification, preview cleanup, and optional delivery verification.
"""

import asyncio
import hashlib
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import dayvault.icloud as icloud_module
from dayvault.icloud import (
    ICloudCancelled,
    ICloudMediaItem,
    ICloudZeroStorageUploader,
    stream_icloud_asset_to_file,
)
from dayvault.tracker import UploadTracker


def make_item(filename="IMG_0001.JPG", size=7, is_video=False, content=b"payload"):
    asset = SimpleNamespace(
        download_url=lambda mode: None,
        download=lambda mode: content,
    )
    return ICloudMediaItem(
        id=f"asset-{filename}",
        filename=filename,
        size=size,
        created=datetime(2026, 11, 1, 9, 30, tzinfo=timezone.utc),
        item_type="movie" if is_video else "image",
        is_video=is_video,
        asset=asset,
    )


def fake_client(message=None, send_side_effect=None):
    send_file = AsyncMock(return_value=message, side_effect=send_side_effect)
    return SimpleNamespace(client=SimpleNamespace(send_file=send_file))


def fake_message(message_id=777):
    return SimpleNamespace(id=message_id, media=None)


@pytest.fixture
def tracker(tmp_path):
    instance = UploadTracker(db_path=tmp_path / "dayvault.db")
    yield instance
    instance.close()


@pytest.fixture
def staging(tmp_path):
    path = tmp_path / "staging"
    path.mkdir()
    return path


def patch_stream(monkeypatch, content=b"payload"):
    def fake_stream(item, dest_path, chunk_size=1024, progress_callback=None, should_cancel=None):
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(content)
        os.chmod(dest_path, 0o600)
        if progress_callback:
            progress_callback(
                {
                    "stage": "downloading",
                    "filename": item.filename,
                    "bytes_transferred": len(content),
                    "total_bytes": len(content),
                    "percent": 100.0,
                }
            )
        return hashlib.sha256(content).hexdigest()

    monkeypatch.setattr(icloud_module, "stream_icloud_asset_to_file", fake_stream)


@pytest.mark.asyncio
async def test_successful_upload_leaves_no_transient_files(tracker, staging, monkeypatch):
    patch_stream(monkeypatch)
    legacy = staging / "IMG_0000_preview.jpg"
    legacy.write_bytes(b"legacy artifact")
    item = make_item()
    message = fake_message()
    client = fake_client(message)

    seen_upload_stages = []

    async def send_file(target, path, **kwargs):
        seen_upload_stages.append(Path(path).exists())
        return message

    client.client.send_file.side_effect = send_file
    progress = []
    uploader = ICloudZeroStorageUploader(tracker=tracker, staging_dir=staging)

    result = await uploader.stream_and_upload(
        item, client, progress_callback=progress.append
    )

    assert result["status"] == "uploaded"
    assert result["telegram_message_id"] == 777
    assert seen_upload_stages == [True]
    assert list(staging.glob("transient_*")) == []
    assert legacy.exists()  # legacy files are never touched

    row = tracker.get_uploads_by_uuid(item.id)[0]
    assert row["cleanup_verified"] == 1
    assert row["cleanup_timestamp"] is not None

    cleanup_events = [event for event in progress if event["stage"] == "cleanup"]
    assert cleanup_events and cleanup_events[-1]["verified"] is True
    assert "downloading" in [event["stage"] for event in progress]


@pytest.mark.asyncio
async def test_upload_failure_still_deletes_transient_file(tracker, staging, monkeypatch):
    patch_stream(monkeypatch)
    item = make_item()
    client = fake_client(send_side_effect=RuntimeError("telegram unavailable"))
    uploader = ICloudZeroStorageUploader(tracker=tracker, staging_dir=staging)

    with pytest.raises(RuntimeError):
        await uploader.stream_and_upload(item, client)

    assert list(staging.glob("transient_*")) == []
    row = tracker.get_uploads_by_uuid(item.id)[0]
    assert row["status"] == "failed"
    assert row["cleanup_verified"] == 1


@pytest.mark.asyncio
async def test_cancellation_marks_interrupted_and_cleans_up(tracker, staging, monkeypatch):
    patch_stream(monkeypatch)
    item = make_item()
    client = fake_client(send_side_effect=ICloudCancelled("Cancelled by user."))
    uploader = ICloudZeroStorageUploader(tracker=tracker, staging_dir=staging)

    with pytest.raises(ICloudCancelled):
        await uploader.stream_and_upload(item, client)

    assert list(staging.glob("transient_*")) == []
    row = tracker.get_uploads_by_uuid(item.id)[0]
    assert row["status"] == "interrupted"
    assert row["cleanup_verified"] == 1


@pytest.mark.asyncio
async def test_heic_preview_conversion_is_deleted(tracker, staging, monkeypatch):
    patch_stream(monkeypatch, content=b"heic bytes")
    converted_path = staging / "preview_test.jpg"

    def fake_convert(heic_path, dest_dir):
        converted_path.write_bytes(b"jpeg preview")
        return converted_path

    monkeypatch.setattr(icloud_module, "_convert_heic_to_jpeg", fake_convert)
    item = make_item(filename="IMG_0002.HEIC")
    client = fake_client(fake_message())
    uploader = ICloudZeroStorageUploader(
        tracker=tracker, staging_dir=staging, upload_mode="preview"
    )

    result = await uploader.stream_and_upload(item, client)

    assert result["converted_preview"] is True
    assert not converted_path.exists()
    assert list(staging.glob("transient_*")) == []
    kwargs = client.client.send_file.await_args.kwargs
    assert kwargs["force_document"] is False


@pytest.mark.asyncio
async def test_document_mode_uses_lossless_upload(tracker, staging, monkeypatch):
    patch_stream(monkeypatch)
    item = make_item(filename="IMG_0003.HEIC", is_video=True)
    client = fake_client(fake_message())
    uploader = ICloudZeroStorageUploader(
        tracker=tracker, staging_dir=staging, upload_mode="document"
    )

    await uploader.stream_and_upload(item, client)

    kwargs = client.client.send_file.await_args.kwargs
    assert kwargs["force_document"] is True
    assert kwargs["attributes"]


@pytest.mark.asyncio
async def test_verification_download_is_deleted(tracker, staging, monkeypatch):
    patch_stream(monkeypatch)
    item = make_item()
    message = fake_message()
    client = fake_client(message)

    async def fake_download(media, file=None):
        Path(file).write_bytes(b"payload")
        return file

    client.client.download_media = AsyncMock(side_effect=fake_download)
    monkeypatch.setattr(icloud_module, "compute_sha256", lambda path: hashlib.sha256(b"payload").hexdigest())
    progress = []
    uploader = ICloudZeroStorageUploader(tracker=tracker, staging_dir=staging)

    result = await uploader.stream_and_upload(
        item, client, verify=True, progress_callback=progress.append
    )

    assert result["status"] == "verified"
    assert result["verification"]["verified"] is True
    assert list(staging.glob("verification/verify_*")) == []
    row = tracker.get_uploads_by_uuid(item.id)[0]
    assert row["status"] == "verified"
    assert row["integrity_match"] == 1
    assert "verifying" in [event["stage"] for event in progress]


@pytest.mark.asyncio
async def test_duplicate_asset_is_skipped_without_download(tracker, staging, monkeypatch):
    tracker.record_upload(
        uuid="asset-IMG_0001.JPG",
        original_filename="IMG_0001.JPG",
        media_type="photo",
        format="HEIC",
        capture_date=None,
        original_filesize=7,
        source_sha256="a" * 64,
        status="verified",
    )
    item = make_item()
    client = fake_client(fake_message())
    uploader = ICloudZeroStorageUploader(tracker=tracker, staging_dir=staging)

    result = await uploader.stream_and_upload(item, client)

    assert result["status"] == "skipped"
    assert result["reason"] == "already_uploaded"
    client.client.send_file.assert_not_awaited()
    assert list(staging.iterdir()) == []


def test_cleanup_reports_failure_for_undeletable_path(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    blocker = staging / "transient_directory"
    blocker.mkdir()
    uploader = ICloudZeroStorageUploader(
        tracker=UploadTracker(db_path=tmp_path / "db.sqlite"), staging_dir=staging
    )

    result = uploader._cleanup_paths([blocker])

    assert result["verified"] is False
    assert result["failed"]
    assert result["permanent_mac_storage_used"] == "cleanup failed"


def test_owned_transient_remaining_counts_only_app_files(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "transient_leftover_IMG.HEIC").write_bytes(b"x")
    (staging / "IMG_legacy_preview.jpg").write_bytes(b"y")
    (staging / "verification").mkdir()
    (staging / "verification" / "verify_x_IMG.HEIC").write_bytes(b"z")
    uploader = ICloudZeroStorageUploader(
        tracker=UploadTracker(db_path=tmp_path / "db.sqlite"), staging_dir=staging
    )

    remaining = uploader._owned_transient_remaining()
    assert sorted(remaining) == [
        "transient_leftover_IMG.HEIC",
        "verification/verify_x_IMG.HEIC",
    ]


def test_streaming_writes_private_file_and_reports_progress(tmp_path):
    chunks = [b"abc", b"def"]
    response = SimpleNamespace(
        status_code=200,
        headers={"Content-Length": "6"},
        iter_content=lambda chunk_size: iter(chunks),
        raise_for_status=lambda: None,
        close=lambda: None,
    )
    asset = SimpleNamespace(
        download_url=lambda mode: "https://example.test/asset",
        _service=SimpleNamespace(session=SimpleNamespace(get=lambda url, stream=True: response)),
    )
    item = ICloudMediaItem(
        id="stream-1",
        filename="IMG_STREAM.HEIC",
        size=6,
        created=None,
        item_type="image",
        is_video=False,
        asset=asset,
    )
    dest = tmp_path / "transient_test.bin"
    progress = []

    digest = stream_icloud_asset_to_file(
        item, dest, chunk_size=3, progress_callback=progress.append
    )

    assert digest == hashlib.sha256(b"abcdef").hexdigest()
    assert dest.read_bytes() == b"abcdef"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert progress[0]["stage"] == "downloading"
    assert progress[-1]["stage"] == "download_complete"
    assert progress[-1]["percent"] == 100.0


def test_streaming_cancels_between_chunks(tmp_path):
    calls = {"count": 0}

    def should_cancel():
        calls["count"] += 1
        return calls["count"] >= 3

    response = SimpleNamespace(
        status_code=200,
        headers={"Content-Length": "6"},
        iter_content=lambda chunk_size: iter([b"abc", b"def"]),
        close=lambda: None,
    )
    asset = SimpleNamespace(
        download_url=lambda mode: "https://example.test/asset",
        _service=SimpleNamespace(session=SimpleNamespace(get=lambda url, stream=True: response)),
    )
    item = ICloudMediaItem(
        id="stream-2",
        filename="IMG_CANCEL.HEIC",
        size=6,
        created=None,
        item_type="image",
        is_video=False,
        asset=asset,
    )
    dest = tmp_path / "transient_cancel.bin"

    with pytest.raises(ICloudCancelled):
        stream_icloud_asset_to_file(item, dest, chunk_size=3, should_cancel=should_cancel)

    assert dest.exists()
    assert dest.read_bytes() == b"abc"  # partial chunk written, then aborted


def test_streaming_fallback_download_path(tmp_path):
    item = make_item(content=b"fallback-bytes")
    dest = tmp_path / "transient_fallback.bin"
    digest = stream_icloud_asset_to_file(item, dest)
    assert dest.read_bytes() == b"fallback-bytes"
    assert digest == hashlib.sha256(b"fallback-bytes").hexdigest()


def test_uploader_rejects_invalid_mode(tmp_path):
    with pytest.raises(ValueError):
        ICloudZeroStorageUploader(
            tracker=UploadTracker(db_path=tmp_path / "db.sqlite"),
            staging_dir=tmp_path / "staging",
            upload_mode="raw",
        )
