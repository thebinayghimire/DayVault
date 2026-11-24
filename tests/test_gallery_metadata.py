"""
Gallery metadata extraction, timezone grouping, thumbnail store and schema.
"""

import asyncio
import datetime as dt
import hashlib
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

import dayvault.metadata as metadata_module
import dayvault.thumbs as thumbs_module
import dayvault.tracker as tracker_module
from dayvault.metadata import (
    extract_metadata,
    format_shutter,
    local_date_key,
    local_datetime_iso,
    parse_offset,
    store_extracted_metadata,
    to_utc_parts,
)
from dayvault.thumbs import (
    THUMB_MAX_SIDE,
    ThumbStore,
    generate_thumbnail,
    make_placeholder,
)
from dayvault.tracker import UploadTracker


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def make_tracker(tmp_path):
    return UploadTracker(db_path=tmp_path / "dayvault.db")


def add_upload(tracker, uuid="asset-1", **overrides):
    values = dict(
        uuid=uuid,
        original_filename="IMG_0001.HEIC",
        media_type="photo",
        format="HEIC",
        capture_date=None,
        original_filesize=100,
        source_sha256=uuid * 8,
        status="uploaded",
    )
    values.update(overrides)
    return tracker.record_upload(**values)


def make_jpeg(path, size=(400, 200), color=(10, 120, 200), exif=None):
    from PIL import Image

    image = Image.new("RGB", size, color)
    if exif is not None:
        raw = image.getexif()
        for key, value in exif.items():
            raw[key] = value
        image.save(path, exif=raw)
    else:
        image.save(path)
    return path


def fake_osx_photo(**overrides):
    place = SimpleNamespace(
        name="Bhaktapur",
        address=SimpleNamespace(
            street="Durbar Square", city="Bhaktapur", state="Bagmati", country="Nepal"
        ),
        names=SimpleNamespace(
            city=["Bhaktapur"], state_province=["Bagmati"], country=["Nepal"]
        ),
    )
    exif = SimpleNamespace(
        camera_make="Apple",
        camera_model="iPhone 15 Pro",
        lens_model="Main Camera",
        iso=64,
        aperture=1.78,
        shutter_speed=1 / 125,
        focal_length=6.86,
        duration=None,
    )
    values = dict(
        date=dt.datetime(
            2024, 3, 15, 10, 30, tzinfo=dt.timezone(dt.timedelta(minutes=345))
        ),
        tzoffset=20700,
        exif_info=exif,
        location=(27.671, 85.429),
        width=4032,
        height=3024,
        favorite=True,
        place=place,
        live_photo=False,
        ismovie=False,
        original_filename="IMG_0001.HEIC",
        labels=["Temple"],
        keywords=["Heritage"],
        persons=[SimpleNamespace(name="Asha")],
        albums=[SimpleNamespace(title="Nepal")],
    )
    values.update(overrides)
    return SimpleNamespace(**values)


# ---------------------------------------------------------------------------
# Time math
# ---------------------------------------------------------------------------
def test_parse_offset_supports_colon_and_compact_forms():
    assert parse_offset("+05:45") == 345
    assert parse_offset("-0700") == -420
    assert parse_offset("+00:00") == 0
    assert parse_offset("nonsense") is None
    assert parse_offset(None) is None


def test_to_utc_parts_naive_uses_supplied_offset():
    epoch, offset = to_utc_parts(dt.datetime(2024, 3, 15, 10, 30), 345)
    assert offset == 345
    assert epoch == int(
        dt.datetime(2024, 3, 15, 4, 45, tzinfo=dt.timezone.utc).timestamp()
    )


def test_local_date_key_uses_capture_offset_not_utc():
    # 2024-03-15 23:30 in Kathmandu is 2024-03-15 17:45 UTC, same date.
    epoch = int(
        dt.datetime(2024, 3, 15, 17, 45, tzinfo=dt.timezone.utc).timestamp()
    )
    assert local_date_key(epoch, 345) == "2024-03-15"

    # 2024-03-16 00:15 in Kathmandu is still 2024-03-15 18:30 UTC.
    epoch = int(
        dt.datetime(2024, 3, 15, 18, 30, tzinfo=dt.timezone.utc).timestamp()
    )
    assert local_date_key(epoch, 345) == "2024-03-16"


