"""
Tests for dayvault.photos and dayvault.sample_media
"""

import os
from pathlib import Path
from unittest.mock import MagicMock, patch
import datetime
import pytest

from dayvault.photos import ApplePhotosManager, PhotosLibraryError, compute_sha256
from dayvault.sample_media import generate_sample_mp4_video


def test_compute_sha256(tmp_path):
    f = tmp_path / "test.bin"
    f.write_bytes(b"DayVault original media data")
    digest = compute_sha256(f)
    assert len(digest) == 64
    assert digest == compute_sha256(f)


def test_export_original_asset_bit_exact(tmp_path):
    # Create fake photos library dir
    lib_dir = tmp_path / "Mock.photoslibrary"
    lib_dir.mkdir()
    orig_dir = lib_dir / "originals"
    orig_dir.mkdir()
    src_file = orig_dir / "IMG_1234.HEIC"
    src_file.write_bytes(b"RAW-HEIC-PIXEL-CONTENT-12345")

    export_dir = tmp_path / "export"

    mock_photo = MagicMock()
    mock_photo.uuid = "MOCK-UUID-001"
    mock_photo.original_filename = "IMG_1234.HEIC"
    mock_photo.ismovie = False
    mock_photo.isphoto = True
    mock_photo.path = str(src_file)
    mock_photo.date = datetime.datetime(2026, 11, 11, 12, 0, 0)
    mock_photo.original_filesize = src_file.stat().st_size

    # Mock export method copying original to dest
    def fake_export(dest, edited=False, overwrite=True):
        target = Path(dest) / "IMG_1234.HEIC"
        target.write_bytes(src_file.read_bytes())
        return [str(target)]

    mock_photo.export = fake_export

    with patch("osxphotos.PhotosDB") as mock_db_cls:
        mock_db = mock_db_cls.return_value
        mock_db.photos.return_value = [mock_photo]
        mock_db.db_version = "5001"

        mgr = ApplePhotosManager(library_path=lib_dir)
        summary = mgr.get_library_summary()
        assert summary["photo_count"] == 1
        assert summary["video_count"] == 0

        res = mgr.export_original_asset(mock_photo, export_dir, verify_checksum=True)
        assert res["checksum_verified"] is True
        assert res["original_quality_preserved"] is True
        assert res["filesize_bytes"] == src_file.stat().st_size
        assert res["source_sha256"] == res["exported_sha256"]


def test_export_original_asset_detects_corruption(tmp_path):
    lib_dir = tmp_path / "Mock.photoslibrary"
    lib_dir.mkdir()
    src_file = tmp_path / "orig.jpg"
    src_file.write_bytes(b"ORIGINAL_BYTES_HERE")

    export_dir = tmp_path / "export"

    mock_photo = MagicMock()
    mock_photo.uuid = "MOCK-UUID-BAD"
    mock_photo.original_filename = "orig.jpg"
    mock_photo.ismovie = False
    mock_photo.path = str(src_file)
    mock_photo.date = None

    # Corrupt export (different content, same size)
    def corrupted_export(dest, edited=False, overwrite=True):
        target = Path(dest) / "orig.jpg"
        target.write_bytes(b"CORRUPT_BYTES_HERE!")
        return [str(target)]

    mock_photo.export = corrupted_export

    with patch("osxphotos.PhotosDB"):
        mgr = ApplePhotosManager(library_path=lib_dir)
        with pytest.raises(PhotosLibraryError, match="SHA-256 mismatch"):
            mgr.export_original_asset(mock_photo, export_dir, verify_checksum=True)


def test_generate_sample_mp4_video(tmp_path):
    vid_path = tmp_path / "test_sample.mp4"
    result_path = generate_sample_mp4_video(vid_path, width=160, height=120, num_frames=5)
    assert result_path.exists()
    assert result_path.stat().st_size > 0


def test_export_original_live_photo_pair(tmp_path):
    lib_dir = tmp_path / "Mock.photoslibrary"
    lib_dir.mkdir()
    orig_dir = lib_dir / "originals"
    orig_dir.mkdir()

    src_heic = orig_dir / "IMG_9999.HEIC"
    src_heic.write_bytes(b"STILL-IMAGE-PAYLOAD-9999")
    src_mov = orig_dir / "IMG_9999.MOV"
    src_mov.write_bytes(b"MOTION-VIDEO-PAYLOAD-9999")

    export_dir = tmp_path / "export"

    mock_photo = MagicMock()
    mock_photo.uuid = "MOCK-LIVE-UUID-9999"
    mock_photo.original_filename = "IMG_9999.HEIC"
    mock_photo.ismovie = False
    mock_photo.isphoto = True
    mock_photo.live_photo = True
    mock_photo.path = str(src_heic)
    mock_photo.path_live_photo = str(src_mov)
    mock_photo.date = datetime.datetime(2026, 11, 24, 10, 0, 0)
    mock_photo.original_filesize = src_heic.stat().st_size

    def fake_export(dest, edited=False, overwrite=True):
        target = Path(dest) / "IMG_9999.HEIC"
        target.write_bytes(src_heic.read_bytes())
        return [str(target)]

    mock_photo.export = fake_export

    with patch("osxphotos.PhotosDB"):
        mgr = ApplePhotosManager(library_path=lib_dir)
        res = mgr.export_original_asset(mock_photo, export_dir, verify_checksum=True)

        assert res["is_live_photo"] is True
        assert res["checksum_verified"] is True
        assert res["companion_exported_path"] is not None
        assert Path(res["companion_exported_path"]).exists()
        assert res["companion_filesize_bytes"] == src_mov.stat().st_size
        assert res["companion_sha256"] == compute_sha256(src_mov)

