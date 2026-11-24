"""
dayvault.metadata
~~~~~~~~~~~~~~~~~
Best-effort metadata extraction for the DayVault Gallery.

Extraction happens at ingest time, while the original is still in the transient
staging window. It must never block an upload and never prevent the staging
purge. The public entry point :func:`extract_and_store` therefore catches every
exception; callers also wrap it defensively.

Source priority (first non-empty wins):

1. ``osxphotos`` record (Apple's reverse-geocoded place, people, labels, albums)
2. file EXIF/GPS through ImageIO (HEIC-aware), Pillow for JPEG fallback
3. pyicloud fields (filename/size/dates; location intentionally unavailable)
4. AVFoundation (video duration, creation date, location when present)

No network geocoder is ever used. Coordinates are stored only when present;
address fields stay NULL unless Apple supplied a reverse-geocoded place.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from dayvault.thumbs import ThumbStore, store_thumbnail

logger = logging.getLogger("dayvault.metadata")

META_VERSION = 1
_DEFAULT_THUMBS: Optional[ThumbStore] = None
_DEFAULT_THUMBS_LOCK = threading.Lock()


def get_thumb_store() -> ThumbStore:
    """Return the process-wide thumbnail store (created lazily)."""
    global _DEFAULT_THUMBS
    with _DEFAULT_THUMBS_LOCK:
        if _DEFAULT_THUMBS is None:
            _DEFAULT_THUMBS = ThumbStore()
        return _DEFAULT_THUMBS


def reset_thumb_store() -> None:
    """Close and forget the shared store (tests and cache-clear)."""
    global _DEFAULT_THUMBS
    with _DEFAULT_THUMBS_LOCK:
        if _DEFAULT_THUMBS is not None:
            try:
                _DEFAULT_THUMBS.close()
            finally:
                _DEFAULT_THUMBS = None

VIDEO_EXTENSIONS = {".mov", ".mp4", ".m4v", ".avi", ".mkv", ".3gp"}
IMAGE_EXTENSIONS = {
    ".heic",
    ".heif",
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".tif",
    ".tiff",
    ".dng",
    ".raw",
}

_EXIF_DATE_RE = re.compile(
    r"^(?P<year>\d{4})[:\-](?P<month>\d{2})[:\-](?P<day>\d{2})[ T]"
    r"(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})"
)
_OFFSET_RE = re.compile(r"^(?P<sign>[+-])(?P<hours>\d{2}):?(?P<minutes>\d{2})$")


# ---------------------------------------------------------------------------
# Small conversion helpers
# ---------------------------------------------------------------------------
def parse_offset(value: Any) -> Optional[int]:
    """Parse ``+05:45`` (or ``+0545``) into minutes east of UTC."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Some libraries store minutes directly.
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    match = _OFFSET_RE.match(str(value).strip())
    if not match:
        return None
    sign = -1 if match.group("sign") == "-" else 1
    return sign * (int(match.group("hours")) * 60 + int(match.group("minutes")))