def test_local_datetime_iso_round_trips_offset():
    epoch, offset = to_utc_parts(dt.datetime(2024, 3, 15, 10, 30), 345)
    assert local_datetime_iso(epoch, offset) == "2024-03-15T10:30:00+05:45"


def test_format_shutter():
    assert format_shutter(1 / 125) == "1/125"
    assert format_shutter(2) == "2s"
    assert format_shutter(0) is None
    assert format_shutter(None) is None


# ---------------------------------------------------------------------------
# Source probes
# ---------------------------------------------------------------------------
def test_osxphotos_probe_reads_place_tags_and_seconds_offset():
    probe = metadata_module._osxphotos_probe(fake_osx_photo())
    assert probe["tz_offset_min"] == 345  # 20700 seconds
    assert probe["place_name"] == "Bhaktapur"
    assert probe["city"] == "Bhaktapur"
    assert probe["region"] == "Bagmati"
    assert probe["country"] == "Nepal"
    assert ("person", "Asha") in probe["tags"]
    assert ("label", "Temple") in probe["tags"]
    assert ("label", "Heritage") in probe["tags"]
    assert ("album", "Nepal") in probe["tags"]
    assert probe["is_favorite"] is True


def test_osxphotos_probe_uses_place_name_lists_when_address_missing():
    photo = fake_osx_photo(
        place=SimpleNamespace(
            name=None,
            address=None,
            names=SimpleNamespace(
                city=["Lalitpur"],
                state_province=["Bagmati"],
                country=["Nepal"],
            ),
        )
    )
    probe = metadata_module._osxphotos_probe(photo)
    assert probe["city"] == "Lalitpur"
    assert probe["region"] == "Bagmati"
    assert probe["country"] == "Nepal"


def test_pyicloud_probe_never_reads_location():
    item = SimpleNamespace(
        created=dt.datetime(2024, 1, 2, 3, 4, tzinfo=dt.timezone.utc),
        filename="IMG_0002.JPG",
        asset=SimpleNamespace(width=100, height=50),
        location=(1.0, 2.0),
    )
    probe = metadata_module._pyicloud_probe(item)
    assert probe["taken_at"] == item.created
    assert probe["filename"] == "IMG_0002.JPG"
    assert (probe["width"], probe["height"]) == (100, 50)
    assert "lat" not in probe and "lon" not in probe


def test_extract_metadata_prefers_osxphotos_and_keeps_address():
    path = Path("/does/not/exist/IMG_0001.HEIC")
    meta = extract_metadata(path, photo_info=fake_osx_photo())
    assert meta["taken_at_utc"] == int(
        dt.datetime(2024, 3, 15, 4, 45, tzinfo=dt.timezone.utc).timestamp()
    )
    assert meta["tz_offset_min"] == 345
    assert meta["place_name"] == "Bhaktapur"
    assert meta["city"] == "Bhaktapur"
    assert meta["camera"] == "Apple iPhone 15 Pro"
    assert meta["is_favorite"] == 1
    assert meta["kind"] == "photo"
    assert "osxphotos" in meta["meta_source"]


def test_extract_metadata_exif_gps_stores_coordinates_only(tmp_path, monkeypatch):
    path = make_jpeg(tmp_path / "gps.jpg")
    monkeypatch.setattr(
        metadata_module,
        "_imageio_props",
        lambda _path: {
            "{Exif}": {"DateTimeOriginal": "2024:06:01 12:00:00"},
            "{GPS}": {
                "Latitude": (27.0, 40.0, 0.0),
                "LatitudeRef": "N",
                "Longitude": (85.0, 20.0, 0.0),
                "LongitudeRef": "E",
            },
        },
    )
    meta = extract_metadata(path)
    assert meta["lat"] == pytest.approx(27.666666, rel=1e-4)
    assert meta["lon"] == pytest.approx(85.333333, rel=1e-4)
    # No online geocoding: coordinates never invent an address.
    assert meta["place_name"] is None
    assert meta["city"] is None


