"""
dayvault.preview
~~~~~~~~~~~~~~~~
Bounded, disposable preview cache for the gallery.

The cache lives at ``~/.dayvault/cache/`` (mode ``0700``) and is capped by the
``gallery_cache_mb`` setting (default 500 MB). It is purged after every write
and on startup. Files are always regenerated from source media; removing the
directory loses nothing.

Previews are JPEG, longest side 2048 px, orientation baked in. HEIC/HEIF/RAW
conversion uses macOS ImageIO or ``sips`` because Pillow cannot decode every
Apple format.
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger("dayvault.preview")

DEFAULT_CACHE_DIR = Path.home() / ".dayvault" / "cache"
DEFAULT_CAP_MB = 500
PREVIEW_MAX_SIDE = 2048
PREVIEW_QUALITY = 82
PREVIEW_VERSION = 1


def cache_dir() -> Path:
    override = os.environ.get("DAYVAULT_CACHE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return DEFAULT_CACHE_DIR


def _chmod(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _source_key(asset_id: int, source_path: Path, key: Optional[str] = None) -> str:
    if key:
        material = f"{PREVIEW_VERSION}:{asset_id}:{key}"
    else:
        try:
            stat = source_path.stat()
            material = (
                f"{PREVIEW_VERSION}:{asset_id}:{source_path}:"
                f"{stat.st_size}:{stat.st_mtime_ns}"
            )
        except OSError:
            material = f"{PREVIEW_VERSION}:{asset_id}:{source_path}"
    return hashlib.sha256(material.encode("utf-8", "replace")).hexdigest()[:32]


def _convert_with_pillow(source: Path, target: Path) -> bool:
    try:
        from PIL import Image, ImageOps

        with Image.open(source) as image:
            image.load()
            image = ImageOps.exif_transpose(image)
            if image.mode in ("RGBA", "LA", "P"):
                background = Image.new("RGB", image.size, (18, 20, 26))
                rgba = image.convert("RGBA")
                background.paste(rgba, mask=rgba.getchannel("A"))
                image = background
            elif image.mode != "RGB":
                image = image.convert("RGB")
            image.thumbnail((PREVIEW_MAX_SIDE, PREVIEW_MAX_SIDE), Image.LANCZOS)
            image.save(target, format="JPEG", quality=PREVIEW_QUALITY, optimize=True)
        return target.exists() and target.stat().st_size > 0
    except Exception as exc:
        logger.debug("Pillow preview conversion failed: %s", type(exc).__name__)
        return False


def _convert_with_imageio(source: Path, target: Path) -> bool:
    try:
        import AppKit
        import Foundation
        import Quartz

        url = Foundation.NSURL.fileURLWithPath_(str(source))
        image_source = Quartz.CGImageSourceCreateWithURL(url, None)
        if image_source is None:
            return False
        options = {
            Quartz.kCGImageSourceCreateThumbnailFromImageAlways: True,
            Quartz.kCGImageSourceThumbnailMaxPixelSize: PREVIEW_MAX_SIDE,
            Quartz.kCGImageSourceCreateThumbnailWithTransform: True,
        }
        image = Quartz.CGImageSourceCreateThumbnailAtIndex(image_source, 0, options)
        if image is None:
            return False
        bitmap = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(image)
        props = {
            AppKit.NSImageCompressionFactor: Foundation.NSNumber.numberWithDouble_(
                PREVIEW_QUALITY / 100.0
            )
        }
        data = bitmap.representationUsingType_properties_(
            AppKit.NSBitmapImageFileTypeJPEG, props
        )
        if data is None:
            return False
        target.write_bytes(bytes(data))
        return target.stat().st_size > 0
    except Exception as exc:
        logger.debug("ImageIO preview conversion failed: %s", type(exc).__name__)
        return False


def _convert_with_sips(source: Path, target: Path) -> bool:
    try:
        subprocess.run(
            [
                "sips",
                "-s",
                "format",
                "jpeg",
                "-s",
                "formatOptions",
                str(PREVIEW_QUALITY),
                "--resampleHeightWidthMax",
                str(PREVIEW_MAX_SIDE),
                str(source),
                "--out",
                str(target),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
        )
        return target.exists() and target.stat().st_size > 0
    except Exception as exc:
        logger.debug("sips preview conversion failed: %s", type(exc).__name__)
        return False


def convert_to_preview(source: str | Path, target: str | Path) -> bool:
    """Convert one source file into a 2048 px JPEG, trying macOS paths."""
    source = Path(source)
    target = Path(target)
    if not source.exists():
        return False
    for converter in (_convert_with_pillow, _convert_with_imageio, _convert_with_sips):
        try:
            if converter(source, target):
                return True
        except Exception:
            continue
        try:
            target.unlink()
        except OSError:
            pass
    return False


class PreviewCache:
    """Thread-safe LRU-ish cache bounded by a byte cap."""

    def __init__(
        self,
        root: Optional[str | Path] = None,
        cap_bytes: Optional[int] = None,
    ):
        self.root = Path(root or cache_dir()).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        _chmod(self.root, 0o700)
        self.cap_bytes = max(1, int(cap_bytes or DEFAULT_CAP_MB * 1024 * 1024))
        self._lock = threading.RLock()

    def set_cap_mb(self, value: int) -> None:
        self.cap_bytes = max(1, int(value)) * 1024 * 1024
        self.purge()

    def path_for(
        self, asset_id: int, source_path: str | Path, key: Optional[str] = None
    ) -> Path:
        return self.root / f"preview_{_source_key(int(asset_id), Path(source_path), key)}.jpg"

    def ensure(
        self,
        asset_id: int,
        source_path: str | Path,
        *,
        key: Optional[str] = None,
    ) -> Optional[Path]:
        source = Path(source_path)
        target = self.path_for(asset_id, source, key)
        with self._lock:
            if target.exists() and target.stat().st_size > 0:
                try:
                    os.utime(target, None)
                except OSError:
                    pass
                return target
            if not source.exists():
                return None
            fd, temp_name = tempfile.mkstemp(prefix=".preview-", suffix=".part", dir=self.root)
            os.close(fd)
            temp = Path(temp_name)
            _chmod(temp, 0o600)
            try:
                if not convert_to_preview(source, temp):
                    return None
                os.replace(temp, target)
                _chmod(target, 0o600)
            finally:
                try:
                    if temp.exists():
                        temp.unlink()
                except OSError:
                    pass
            self.purge()
            return target

    @staticmethod
    def _iter_files(root: Path):
        """Yield every final cache file (recursively), skipping transient parts."""
        try:
            for path in root.rglob("*"):
                if not path.is_file():
                    continue
                if path.name.startswith("."):
                    continue
                yield path
        except OSError:
            return

    def purge(self) -> Dict[str, Any]:
        removed = 0
        freed = 0
        try:
            files = list(self._iter_files(self.root))
        except OSError:
            files = []
        total = sum(path.stat().st_size for path in files if path.exists())
        if total > self.cap_bytes:
            files.sort(key=lambda path: path.stat().st_mtime)
            for path in files:
                if total <= self.cap_bytes:
                    break
                try:
                    size = path.stat().st_size
                    path.unlink()
                    removed += 1
                    freed += size
                    total -= size
                except OSError:
                    continue
        return {"removed": removed, "freed_bytes": freed, "size_bytes": total}

    def stats(self) -> Dict[str, Any]:
        total = 0
        count = 0
        try:
            for path in self._iter_files(self.root):
                total += path.stat().st_size
                count += 1
        except OSError:
            pass
        return {
            "path": str(self.root),
            "exists": self.root.exists(),
            "size_bytes": total,
            "count": count,
            "cap_bytes": self.cap_bytes,
        }

    def clear(self) -> Dict[str, Any]:
        before = self.stats()
        removed = 0
        freed = 0
        with self._lock:
            try:
                entries = [p for p in self.root.rglob("*") if p.is_file()]
            except OSError:
                entries = []
            for path in entries:
                try:
                    size = path.stat().st_size
                    path.unlink()
                    removed += 1
                    freed += size
                except OSError:
                    continue
        return {"before": before, "removed": removed, "freed_bytes": freed}


def clear_all_caches() -> Dict[str, Any]:
    """Clear thumbs.db and the preview cache (used by ``dayvault cache-clear``)."""
    from dayvault.thumbs import ThumbStore, thumbs_path

    result: Dict[str, Any] = {}
    try:
        store = ThumbStore(thumbs_path())
        try:
            result["thumbs"] = store.clear()
        finally:
            store.close()
    except Exception as exc:
        result["thumbs"] = {"error": type(exc).__name__}
    cache = PreviewCache()
    result["previews"] = cache.clear()
    return result
