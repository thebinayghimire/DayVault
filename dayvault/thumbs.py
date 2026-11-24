"""
dayvault.thumbs
~~~~~~~~~~~~~~~
Bounded SQLite thumbnail store used by the gallery.

Thumbnails are derived artifacts only: they can always be regenerated from the
ledger's source media via a backfill. The database lives at
``~/.dayvault/thumbs.db`` by default, mode ``0600``, and is wiped by
``dayvault cache-clear``.

Generation rules:
- longest side 300 px, EXIF orientation baked in
- WebP when Pillow supports it, otherwise JPEG, quality 70
- videos use an AVFoundation frame (the same generator used for Telegram thumbs)
- a 4x3 average-colour placeholder is produced alongside the image
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import sqlite3
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("dayvault.thumbs")

DEFAULT_THUMBS_PATH = Path.home() / ".dayvault" / "thumbs.db"
THUMB_MAX_SIDE = 300
THUMB_QUALITY = 70
PLACEHOLDER_COLS = 4
PLACEHOLDER_ROWS = 3

_CREATE = """
CREATE TABLE IF NOT EXISTS thumbs (
    asset_id    INTEGER PRIMARY KEY,
    data        BLOB NOT NULL,
    mime        TEXT NOT NULL,
    width       INTEGER NOT NULL,
    height      INTEGER NOT NULL,
    etag        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
"""


@dataclass
class ThumbResult:
    data: bytes
    mime: str
    width: int
    height: int
    placeholder: Optional[bytes] = None

    @property
    def etag(self) -> str:
        return hashlib.sha256(self.data).hexdigest()[:32]


def _utc_now() -> str:
    import datetime as _dt

    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _chmod(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _pillow_available() -> bool:
    try:
        import PIL  # noqa: F401

        return True
    except Exception:  # pragma: no cover - Pillow is a hard dependency
        return False


def _webp_supported() -> bool:
    try:
        from PIL import features

        return bool(features.check("webp"))
    except Exception:  # pragma: no cover - defensive
        return False


def _encode_image(image) -> Tuple[bytes, str]:
    from PIL import Image, ImageOps

    image = ImageOps.exif_transpose(image)
    if image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    image.thumbnail((THUMB_MAX_SIDE, THUMB_MAX_SIDE), Image.LANCZOS)
    buffer = io.BytesIO()
    if _webp_supported():
        image.save(buffer, format="WEBP", quality=THUMB_QUALITY, method=4)
        return buffer.getvalue(), "image/webp"
    image.save(buffer, format="JPEG", quality=THUMB_QUALITY, optimize=True)
    return buffer.getvalue(), "image/jpeg"


def _quartz_thumbnail_bytes(path: Path, max_side: int) -> Optional[bytes]:
    """Use ImageIO/CoreGraphics (HEIC-native) to produce a JPEG thumbnail."""
    try:
        import Quartz
        import AppKit
        import Foundation

        url = Foundation.NSURL.fileURLWithPath_(str(path))
        source = Quartz.CGImageSourceCreateWithURL(url, None)
        if source is None:
            return None
        options = {
            Quartz.kCGImageSourceCreateThumbnailFromImageAlways: True,
            Quartz.kCGImageSourceThumbnailMaxPixelSize: int(max_side),
            Quartz.kCGImageSourceCreateThumbnailWithTransform: True,
        }
        image = Quartz.CGImageSourceCreateThumbnailAtIndex(source, 0, options)
        if image is None:
            return None
        bitmap = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(image)
        props = {
            AppKit.NSImageCompressionFactor: Foundation.NSNumber.numberWithDouble_(0.7)
        }
        data = bitmap.representationUsingType_properties_(
            AppKit.NSBitmapImageFileTypeJPEG, props
        )
        if data is None:
            return None
        return bytes(data)
    except Exception as exc:  # pragma: no cover - platform dependent
        logger.debug("ImageIO thumbnail unavailable: %s", type(exc).__name__)
        return None


def _sips_thumbnail_bytes(path: Path, max_side: int) -> Optional[bytes]:
    """Last-resort HEIC/RAW conversion using macOS sips, in a private temp dir."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="dayvault-thumb-"))
    _chmod(tmp_dir, 0o700)
    target = tmp_dir / "thumb.jpg"
    try:
        subprocess.run(
            [
                "sips",
                "-s",
                "format",
                "jpeg",
                "-s",
                "formatOptions",
                "70",
                "--resampleHeightWidthMax",
                str(int(max_side)),
                str(path),
                "--out",
                str(target),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        if target.exists() and target.stat().st_size > 0:
            return target.read_bytes()
        return None
    except Exception as exc:  # pragma: no cover - platform dependent
        logger.debug("sips thumbnail unavailable: %s", type(exc).__name__)
        return None
    finally:
        try:
            if target.exists():
                target.unlink()
            tmp_dir.rmdir()
        except OSError:
            pass


def _video_frame_bytes(path: Path) -> Optional[bytes]:
    """Extract a frame with AVFoundation, returning JPEG bytes."""
    try:
        import AVFoundation
        import AppKit
        import CoreMedia
        import Foundation

        url = Foundation.NSURL.fileURLWithPath_(str(path))
        asset = AVFoundation.AVURLAsset.URLAssetWithURL_options_(url, None)
        generator = AVFoundation.AVAssetImageGenerator.assetImageGeneratorWithAsset_(
            asset
        )
        generator.setAppliesPreferredTrackTransform_(True)
        generator.setMaximumSize_(Foundation.NSSize(THUMB_MAX_SIDE, THUMB_MAX_SIDE))
        duration = asset.duration()
        seconds = (
            duration.value / duration.timescale if getattr(duration, "timescale", 0) else 0
        )
        target = min(1.0, max(0.1, seconds / 2.0)) if seconds else 0.0
        image = None
        for sample in (target, 0.0):
            try:
                time = CoreMedia.CMTimeMakeWithSeconds(sample, 600)
                image, _ = generator.copyCGImageAtTime_actualTime_error_(
                    time, None, None
                )
                if image:
                    break
            except Exception:
                continue
        if image is None:
            return None
        bitmap = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(image)
        props = {
            AppKit.NSImageCompressionFactor: Foundation.NSNumber.numberWithDouble_(0.7)
        }
        data = bitmap.representationUsingType_properties_(
            AppKit.NSBitmapImageFileTypeJPEG, props
        )
        return bytes(data) if data is not None else None
    except Exception as exc:  # pragma: no cover - platform dependent
        logger.debug("AVFoundation thumbnail unavailable: %s", type(exc).__name__)
        return None


def make_placeholder(image) -> bytes:
    """Return 36 bytes: a 4x3 RGB average-colour grid."""
    from PIL import Image

    if image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    small = image.resize((PLACEHOLDER_COLS, PLACEHOLDER_ROWS), Image.BOX).convert("RGB")
    return small.tobytes()


def generate_thumbnail(path: str | Path) -> Optional[ThumbResult]:
    """Generate a thumbnail + placeholder from an image or video file."""
    path = Path(path)
    if not path.exists() or not _pillow_available():
        return None

    from PIL import Image

    data: Optional[bytes] = None
    source_image = None
    suffix = path.suffix.lower()
    is_video = suffix in (".mov", ".mp4", ".m4v", ".avi", ".mkv")

    try:
        if is_video:
            data = _video_frame_bytes(path)
            if data:
                source_image = Image.open(io.BytesIO(data))
        else:
            try:
                with Image.open(path) as image:
                    image.load()
                    data, _mime = _encode_image(image)
                    source_image = image.copy()
            except Exception:
                # HEIC/RAW/TIFF fallback through the native imaging stack.
                data = _quartz_thumbnail_bytes(path, THUMB_MAX_SIDE)
                if not data:
                    data = _sips_thumbnail_bytes(path, THUMB_MAX_SIDE)
                if data:
                    source_image = Image.open(io.BytesIO(data))
    except Exception as exc:
        logger.debug("Thumbnail generation failed: %s", type(exc).__name__)
        return None

    if not data:
        return None

    # Normalise every path through Pillow so orientation and encoding match.
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            data, mime = _encode_image(image)
            placeholder = make_placeholder(image)
            width, height = image.size
    except Exception as exc:
        logger.debug("Thumbnail encoding failed: %s", type(exc).__name__)
        return None

    if source_image is not None:
        try:
            source_image.close()
        except Exception:
            pass

    return ThumbResult(
        data=data,
        mime=mime,
        width=int(width),
        height=int(height),
        placeholder=placeholder,
    )


def thumbs_path() -> Path:
    override = os.environ.get("DAYVAULT_THUMBS_PATH")
    if override:
        return Path(override).expanduser().resolve()
    return DEFAULT_THUMBS_PATH


class ThumbStore:
    """Thread-safe thumbnail cache backed by a private SQLite database."""

    def __init__(self, path: Optional[str | Path] = None):
        self.path = Path(path or thumbs_path()).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _chmod(self.path.parent, 0o700)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=30000")
            self.conn.executescript(_CREATE)
            self.conn.commit()
        self._harden()

    def _harden(self) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            target = Path(str(self.path) + suffix)
            if target.exists():
                _chmod(target, 0o600)

    def put(self, asset_id: int, result: ThumbResult) -> None:
        self.put_many([(asset_id, result)])

    def put_many(self, items) -> None:
        """Store many thumbnails in one transaction (demo/backfill)."""
        rows = [
            (
                int(asset_id),
                result.data,
                result.mime,
                int(result.width),
                int(result.height),
                result.etag,
                _utc_now(),
            )
            for asset_id, result in items
        ]
        if not rows:
            return
        with self._lock:
            self.conn.executemany(
                """INSERT INTO thumbs (asset_id, data, mime, width, height, etag, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(asset_id) DO UPDATE SET
                     data=excluded.data, mime=excluded.mime, width=excluded.width,
                     height=excluded.height, etag=excluded.etag,
                     created_at=excluded.created_at""",
                rows,
            )
            self.conn.commit()
        self._harden()

    def get(self, asset_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM thumbs WHERE asset_id = ?", (int(asset_id),)
            ).fetchone()
        return dict(row) if row else None

    def delete(self, asset_id: int) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM thumbs WHERE asset_id = ?", (int(asset_id),))
            self.conn.commit()

    def count(self) -> int:
        with self._lock:
            try:
                return int(self.conn.execute("SELECT COUNT(*) FROM thumbs").fetchone()[0])
            except sqlite3.Error:
                return 0

    def stats(self) -> Dict[str, Any]:
        total = 0
        for suffix in ("", "-wal", "-shm", "-journal"):
            target = Path(str(self.path) + suffix)
            try:
                total += target.stat().st_size
            except OSError:
                pass
        return {
            "path": str(self.path),
            "exists": self.path.exists(),
            "size_bytes": total,
            "count": self.count(),
        }

    def clear(self) -> Dict[str, Any]:
        before = self.stats()
        with self._lock:
            try:
                self.conn.execute("DELETE FROM thumbs")
                self.conn.commit()
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self.conn.execute("VACUUM")
            except sqlite3.Error:
                pass
        after = self.stats()
        return {"before": before, "after": after}

    def close(self) -> None:
        with self._lock:
            try:
                self.conn.commit()
                self.conn.close()
            except sqlite3.Error:
                pass


def store_thumbnail(
    thumbs: ThumbStore,
    asset_id: int,
    path: str | Path,
) -> Optional[ThumbResult]:
    """Best-effort thumbnail generation + storage. Never raises."""
    try:
        result = generate_thumbnail(path)
        if result is not None:
            thumbs.put(asset_id, result)
        return result
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Could not store thumbnail: %s", type(exc).__name__)
        return None