def test_extract_metadata_reads_pillow_exif_with_offset(tmp_path):
    exif = {
        36867: "2024:03:15 10:30:00",
        36881: "+05:45",
        271: "Apple",
        272: "iPhone 15",
    }
    path = make_jpeg(tmp_path / "exif.jpg", exif=exif)
    meta = extract_metadata(path)
    assert meta["camera"] == "Apple iPhone 15"
    assert meta["tz_offset_min"] == 345
    assert local_date_key(meta["taken_at_utc"], 345) == "2024-03-15"


def test_extract_metadata_pyicloud_fallback_when_file_has_no_exif(tmp_path, monkeypatch):
    path = make_jpeg(tmp_path / "plain.jpg")
    monkeypatch.setattr(metadata_module, "_imageio_props", lambda _path: None)
    item = SimpleNamespace(
        created=dt.datetime(2022, 12, 31, 23, 0, tzinfo=dt.timezone.utc),
        filename="IMG_0004.JPG",
        asset=SimpleNamespace(width=10, height=20),
    )
    meta = extract_metadata(path, item=item)
    assert meta["taken_at_utc"] == int(item.created.timestamp())
    assert meta["width"] == 400  # dimensions come from the real file first
    assert "pyicloud" in meta["meta_source"]


def test_extract_metadata_video_kind_from_extension(tmp_path, monkeypatch):
    path = tmp_path / "clip.mov"
    path.write_bytes(b"not-a-real-video")
    monkeypatch.setattr(metadata_module, "_av_probe", lambda _path: {})
    meta = extract_metadata(path)
    assert meta["kind"] == "video"


def test_extract_metadata_live_photo_kind():
    meta = extract_metadata(
        Path("/missing/heic"), photo_info=fake_osx_photo(live_photo=True)
    )
    assert meta["kind"] == "live"


# ---------------------------------------------------------------------------
# Thumbnails
# ---------------------------------------------------------------------------
def test_generate_thumbnail_webp_and_max_side(tmp_path):
    path = make_jpeg(tmp_path / "large.jpg", size=(1200, 600))
    result = generate_thumbnail(path)
    assert result is not None
    assert result.mime in ("image/webp", "image/jpeg")
    assert max(result.width, result.height) == THUMB_MAX_SIDE
    assert len(result.placeholder) == 36
    assert len(result.etag) == 32


def test_generate_thumbnail_bakes_orientation(tmp_path):
    path = make_jpeg(tmp_path / "rotated.jpg", size=(400, 200), exif={274: 6})
    result = generate_thumbnail(path)
    assert (result.width, result.height) == (150, 300)


def test_placeholder_is_4x3_rgb_grid():
    from PIL import Image

    placeholder = make_placeholder(Image.new("RGB", (12, 9), (255, 0, 0)))
    assert len(placeholder) == 36
    assert placeholder[:3] == b"\xff\x00\x00"


def test_generate_thumbnail_missing_file_returns_none(tmp_path):
    assert generate_thumbnail(tmp_path / "missing.jpg") is None


def test_thumbnail_store_roundtrip_and_permissions(tmp_path):
    store = ThumbStore(tmp_path / "thumbs.db")
    path = make_jpeg(tmp_path / "pic.jpg")
    result = generate_thumbnail(path)
    store.put(7, result)
    row = store.get(7)
    assert row["data"] == result.data
    assert row["mime"] == result.mime
    assert row["etag"] == result.etag
    assert store.count() == 1
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700
    store.close()


def test_thumbnail_store_clear(tmp_path):
    store = ThumbStore(tmp_path / "thumbs.db")
    store.put(1, generate_thumbnail(make_jpeg(tmp_path / "pic.jpg")))
    before = store.count()
    assert before == 1
    store.clear()
    assert store.count() == 0
    store.put(2, generate_thumbnail(make_jpeg(tmp_path / "pic2.jpg")))
    assert store.count() == 1
    store.close()


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------
def test_store_extracted_metadata_persists_meta_tags_and_fts(tmp_path):
    tracker = make_tracker(tmp_path)
    store = ThumbStore(tmp_path / "thumbs.db")
    asset_id = add_upload(tracker)
    result = store_extracted_metadata(
        tracker,
        asset_id,
        make_jpeg(tmp_path / "pic.jpg"),
        photo_info=fake_osx_photo(),
        thumbs=store,
    )
    assert result is not None
    meta = tracker.get_asset_meta(asset_id)
    assert meta["taken_at_utc"] == result["taken_at_utc"]
    assert meta["place_name"] == "Bhaktapur"
    assert meta["placeholder"] is not None
    tags = tracker.get_asset_tags(asset_id)
    assert {"kind": "person", "value": "Asha"} in tags
    assert store.count() == 1
    if tracker.fts5_available:
        row = tracker.conn.execute(
            "SELECT rowid FROM asset_fts WHERE asset_fts MATCH ?", ("Bhaktapur",)
        ).fetchone()
        assert row is not None and row[0] == asset_id
    tracker.close()
    store.close()