def _system_offset_minutes(value: dt.datetime) -> int:
    """Offset the Mac's timezone had for a naive local wall-clock value."""
    try:
        aware = value.astimezone()
        offset = aware.utcoffset()
        return int(offset.total_seconds() // 60) if offset is not None else 0
    except Exception:
        return 0


def to_utc_parts(
    value: Optional[dt.datetime], offset_hint: Optional[int] = None
) -> Tuple[Optional[int], Optional[int]]:
    """Return ``(epoch_seconds, tz_offset_minutes)`` for a datetime."""
    if value is None:
        return None, None
    try:
        if value.tzinfo is not None:
            parsed = value
        elif offset_hint is not None:
            parsed = value.replace(tzinfo=dt.timezone(dt.timedelta(minutes=offset_hint)))
        else:
            parsed = value.astimezone()
        offset = parsed.utcoffset()
        offset_min = int(offset.total_seconds() // 60) if offset is not None else 0
        return int(parsed.timestamp()), offset_min
    except Exception:
        return None, None


def local_datetime(taken_at_utc: int, tz_offset_min: Optional[int]) -> dt.datetime:
    """Convert an epoch + stored offset into an offset-aware local datetime."""
    offset = int(tz_offset_min or 0)
    return dt.datetime.fromtimestamp(
        int(taken_at_utc), tz=dt.timezone(dt.timedelta(minutes=offset))
    )


def local_date_key(taken_at_utc: int, tz_offset_min: Optional[int]) -> str:
    """Local ``YYYY-MM-DD`` used for day grouping (e.g. UTC+5:45)."""
    return local_datetime(taken_at_utc, tz_offset_min).date().isoformat()


def local_datetime_iso(taken_at_utc: int, tz_offset_min: Optional[int]) -> str:
    """Local ISO 8601 string with the capture-time UTC offset."""
    return local_datetime(taken_at_utc, tz_offset_min).isoformat(timespec="seconds")


def _parse_exif_datetime(value: Any) -> Optional[dt.datetime]:
    if not value:
        return None
    text = str(value).strip()
    match = _EXIF_DATE_RE.match(text)
    if not match:
        return None
    try:
        return dt.datetime(
            int(match.group("year")),
            int(match.group("month")),
            int(match.group("day")),
            int(match.group("hour")),
            int(match.group("minute")),
            int(match.group("second")),
        )
    except ValueError:
        return None


def _as_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _first(*values: Any) -> Any:
    for value in values:
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if isinstance(value, (list, tuple, dict, set)) and not value:
            continue
        return value
    return None


def _clean_text(value: Any, limit: int = 300) -> Optional[str]:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text[:limit] or None


def format_shutter(value: Any) -> Optional[str]:
    seconds = _as_float(value)
    if seconds is None:
        return None
    if seconds <= 0:
        return None
    if seconds >= 1:
        return f"{seconds:g}s"
    denominator = int(round(1.0 / seconds))
    return f"1/{denominator}"


def _combine_camera(make: Any, model: Any, fallback: Any = None) -> Optional[str]:
    make_text = _clean_text(make, 80)
    model_text = _clean_text(model, 120)
    if make_text and model_text:
        if model_text.lower().startswith(make_text.lower()):
            return model_text
        return f"{make_text} {model_text}"
    return model_text or make_text or _clean_text(fallback, 160)


# ---------------------------------------------------------------------------
# osxphotos record
# ---------------------------------------------------------------------------
def _safe_get(obj: Any, name: str, default: Any = None) -> Any:
    try:
        return getattr(obj, name, default)
    except Exception:
        return default


def _osxphotos_probe(photo: Any) -> Dict[str, Any]:
    probe: Dict[str, Any] = {}
    if photo is None:
        return probe

    date = _safe_get(photo, "date")
    if isinstance(date, dt.datetime):
        probe["taken_at"] = date
    tz_offset = _safe_get(photo, "tzoffset")
    # osxphotos reports this value in seconds; the gallery stores minutes.
    if isinstance(tz_offset, (int, float)) and not isinstance(tz_offset, bool):
        probe["tz_offset_min"] = int(round(float(tz_offset) / 60.0))
    elif tz_offset is not None:
        probe["tz_offset_min"] = parse_offset(tz_offset)

    exif = _safe_get(photo, "exif_info")
    location = _safe_get(photo, "location")
    if isinstance(location, (tuple, list)) and len(location) == 2:
        probe["lat"] = _as_float(location[0])
        probe["lon"] = _as_float(location[1])
    probe["camera"] = _combine_camera(
        _safe_get(exif, "camera_make") if exif is not None else None,
        _safe_get(exif, "camera_model") if exif is not None else None,
    )
    probe["lens"] = _clean_text(
        _safe_get(exif, "lens_model") if exif is not None else None, 160
    )
    probe["iso"] = _as_int(_safe_get(exif, "iso") if exif is not None else None)
    probe["aperture"] = _as_float(
        _safe_get(exif, "aperture") if exif is not None else None
    )
    shutter = _safe_get(exif, "shutter_speed") if exif is not None else None
    probe["shutter"] = (
        shutter if isinstance(shutter, str) else format_shutter(shutter)
    )
    probe["focal_mm"] = _as_float(
        _safe_get(exif, "focal_length") if exif is not None else None
    )
    probe["width"] = _as_int(_safe_get(photo, "width"))
    probe["height"] = _as_int(_safe_get(photo, "height"))
    probe["duration_s"] = _as_float(
        _safe_get(exif, "duration") if exif is not None else None
    )
    probe["is_favorite"] = bool(_safe_get(photo, "favorite", False))

    place = _safe_get(photo, "place")
    if place is not None:
        address = _safe_get(place, "address")
        names = _safe_get(place, "names")
        probe["place_name"] = _clean_text(_safe_get(place, "name"), 200)
        if address is not None:
            probe["street"] = _clean_text(_safe_get(address, "street"), 200)
            probe["city"] = _clean_text(_safe_get(address, "city"), 120)
            probe["region"] = _clean_text(_safe_get(address, "state"), 120)
            probe["country"] = _clean_text(_safe_get(address, "country"), 120)
        if names is not None:
            city_values = _safe_get(names, "city") or []
            region_values = _safe_get(names, "state_province") or []
            country_values = _safe_get(names, "country") or []
            if not probe.get("city") and city_values:
                probe["city"] = _clean_text(city_values[0], 120)
            if not probe.get("region") and region_values:
                probe["region"] = _clean_text(region_values[0], 120)
            if not probe.get("country") and country_values:
                probe["country"] = _clean_text(country_values[0], 120)

    probe["is_live"] = bool(_safe_get(photo, "live_photo", False))
    probe["is_video"] = bool(_safe_get(photo, "ismovie", False))
    probe["filename"] = _clean_text(_safe_get(photo, "original_filename"), 255)

    tags: List[Tuple[str, str]] = []
    for label in _safe_get(photo, "labels", []) or []:
        if label:
            tags.append(("label", str(label)))
    for keyword in _safe_get(photo, "keywords", []) or []:
        if keyword:
            tags.append(("label", str(keyword)))
    for person in _safe_get(photo, "persons", []) or []:
        name = _safe_get(person, "name") if not isinstance(person, str) else person
        if name:
            tags.append(("person", str(name)))
    for album in _safe_get(photo, "albums", []) or []:
        title = _safe_get(album, "title") if not isinstance(album, str) else album
        if title:
            tags.append(("album", str(title)))
    probe["tags"] = tags
    return probe


# ---------------------------------------------------------------------------
# EXIF / GPS through ImageIO (HEIC-aware) and Pillow
# ---------------------------------------------------------------------------
def _rational_degrees(value: Any, ref: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        if isinstance(value, (tuple, list)) and len(value) == 3:
            degrees = float(value[0])
            minutes = float(value[1])
            seconds = float(value[2])
            result = degrees + minutes / 60.0 + seconds / 3600.0
        else:
            result = float(value)
        if str(ref or "").strip().upper() in ("S", "W"):
            result = -result
        return result
    except (TypeError, ValueError):
        return None


def _exif_probe_from_mapping(props: Dict[str, Any]) -> Dict[str, Any]:
    probe: Dict[str, Any] = {}
    exif = props.get("Exif") or props.get("{Exif}") or {}
    tiff = props.get("TIFF") or props.get("{TIFF}") or {}
    gps = props.get("GPS") or props.get("{GPS}") or {}

    offset_min = parse_offset(
        exif.get("OffsetTimeOriginal")
        or exif.get("OffsetTime")
        or exif.get("OffsetTimeDigitized")
        or tiff.get("OffsetTimeOriginal")
        or tiff.get("OffsetTime")
    )
    taken = _parse_exif_datetime(
        _first(
            exif.get("DateTimeOriginal"),
            exif.get("DateTimeDigitized"),
            tiff.get("DateTime"),
        )
    )
    if taken is not None:
        probe["taken_at"] = taken
        probe["tz_offset_min"] = offset_min

    probe["camera"] = _combine_camera(tiff.get("Make"), tiff.get("Model"))
    probe["lens"] = _clean_text(exif.get("LensModel") or exif.get("LensMake"), 160)
    iso = exif.get("ISOSpeedRatings")
    if isinstance(iso, (list, tuple)):
        iso = iso[0] if iso else None
    probe["iso"] = _as_int(iso)
    probe["aperture"] = _as_float(exif.get("FNumber") or exif.get("ApertureValue"))
    probe["shutter"] = format_shutter(
        exif.get("ExposureTime") or exif.get("ShutterSpeedValue")
    )
    probe["focal_mm"] = _as_float(exif.get("FocalLength"))
    probe["width"] = _as_int(
        _first(exif.get("PixelXDimension"), props.get("PixelWidth"))
    )
    probe["height"] = _as_int(
        _first(exif.get("PixelYDimension"), props.get("PixelHeight"))
    )

    lat = _rational_degrees(gps.get("Latitude"), gps.get("LatitudeRef"))
    lon = _rational_degrees(gps.get("Longitude"), gps.get("LongitudeRef"))
    if lat is not None and lon is not None:
        probe["lat"] = lat
        probe["lon"] = lon
    return probe


def _imageio_props(path: Path) -> Optional[Dict[str, Any]]:
    try:
        import Quartz
        import Foundation

        url = Foundation.NSURL.fileURLWithPath_(str(path))
        source = Quartz.CGImageSourceCreateWithURL(url, None)
        if source is None:
            return None
        props = Quartz.CGImageSourceCopyPropertiesAtIndex(source, 0, None)
        if not props:
            return None
        return dict(props)
    except Exception:
        return None


def _pillow_probe(path: Path) -> Dict[str, Any]:
    probe: Dict[str, Any] = {}
    try:
        from PIL import Image
        from PIL.ExifTags import GPSTAGS, TAGS

        with Image.open(path) as image:
            if probe.get("width") is None:
                probe["width"], probe["height"] = image.size
            exif = image.getexif()
            if not exif:
                return probe
            values = {TAGS.get(key, key): value for key, value in exif.items()}
            gps_ifd = {}
            try:
                gps_ifd = exif.get_ifd(34853) or {}
            except Exception:
                gps_ifd = {}
            gps_named = {GPSTAGS.get(key, key): value for key, value in gps_ifd.items()}

            taken = _parse_exif_datetime(
                _first(values.get("DateTimeOriginal"), values.get("DateTimeDigitized"))
            )
            if taken is not None:
                probe["taken_at"] = taken
                probe["tz_offset_min"] = parse_offset(
                    values.get("OffsetTimeOriginal")
                    or values.get("OffsetTime")
                    or values.get("OffsetTimeDigitized")
                )
            probe["camera"] = _combine_camera(values.get("Make"), values.get("Model"))
            probe["lens"] = _clean_text(values.get("LensModel"), 160)
            probe["iso"] = _as_int(values.get("ISOSpeedRatings"))
            probe["aperture"] = _as_float(values.get("FNumber"))
            probe["shutter"] = format_shutter(values.get("ExposureTime"))
            probe["focal_mm"] = _as_float(values.get("FocalLength"))
            lat = _rational_degrees(
                gps_named.get("GPSLatitude"), gps_named.get("GPSLatitudeRef")
            )
            lon = _rational_degrees(
                gps_named.get("GPSLongitude"), gps_named.get("GPSLongitudeRef")
            )
            if lat is not None and lon is not None:
                probe["lat"] = lat
                probe["lon"] = lon
    except Exception:
        return probe
    return probe


def _merge_probe(base: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    """Fill missing base fields from ``extra`` without overwriting good values."""
    merged = dict(base)
    for key, value in extra.items():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if isinstance(value, (list, tuple, dict, set)) and not value:
            continue
        if merged.get(key) is None:
            merged[key] = value
    return merged


def _exif_probe(path: Path) -> Dict[str, Any]:
    if path.suffix.lower() in VIDEO_EXTENSIONS:
        return {}
    probe: Dict[str, Any] = {}
    props = _imageio_props(path)
    if props:
        probe = _exif_probe_from_mapping(props)
    # Pillow often sees EXIF fields ImageIO does not expose for malformed files.
    pillow = _pillow_probe(path)
    return _merge_probe(probe, pillow)


# ---------------------------------------------------------------------------
# pyicloud and AVFoundation
# ---------------------------------------------------------------------------
def _pyicloud_probe(item: Any) -> Dict[str, Any]:
    probe: Dict[str, Any] = {}
    if item is None:
        return probe
    created = getattr(item, "created", None)
    if isinstance(created, dt.datetime):
        probe["taken_at"] = created
    probe["filename"] = _clean_text(getattr(item, "filename", None), 255)
    asset = getattr(item, "asset", None)
    for width_name, height_name in (
        ("width", "height"),
        ("asset_width", "asset_height"),
        ("original_width", "original_height"),
    ):
        width = getattr(asset, width_name, None)
        height = getattr(asset, height_name, None)
        if width and height:
            probe["width"] = _as_int(width)
            probe["height"] = _as_int(height)
            break
    if probe.get("width") is None:
        dimensions = getattr(asset, "dimensions", None)
        if isinstance(dimensions, (tuple, list)) and len(dimensions) == 2:
            probe["width"] = _as_int(dimensions[0])
            probe["height"] = _as_int(dimensions[1])
    # Per the brief, pyicloud location is treated as unavailable.
    return probe


def _av_probe(path: Path) -> Dict[str, Any]:
    probe: Dict[str, Any] = {}
    if path.suffix.lower() not in VIDEO_EXTENSIONS:
        return probe
    try:
        import AVFoundation
        import Foundation

        url = Foundation.NSURL.fileURLWithPath_(str(path))
        asset = AVFoundation.AVURLAsset.URLAssetWithURL_options_(url, None)
        duration = asset.duration()
        if getattr(duration, "timescale", 0):
            probe["duration_s"] = float(duration.value) / float(duration.timescale)
        created = asset.creationDate()
        if created is not None:
            try:
                probe["taken_at"] = dt.datetime.fromtimestamp(
                    float(created.timeIntervalSince1970()), tz=dt.timezone.utc
                )
            except Exception:
                pass
        tracks = asset.tracksWithMediaType_(AVFoundation.AVMediaTypeVideo)
        if tracks:
            size = tracks[0].naturalSize()
            probe["width"] = _as_int(size.width)
            probe["height"] = _as_int(size.height)
        try:
            for metadata in asset.commonMetadata() or []:
                common_key = metadata.commonKey()
                if common_key == AVFoundation.AVMetadataCommonKeyLocation:
                    location = metadata.stringValue()
                    if location and "," in location:
                        lat_text, lon_text = str(location).split(",", 1)
                        probe["lat"] = _as_float(lat_text.strip().rstrip("+"))
                        probe["lon"] = _as_float(lon_text.strip().rstrip("+"))
        except Exception:
            pass
    except Exception:
        return probe
    return probe


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------
def _file_mtime_parts(path: Path) -> Tuple[Optional[int], Optional[int]]:
    try:
        value = dt.datetime.fromtimestamp(path.stat().st_mtime, tz=dt.timezone.utc)
        return int(value.timestamp()), 0
    except OSError:
        return None, None


def _kind(probe_osx: Dict[str, Any], suffix: str) -> str:
    if probe_osx.get("is_live"):
        return "live"
    if probe_osx.get("is_video") or suffix.lower() in VIDEO_EXTENSIONS:
        return "video"
    return "photo"


def extract_metadata(
    path: str | Path,
    *,
    photo_info: Any = None,
    item: Any = None,
) -> Dict[str, Any]:
    """Extract and merge metadata from every available local source."""
    path = Path(path)
    osx = _osxphotos_probe(photo_info)
    exif = _exif_probe(path)
    icloud = _pyicloud_probe(item)
    av = _av_probe(path)

    # Image dimensions are cheap and reliable from the file itself.
    file_width = file_height = None
    if not exif.get("width") and path.suffix.lower() not in VIDEO_EXTENSIONS:
        try:
            from PIL import Image

            with Image.open(path) as image:
                file_width, file_height = image.size
        except Exception:
            file_width = file_height = None

    sources = [osx, exif, icloud, av]
    field_names = (
        "lat",
        "lon",
        "camera",
        "lens",
        "iso",
        "aperture",
        "shutter",
        "focal_mm",
        "width",
        "height",
        "duration_s",
    )
    meta: Dict[str, Any] = {}
    for field in field_names:
        meta[field] = _first(*(source.get(field) for source in sources))
    if meta.get("width") is None and file_width:
        meta["width"] = file_width
    if meta.get("height") is None and file_height:
        meta["height"] = file_height

    # Place: only osxphotos provides reverse-geocoded address fields.
    for field in ("place_name", "street", "city", "region", "country"):
        meta[field] = osx.get(field)

    taken_at, offset = to_utc_parts(
        osx.get("taken_at"), osx.get("tz_offset_min")
    )
    source_parts: List[str] = []
    if taken_at is not None:
        source_parts.append("osxphotos")
    if taken_at is None:
        taken_at, offset = to_utc_parts(
            exif.get("taken_at"), exif.get("tz_offset_min")
        )
        if taken_at is not None:
            source_parts.append("exif")
    if taken_at is None:
        taken_at, offset = to_utc_parts(icloud.get("taken_at"))
        if taken_at is not None:
            source_parts.append("pyicloud")
    if taken_at is None:
        taken_at, offset = to_utc_parts(av.get("taken_at"))
        if taken_at is not None:
            source_parts.append("avfoundation")
    if taken_at is None:
        taken_at, offset = _file_mtime_parts(path)
        if taken_at is not None:
            source_parts.append("file")
    if taken_at is None:
        taken_at = int(dt.datetime.now().timestamp())
        offset = 0
        source_parts.append("fallback")
    if offset is None:
        offset = 0

    kind = _kind(osx, path.suffix)
    meta.update(
        {
            "taken_at_utc": int(taken_at),
            "tz_offset_min": int(offset),
            "is_favorite": 1 if osx.get("is_favorite") else 0,
            "kind": kind,
            "meta_source": "+".join(dict.fromkeys(source_parts)) or "file",
            "meta_version": META_VERSION,
        }
    )

    tags = list(dict.fromkeys(osx.get("tags") or []))
    meta["tags"] = tags
    meta["search"] = {
        "place": " ".join(
            filter(
                None,
                [
                    meta.get("place_name"),
                    meta.get("street"),
                    meta.get("city"),
                    meta.get("region"),
                    meta.get("country"),
                ],
            )
        ),
        "people": " ".join(value for kind_name, value in tags if kind_name == "person"),
        "labels": " ".join(value for kind_name, value in tags if kind_name == "label"),
        "caption": "",
        "filename": _first(osx.get("filename"), icloud.get("filename"), path.name) or path.name,
    }
    return meta


def store_extracted_metadata(
    tracker: Any,
    asset_id: int,
    path: str | Path,
    *,
    photo_info: Any = None,
    item: Any = None,
    thumbs: Optional[ThumbStore] = None,
) -> Optional[Dict[str, Any]]:
    """Extract, persist metadata/tags/FTS and store a thumbnail.

    This function is intentionally total: any failure is swallowed so uploads
    can never be blocked by gallery bookkeeping.
    """
    try:
        path = Path(path)
        meta = extract_metadata(path, photo_info=photo_info, item=item)
        tags = meta.pop("tags", [])
        search = meta.pop("search", {})

        thumb_result = None
        try:
            thumb_result = store_thumbnail(
                thumbs or get_thumb_store(), int(asset_id), path
            )
        except Exception as exc:  # thumbnails must never block metadata
            logger.debug("Gallery thumbnail skipped: %s", type(exc).__name__)
        if thumb_result is not None and thumb_result.placeholder:
            meta["placeholder"] = thumb_result.placeholder

        tracker.save_asset_metadata(int(asset_id), meta)
        tracker.save_asset_tags(int(asset_id), tags)
        tracker.index_asset_search(
            int(asset_id),
            place=search.get("place", ""),
            people=search.get("people", ""),
            labels=search.get("labels", ""),
            caption=search.get("caption", ""),
            filename=search.get("filename", ""),
        )
        return meta
    except Exception as exc:  # pragma: no cover - defensive breadth
        logger.debug("Gallery metadata extraction skipped: %s", type(exc).__name__)
        return None


# Convenience alias used by ingest paths.
extract_and_store = store_extracted_metadata
