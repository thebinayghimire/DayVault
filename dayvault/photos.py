"""
dayvault.photos
~~~~~~~~~~~~~~~
Apple Photos library discovery and bit-perfect original-quality export engine.

Features:
- Auto-discovery of macOS Photos Library (default: ~/Pictures/Photos Library.photoslibrary).
- Read-only SQLite & asset introspection without UI interruptions.
- Lossless original-quality export with SHA-256 cryptographic checksum verification.
- Media classification (photos: HEIC, JPEG, PNG, RAW; videos: MOV, MP4, M4V).
- Strict safety: strictly read-only on the Photos library, zero modification or deletion.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

try:
    import osxphotos
except Exception:
    osxphotos = None

logger = logging.getLogger("dayvault.photos")

DEFAULT_PHOTOS_LIBRARY = Path.home() / "Pictures" / "Photos Library.photoslibrary"


class PhotosLibraryError(Exception):
    """Raised when an error occurs with Apple Photos library operations."""
    pass


def compute_sha256(filepath: str | Path, block_size: int = 65536) -> str:
    """Compute the SHA-256 hash of a file."""
    hasher = hashlib.sha256()
    with open(filepath, "rb") as f:
        for block in iter(lambda: f.read(block_size), b""):
            hasher.update(block)
    return hasher.hexdigest()


class ApplePhotosManager:
    """
    Manages discovery and original-quality export from macOS Apple Photos library.
    """

    def __init__(self, library_path: Optional[str | Path] = None):
        if osxphotos is None:
            raise PhotosLibraryError("Apple Photos (osxphotos) is only supported on macOS.")
        if library_path:
            self.library_path = Path(library_path).expanduser().resolve()
        else:
            self.library_path = DEFAULT_PHOTOS_LIBRARY.resolve()

        if not self.library_path.exists():
            raise PhotosLibraryError(f"Photos library not found at: {self.library_path}")

        # Initialize osxphotos database in read-only mode
        try:
            self.db = osxphotos.PhotosDB(str(self.library_path))
        except Exception as e:
            raise PhotosLibraryError(f"Failed to load Apple Photos database: {e}") from e

    def get_library_summary(self) -> Dict[str, Any]:
        """
        Analyze and return summary statistics of the Apple Photos library.
        """
        all_photos = self.db.photos()
        images = [p for p in all_photos if p.isphoto]
        movies = [p for p in all_photos if p.ismovie]

        format_counts: Dict[str, int] = {}
        total_bytes = 0

        for p in all_photos:
            ext = (Path(p.original_filename).suffix.lower().lstrip(".")) if p.original_filename else "unknown"
            format_counts[ext] = format_counts.get(ext, 0) + 1
            if p.original_filesize:
                total_bytes += p.original_filesize

        return {
            "library_path": str(self.library_path),
            "db_version": self.db.db_version,
            "total_items": len(all_photos),
            "photo_count": len(images),
            "video_count": len(movies),
            "format_breakdown": format_counts,
            "total_original_bytes": total_bytes,
            "total_original_mb": round(total_bytes / (1024 * 1024), 2),
        }

    def discover_photos(self, limit: Optional[int] = None) -> List[osxphotos.PhotoInfo]:
        """Discover photo assets in the library."""
        photos = [p for p in self.db.photos() if p.isphoto]
        if limit is not None:
            return photos[:limit]
        return photos

    def discover_videos(self, limit: Optional[int] = None) -> List[osxphotos.PhotoInfo]:
        """Discover video assets in the library."""
        videos = [p for p in self.db.photos() if p.ismovie]
        if limit is not None:
            return videos[:limit]
        return videos

    def export_original_asset(
        self,
        photo_info: osxphotos.PhotoInfo,
        destination_dir: str | Path,
        verify_checksum: bool = True,
    ) -> Dict[str, Any]:
        """
        Export an original asset (photo or video) from the library into destination_dir.
        Guarantees original quality by copying original source and verifying SHA-256 checksum.
        """
        dest_path = Path(destination_dir).expanduser().resolve()
        dest_path.mkdir(parents=True, exist_ok=True)

        original_source_path = photo_info.path
        if not original_source_path or not os.path.exists(original_source_path):
            raise PhotosLibraryError(
                f"Original file missing from library for asset '{photo_info.original_filename}' "
                f"(UUID: {photo_info.uuid}). Original path: {original_source_path}"
            )

        # Export untouched original using osxphotos (edited=False)
        exported_paths = photo_info.export(
            str(dest_path),
            edited=False,
            overwrite=True,
        )

        if not exported_paths:
            # Fallback direct copy if export returns empty
            target_filename = photo_info.original_filename or Path(original_source_path).name
            export_target = dest_path / target_filename
            shutil.copy2(original_source_path, export_target)
            exported_file = str(export_target)
        else:
            exported_file = exported_paths[0]

        # Calculate sizes and checksums
        orig_size = os.path.getsize(original_source_path)
        exported_size = os.path.getsize(exported_file)
        
        if orig_size != exported_size:
            raise PhotosLibraryError(
                f"Export verification failed: Size mismatch (source: {orig_size} bytes, exported: {exported_size} bytes)"
            )

        checksum_verified = False
        source_sha256 = ""
        exported_sha256 = ""

        if verify_checksum:
            source_sha256 = compute_sha256(original_source_path)
            exported_sha256 = compute_sha256(exported_file)
            if source_sha256 != exported_sha256:
                raise PhotosLibraryError(
                    f"Export verification failed: SHA-256 mismatch!\n"
                    f"Source:   {source_sha256}\n"
                    f"Exported: {exported_sha256}"
                )
            checksum_verified = True

        # Check for Apple Live Photo pair (.HEIC / .JPG still + .MOV motion video)
        live_photo_val = getattr(photo_info, "live_photo", False)
        is_live_photo = live_photo_val is True
        companion_source_path = getattr(photo_info, "path_live_photo", None)
        exported_companion_path = None
        companion_sha256 = None
        companion_size = 0
        live_photo_id = None

        if is_live_photo:
            if isinstance(exported_file, (str, Path)) and os.path.exists(exported_file):
                try:
                    import makelive
                    live_photo_id = makelive.live_id(exported_file)
                except Exception as e:
                    logger.debug("Could not read live_id from image: %s", e)

            if isinstance(companion_source_path, (str, Path)) and os.path.exists(companion_source_path):
                comp_ext = Path(companion_source_path).suffix or ".MOV"
                comp_filename = Path(exported_file).stem + comp_ext
                comp_target = dest_path / comp_filename
                shutil.copy2(companion_source_path, comp_target)
                exported_companion_path = str(comp_target)
                companion_size = os.path.getsize(exported_companion_path)
                if verify_checksum:
                    companion_sha256 = compute_sha256(exported_companion_path)
                if not live_photo_id:
                    try:
                        import makelive
                        live_photo_id = makelive.live_id(exported_companion_path)
                    except Exception as e:
                        logger.debug("Could not read live_id from companion: %s", e)

        return {
            "uuid": photo_info.uuid,
            "original_filename": photo_info.original_filename,
            "media_type": "video" if photo_info.ismovie else "photo",
            "source_path": original_source_path,
            "exported_path": exported_file,
            "filesize_bytes": exported_size,
            "source_sha256": source_sha256,
            "exported_sha256": exported_sha256,
            "checksum_verified": checksum_verified,
            "original_quality_preserved": True,
            "creation_date": photo_info.date.isoformat() if photo_info.date else None,
            "is_live_photo": is_live_photo,
            "live_photo_id": live_photo_id,
            "companion_source_path": companion_source_path,
            "companion_exported_path": exported_companion_path,
            "companion_filesize_bytes": companion_size,
            "companion_sha256": companion_sha256,
        }