def test_store_extracted_metadata_swallows_extraction_failure(tmp_path, monkeypatch):
    tracker = make_tracker(tmp_path)
    asset_id = add_upload(tracker)

    def explode(*_args, **_kwargs):
        raise RuntimeError("metadata exploded")

    monkeypatch.setattr(metadata_module, "extract_metadata", explode)
    assert (
        store_extracted_metadata(
            tracker,
            asset_id,
            tmp_path / "missing.jpg",
            thumbs=ThumbStore(tmp_path / "thumbs.db"),
        )
        is None
    )
    tracker.close()


def test_store_extracted_metadata_swallows_thumbnail_failure(tmp_path, monkeypatch):
    tracker = make_tracker(tmp_path)
    asset_id = add_upload(tracker)

    def explode(*_args, **_kwargs):
        raise RuntimeError("thumbnail exploded")

    monkeypatch.setattr(metadata_module, "store_thumbnail", explode)
    result = store_extracted_metadata(
        tracker, asset_id, tmp_path / "missing.jpg", thumbs=SimpleNamespace()
    )
    assert result is not None
    assert tracker.get_asset_meta(asset_id)["taken_at_utc"] == result["taken_at_utc"]
    tracker.close()


def test_asset_meta_is_idempotent_and_updates_values(tmp_path):
    tracker = make_tracker(tmp_path)
    asset_id = add_upload(tracker)
    tracker.save_asset_metadata(asset_id, {"taken_at_utc": 100, "city": "Kathmandu"})
    tracker.save_asset_metadata(asset_id, {"taken_at_utc": 200, "city": "Pokhara"})
    meta = tracker.get_asset_meta(asset_id)
    assert meta["taken_at_utc"] == 200
    assert meta["city"] == "Pokhara"
    assert tracker.gallery_metadata_stats()["metadata_count"] == 1
    tracker.close()


def test_asset_tags_are_replaced_and_sanitized(tmp_path):
    tracker = make_tracker(tmp_path)
    asset_id = add_upload(tracker)
    tracker.save_asset_tags(
        asset_id,
        [("person", " Asha "), ("label", "Temple"), ("bogus", "nope"), ("person", "Asha")],
    )
    tags = tracker.get_asset_tags(asset_id)
    assert tags == [
        {"kind": "label", "value": "Temple"},
        {"kind": "person", "value": "Asha"},
    ]
    tracker.save_asset_tags(asset_id, [("album", "Nepal")])
    assert tracker.get_asset_tags(asset_id) == [{"kind": "album", "value": "Nepal"}]
    tracker.close()


def test_fts_fallback_disables_indexing(tmp_path, monkeypatch):
    tracker = make_tracker(tmp_path)
    assert tracker.fts5_available is True
    tracker.close()

    monkeypatch.setattr(
        tracker_module,
        "CREATE_FTS_TABLE",
        "CREATE VIRTUAL TABLE asset_fts USING definitely_not_fts5(x)",
    )
    tracker = make_tracker(tmp_path)
    assert tracker.fts5_available is False
    asset_id = add_upload(tracker, uuid="asset-fts")
    tracker.index_asset_search(asset_id, place="Bhaktapur")  # no-op, no raise
    tracker.close()


def test_gallery_schema_and_indexes_exist(tmp_path):
    tracker = make_tracker(tmp_path)
    tables = {
        row[0]
        for row in tracker.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert {"asset_meta", "asset_tags"}.issubset(tables)
    indexes = {
        row[0]
        for row in tracker.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        ).fetchall()
    }
    assert "idx_meta_taken" in indexes
    assert "idx_tags_kind_value" in indexes
    columns = {
        row[1]
        for row in tracker.conn.execute("PRAGMA table_info(asset_meta)").fetchall()
    }
    assert {
        "taken_at_utc",
        "tz_offset_min",
        "lat",
        "lon",
        "place_name",
        "placeholder",
        "meta_version",
    }.issubset(columns)
    tracker.close()


# ---------------------------------------------------------------------------
# Ingest hooks
# ---------------------------------------------------------------------------
def test_icloud_ingest_extracts_inside_staging_window(tmp_path, monkeypatch):
    from dayvault.icloud import ICloudMediaItem, ICloudZeroStorageUploader
    import dayvault.icloud as icloud_module

    staging = tmp_path / "staging"
    staging.mkdir()
    tracker = make_tracker(tmp_path)
    item = ICloudMediaItem(
        id="asset-hook",
        filename="IMG_HOOK.JPG",
        size=7,
        created=dt.datetime(2026, 11, 1, 9, 30, tzinfo=dt.timezone.utc),
        item_type="image",
        is_video=False,
        asset=SimpleNamespace(
            download_url=lambda mode: None,
            download=lambda mode: b"payload",
        ),
    )

    def fake_stream(item, dest_path, chunk_size=1024, progress_callback=None, should_cancel=None):
        Path(dest_path).write_bytes(b"payload")
        return hashlib.sha256(b"payload").hexdigest()

    monkeypatch.setattr(icloud_module, "stream_icloud_asset_to_file", fake_stream)
    seen = {}

    def capture(tracker_arg, asset_id, path, **kwargs):
        seen["asset_id"] = asset_id
        seen["path"] = Path(path)
        seen["exists_during"] = Path(path).exists()
        return {"taken_at_utc": 1}

    monkeypatch.setattr(metadata_module, "extract_and_store", capture)
    message = SimpleNamespace(id=777, media=None)

    async def send_file(target, path, **kwargs):
        return message

    client = SimpleNamespace(client=SimpleNamespace(send_file=send_file))
    uploader = ICloudZeroStorageUploader(tracker=tracker, staging_dir=staging)

    result = asyncio.run(uploader.stream_and_upload(item, client))

    assert result["status"] == "uploaded"
    row = tracker.get_uploads_by_uuid(item.id)[0]
    assert seen["asset_id"] == row["id"]
    assert seen["exists_during"] is True
    assert list(staging.glob("transient_*")) == []
    assert row["cleanup_verified"] == 1
    tracker.close()


def test_icloud_ingest_extraction_failure_does_not_block_upload(tmp_path, monkeypatch):
    from dayvault.icloud import ICloudMediaItem, ICloudZeroStorageUploader
    import dayvault.icloud as icloud_module

    staging = tmp_path / "staging"
    staging.mkdir()
    tracker = make_tracker(tmp_path)
    item = ICloudMediaItem(
        id="asset-hook-fail",
        filename="IMG_FAIL.JPG",
        size=7,
        created=None,
        item_type="image",
        is_video=False,
        asset=SimpleNamespace(
            download_url=lambda mode: None,
            download=lambda mode: b"payload",
        ),
    )

    def fake_stream(item, dest_path, chunk_size=1024, progress_callback=None, should_cancel=None):
        Path(dest_path).write_bytes(b"payload")
        return hashlib.sha256(b"payload").hexdigest()

    monkeypatch.setattr(icloud_module, "stream_icloud_asset_to_file", fake_stream)
    monkeypatch.setattr(
        metadata_module,
        "extract_and_store",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    async def send_file(target, path, **kwargs):
        return SimpleNamespace(id=888, media=None)

    client = SimpleNamespace(client=SimpleNamespace(send_file=send_file))
    uploader = ICloudZeroStorageUploader(tracker=tracker, staging_dir=staging)
    result = asyncio.run(uploader.stream_and_upload(item, client))

    assert result["status"] == "uploaded"
    assert list(staging.glob("transient_*")) == []
    tracker.close()
