"""
dayvault.uploader
~~~~~~~~~~~~~~~~~
Controlled media upload engine for DayVault.

Supports two explicit upload modes:
- "preview" (default): Sends photos and videos using Telegram's default inline
  preview format (`force_document=False`, `supports_streaming=True` for video).
  For `.HEIC` images, converts a staging copy to high-quality `.JPG` via macOS
  `sips` because Telegram's photo preview API (`InputMediaUploadedPhoto`) does
  not accept raw `.HEIC`. Note: Telegram servers recompress photo previews and
  strip EXIF metadata.
  For `.MOV` / QuickTime videos, transcodes a staging copy to H.264/AAC `.MP4`
  via macOS AVFoundation so Telegram renders them as inline-playable videos
  (Telegram's player only streams H.264 MP4 container; raw MOV files appear as
  grey unplayable blobs in Saved Messages).
- "document": Sends the untouched original file with `force_document=True`,
  preserving 100% bit-for-bit integrity (SHA-256 identical) and full EXIF,
  displayed as a file attachment in Telegram.

Design constraints:
- Only ONE asset is unlocked for upload at a time.
- The global media upload guard remains active for all other assets.
- Explicit user confirmation is required before every upload.
- SHA-256 and dimension integrity inspection is performed pre- and post-upload.
- Results are recorded in the SQLite tracker database.
"""

import logging
import os
import subprocess
from pathlib import Path
from typing import Dict, Any, Optional, Tuple

from PIL import Image, ImageOps
from telethon.tl.types import (
    DocumentAttributeFilename,
    DocumentAttributeVideo,
    MessageMediaDocument,
    MessageMediaPhoto,
    PhotoSize,
    PhotoSizeProgressive,
)

from dayvault.client import DayVaultTelegramClient
from dayvault.photos import ApplePhotosManager, compute_sha256
from dayvault.tracker import UploadTracker

logger = logging.getLogger("dayvault.uploader")

STAGING_DIR = Path.home() / ".dayvault" / "staging"
VALID_UPLOAD_MODES = ("preview", "document")


def _format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.2f} MB"


def _get_image_dimensions(filepath: str | Path) -> Optional[Tuple[int, int]]:
    """Inspect image pixel dimensions via sips (supports HEIC, JPG, PNG)."""
    try:
        out = subprocess.run(
            ["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(filepath)],
            capture_output=True,
            text=True,
            check=True,
        )
        width = height = None
        for line in out.stdout.splitlines():
            line = line.strip()
            if line.startswith("pixelWidth:"):
                width = int(line.split(":", 1)[1].strip())
            elif line.startswith("pixelHeight:"):
                height = int(line.split(":", 1)[1].strip())
        if width and height:
            return (width, height)
    except Exception:
        pass

    try:
        with Image.open(filepath) as img:
            return img.size
    except Exception:
        return None


def _convert_mov_to_mp4(video_path: Path, dest_dir: Path) -> Path:
    """
    Transcode a QuickTime .MOV file to a streaming-compatible H.264/AAC .MP4
    using macOS AVFoundation (AVAssetExportSession).

    WHY this is needed:
      Telegram's inline player only auto-plays videos in an H.264/H.265 MP4
      container. Raw .MOV files (even with DocumentAttributeVideo +
      supports_streaming=True) appear as grey unplayable blobs in Telegram
      Saved Messages because the client does not recognise the QuickTime
      container for inline streaming.

    Uses AVAssetExportSession with AVAssetExportPresetHighestQuality, which is
    the same export path used by macOS "Export As…" — zero extra dependencies,
    full hardware acceleration, correct rotation matrix handling.

    Returns the .mp4 path (may be unchanged if already .mp4).
    """
    ext = video_path.suffix.lower()
    if ext == ".mp4":
        # Already MP4 — check if it's genuinely H.264/H.265 streamable.
        # Trust it and return as-is; Telegram handles MP4 natively.
        return video_path

    mp4_path = dest_dir / (video_path.stem + "_tg.mp4")
    if mp4_path.exists():
        logger.debug("Reusing cached MP4 transcode: %s", mp4_path)
        return mp4_path

    logger.info("Transcoding %s → %s via AVFoundation …", video_path.name, mp4_path.name)
    try:
        import AVFoundation
        import Foundation
        import objc

        url_in = Foundation.NSURL.fileURLWithPath_(str(video_path))
        asset = AVFoundation.AVURLAsset.URLAssetWithURL_options_(url_in, None)

        # Probe available export presets for this asset
        presets = AVFoundation.AVAssetExportSession.exportPresetsCompatibleWithAsset_(asset)
        # Prefer highest quality; fall back to medium
        preferred = [
            AVFoundation.AVAssetExportPresetHighestQuality,
            AVFoundation.AVAssetExportPreset1920x1080,
            AVFoundation.AVAssetExportPreset1280x720,
            AVFoundation.AVAssetExportPresetMediumQuality,
        ]
        chosen_preset = None
        for p in preferred:
            if p in presets:
                chosen_preset = p
                break
        if chosen_preset is None:
            raise RuntimeError("No compatible AVAssetExportPreset found for asset")

        session = AVFoundation.AVAssetExportSession.exportSessionWithAsset_presetName_(
            asset, chosen_preset
        )
        url_out = Foundation.NSURL.fileURLWithPath_(str(mp4_path))
        session.setOutputURL_(url_out)
        session.setOutputFileType_(AVFoundation.AVFileTypeMPEG4)
        session.setShouldOptimizeForNetworkUse_(True)  # moves moov atom to front → streamable

        # Run synchronously via semaphore
        import threading
        done_event = threading.Event()

        def _export_handler():
            done_event.set()

        session.exportAsynchronouslyWithCompletionHandler_(_export_handler)
        done_event.wait(timeout=600)  # 10 min max

        status = session.status()
        # AVAssetExportSessionStatus: 1=waiting,2=exporting,3=completed,4=failed,5=cancelled
        if status == 3:  # completed
            logger.info("AVFoundation transcode complete: %s", mp4_path.name)
            return mp4_path
        else:
            err = session.error()
            raise RuntimeError(f"AVFoundation export failed (status={status}): {err}")

    except Exception as exc:
        logger.error("MOV→MP4 transcode failed: %s", exc)
        # If transcoding fails, fall back to the original .MOV.
        # The video will upload but Telegram may not play it inline.
        if mp4_path.exists():
            mp4_path.unlink(missing_ok=True)
        logger.warning("Falling back to original .MOV (Telegram may not play inline)")
        return video_path


def _convert_heic_to_jpeg(heic_path: Path, dest_dir: Path) -> Path:
    """
    Convert a staged .HEIC image to a high-quality JPEG using macOS native `sips`
    so Telegram renders it as a standard inline photo preview.
    The original .HEIC file is never modified.
    """
    preview_name = f"{heic_path.stem}_preview.jpg"
    preview_path = dest_dir / preview_name
    subprocess.run(
        [
            "sips",
            "-s", "format", "jpeg",
            "-s", "formatOptions", "95",
            str(heic_path),
            "--out", str(preview_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    os.chmod(preview_path, 0o600)
    return preview_path


def _auto_orient_preview_image(image_path: Path) -> Path:
    """Ensure an image preview is oriented upright according to EXIF."""
    try:
        with Image.open(image_path) as img:
            exif = img.getexif()
            orient = exif.get(274) if exif else None
            is_mpo = (getattr(img, "format", None) == "MPO")
            if orient in (2, 3, 4, 5, 6, 7, 8) or is_mpo:
                transposed = ImageOps.exif_transpose(img)
                if transposed.mode not in ("RGB", "L"):
                    transposed = transposed.convert("RGB")
                transposed.save(image_path, format="JPEG", quality=95)
    except Exception as e:
        logger.debug("Could not auto-orient %s: %s", image_path.name, e)
    return image_path


def _prepare_photo_preview(image_path: Path, dest_dir: Path, *, require_jpeg: bool = False) -> Path:
    """
    Prepare an image for inline Telegram photo preview:
    1. Converts HEIC, DNG, TIFF, or RAW formats to JPEG via macOS `sips`.
    2. Inspects EXIF orientation and transposes rotated photos upright
       using `ImageOps.exif_transpose` so portrait photos are never sideways.
    3. Handles Apple MPO photos by normalizing them to standard upright JPEG.
    4. Returns the path to the prepared upright image (either a newly generated preview
       or the untouched original if already standard JPEG/PNG and already upright).
    """
    ext = image_path.suffix.lower()
    needs_sips = ext in (
        ".heic", ".heif", ".dng", ".tiff", ".tif", ".raw", ".arw", ".cr2", ".cr3"
    )
    working_path = image_path
    temp_sips: Optional[Path] = None
    preview_path = dest_dir / f"{image_path.stem}_preview.jpg"

    try:
        if ext in (".heic", ".heif"):
            temp_sips = preview_path
            working_path = _convert_heic_to_jpeg(image_path, dest_dir)
        elif needs_sips:
            sips_name = f"{image_path.stem}_sips.jpg"
            temp_sips = dest_dir / sips_name
            subprocess.run(
                [
                    "sips",
                    "-s", "format", "jpeg",
                    "-s", "formatOptions", "95",
                    str(image_path),
                    "--out", str(temp_sips),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            working_path = temp_sips

        # Inspect orientation and mode with Pillow
        try:
            with Image.open(working_path) as img:
                exif = img.getexif()
                orient = exif.get(274) if exif else None
                is_mpo = (getattr(img, "format", None) == "MPO")

                if require_jpeg or orient in (2, 3, 4, 5, 6, 7, 8) or is_mpo or temp_sips:
                    transposed = ImageOps.exif_transpose(img)
                    if transposed.mode not in ("RGB", "L"):
                        transposed = transposed.convert("RGB")
                    if require_jpeg:
                        transposed.thumbnail((2560, 2560))
                    transposed.save(preview_path, format="JPEG", quality=95)
                    try:
                        os.chmod(preview_path, 0o600)
                    except OSError:
                        pass

                    if temp_sips and temp_sips != preview_path and temp_sips.exists():
                        try:
                            temp_sips.unlink()
                        except OSError:
                            pass
                    return preview_path
        except Exception as e:
            if require_jpeg:
                raise
            logger.warning("Could not auto-orient photo %s with Pillow: %s", image_path.name, e)
            if temp_sips and temp_sips.exists():
                return temp_sips

        return image_path
    except Exception as e:
        if require_jpeg:
            preview_path.unlink(missing_ok=True)
            if temp_sips and temp_sips != preview_path:
                temp_sips.unlink(missing_ok=True)
            raise RuntimeError("Could not prepare this image as a Telegram photo preview.") from e
        logger.warning("Failed to prepare photo preview for %s: %s", image_path.name, e)
        return image_path


def get_video_display_dimensions_and_duration(filepath: Path | str) -> Tuple[int, int, int]:
    """
    Extract accurate display dimensions (width, height) and duration in seconds
    for a video file, correctly accounting for QuickTime/MP4 track rotation matrices.

    Apple iPhone cameras record 4K portrait videos (2160x3840) by storing raw sensor
    data horizontally (3840x2160) with a 90° or 270° transform matrix in the QuickTime
    'tkhd' atom. Standard tools like hachoir ignore this matrix, causing Telegram to
    stretch vertical videos into a horizontal 16:9 widescreen frame.

    This function extracts the true display width and height so Telegram renders the
    video with the correct vertical aspect ratio.
    """
    filepath = Path(filepath)
    w: Optional[int] = None
    h: Optional[int] = None
    duration: Optional[int] = None

    # Method 1: Native macOS AVFoundation via PyObjC (most accurate on macOS)
    try:
        import AVFoundation
        import Foundation

        url = Foundation.NSURL.fileURLWithPath_(str(filepath))
        asset = AVFoundation.AVURLAsset.URLAssetWithURL_options_(url, None)
        tracks = asset.tracksWithMediaType_(AVFoundation.AVMediaTypeVideo)
        if tracks:
            track = tracks[0]
            size = track.naturalSize()
            t = track.preferredTransform()
            raw_w = int(round(size.width))
            raw_h = int(round(size.height))
            # If rotated by 90 or 270 degrees (transform matrix components b and c are non-zero)
            if abs(t.b) > 0.5 and abs(t.c) > 0.5:
                w, h = raw_h, raw_w
            else:
                w, h = raw_w, raw_h

            dur = asset.duration()
            if dur.timescale:
                duration = int(round(dur.value / dur.timescale))
    except Exception:
        pass

    # Method 2: Pure Python QuickTime / MP4 'tkhd' atom parser
    if w is None or h is None:
        try:
            import struct
            with open(filepath, "rb") as f:
                data = f.read(1024 * 1024)
                idx = data.find(b"tkhd")
                if idx != -1 and len(data) >= idx + 84:
                    version = data[idx + 4]
                    offset = idx + 8
                    if version == 1:
                        offset += 8 + 8 + 4 + 4 + 8
                    else:
                        offset += 4 + 4 + 4 + 4 + 4
                    offset += 8 + 2 + 2 + 2 + 2
                    matrix = struct.unpack(">9i", data[offset:offset + 36])
                    offset += 36
                    w_raw, h_raw = struct.unpack(">2i", data[offset:offset + 8])
                    raw_w = w_raw >> 16
                    raw_h = h_raw >> 16
                    b = matrix[1] / 65536.0
                    c = matrix[3] / 65536.0
                    if abs(b) > 0.5 and abs(c) > 0.5:
                        w, h = raw_h, raw_w
                    else:
                        w, h = raw_w, raw_h
        except Exception:
            pass

    # Method 3: Fall back to Hachoir metadata if still unresolved
    if duration is None or w is None or h is None:
        try:
            from telethon.utils import _get_metadata
            m = _get_metadata(str(filepath))
            if m:
                if duration is None and m.has("duration"):
                    duration = int(m.get("duration").seconds)
                if w is None and m.has("width"):
                    w = int(m.get("width"))
                if h is None and m.has("height"):
                    h = int(m.get("height"))
        except Exception:
            pass

    return (w or 1920, h or 1080, max(1, duration or 1))


def generate_video_thumbnail(video_path: Path | str, dest_dir: Path | str) -> Optional[Path]:
    """
    Extract a high-quality video preview thumbnail (JPEG <= 320x320) using
    hardware-accelerated macOS AVFoundation and AppKit.

    Telegram MTProto requires video messages to include a JPEG thumbnail (<= 320x320,
    typically 10-50KB) via the `thumb` argument in `send_file`. Without this parameter,
    Telegram stores videos without thumbnails, causing clients to display them as
    unidentifiable grey cards or black frames instead of a recognizable video preview.

    This function extracts a frame at ~1.0s (or half duration for short clips to avoid
    black intro frames), applies the video's rotation matrix transform, bounds it to
    max 320x320 while strictly preserving the aspect ratio, and exports as JPEG.

    Returns the path to the generated thumbnail JPEG, or None if extraction fails.
    """
    video_path = Path(video_path)
    dest_dir = Path(dest_dir)
    if not video_path.exists():
        return None

    thumb_path = dest_dir / f"{video_path.stem}_thumb.jpg"
    if thumb_path.exists() and thumb_path.stat().st_size > 0:
        return thumb_path

    try:
        import AVFoundation
        import Foundation
        import CoreMedia
        import AppKit

        dest_dir.mkdir(parents=True, exist_ok=True)
        url = Foundation.NSURL.fileURLWithPath_(str(video_path))
        asset = AVFoundation.AVURLAsset.URLAssetWithURL_options_(url, None)

        tracks = asset.tracksWithMediaType_(AVFoundation.AVMediaTypeVideo)
        if not tracks:
            logger.warning("No video track found in %s for thumbnail generation", video_path.name)
            return None

        generator = AVFoundation.AVAssetImageGenerator.assetImageGeneratorWithAsset_(asset)
        # CRITICAL: Apply rotation matrix so portrait videos are upright thumbnails
        generator.setAppliesPreferredTrackTransform_(True)
        # Bounding box for Telegram thumbnail (maintains aspect ratio within 320x320)
        generator.setMaximumSize_(Foundation.NSSize(320, 320))

        # Sample at ~1.0s (or midpoint if shorter) to avoid initial black frames
        dur = asset.duration()
        duration_sec = dur.value / dur.timescale if dur.timescale else 0.0
        target_sec = min(1.0, max(0.1, duration_sec / 2.0)) if duration_sec > 0 else 0.0

        cg_image = None
        for sec in (target_sec, 0.0):
            try:
                time = CoreMedia.CMTimeMakeWithSeconds(sec, 600)
                cg_image, _ = generator.copyCGImageAtTime_actualTime_error_(time, None, None)
                if cg_image:
                    break
            except Exception:
                continue

        if not cg_image:
            logger.warning("Could not extract video frame from %s", video_path.name)
            return None

        bitmap = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(cg_image)
        props = {AppKit.NSImageCompressionFactor: Foundation.NSNumber.numberWithDouble_(0.7)}
        jpeg_data = bitmap.representationUsingType_properties_(AppKit.NSBitmapImageFileTypeJPEG, props)
        if not jpeg_data:
            return None

        jpeg_data.writeToFile_atomically_(str(thumb_path), True)
        try:
            os.chmod(thumb_path, 0o600)
        except OSError:
            pass

        if thumb_path.exists() and thumb_path.stat().st_size > 0:
            logger.info("Generated video thumbnail: %s (%d bytes)", thumb_path.name, thumb_path.stat().st_size)
            return thumb_path
        return None
    except Exception as exc:
        logger.warning("Failed to generate video thumbnail for %s: %s", video_path.name, exc)
        return None


def _extract_telegram_media_metadata(msg) -> Tuple[Optional[str], Optional[int], str]:
    """Extract (file_id, file_size, delivered_type) from a Telethon Message."""
    tg_file_id = None
    tg_file_size = None
    delivered_type = "unknown"

    if msg and msg.media:
        if isinstance(msg.media, MessageMediaPhoto) and msg.media.photo:
            delivered_type = "photo_preview"
            tg_file_id = str(msg.media.photo.id)
            for sz in reversed(msg.media.photo.sizes or []):
                if isinstance(sz, PhotoSize):
                    tg_file_size = sz.size
                    break
                elif isinstance(sz, PhotoSizeProgressive) and sz.sizes:
                    tg_file_size = sz.sizes[-1]
                    break
        elif isinstance(msg.media, MessageMediaDocument) and msg.media.document:
            tg_file_id = str(msg.media.document.id)
            tg_file_size = msg.media.document.size
            has_video_attr = any(
                isinstance(a, DocumentAttributeVideo)
                for a in (msg.media.document.attributes or [])
            )
            delivered_type = "video_preview" if has_video_attr else "document"

    return tg_file_id, tg_file_size, delivered_type


class UploadSession:
    """
    A controlled, single-asset upload session.
    """

    def __init__(
        self,
        photo_info,
        tracker: Optional[UploadTracker] = None,
        staging_dir: Optional[Path] = None,
        keep_temp: bool = True,
        upload_mode: str = "preview",
    ):
        if upload_mode not in VALID_UPLOAD_MODES:
            raise ValueError(f"upload_mode must be one of {VALID_UPLOAD_MODES}, got {upload_mode!r}")

        self.photo_info = photo_info
        self.tracker = tracker or UploadTracker()
        self.staging_dir = Path(staging_dir or STAGING_DIR).resolve()
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.staging_dir, 0o700)
        self.keep_temp = keep_temp
        self.upload_mode = upload_mode

        self.exported_path: Optional[str] = None
        self.preview_upload_path: Optional[str] = None
        self.converted_for_preview: bool = False
        self.source_sha256: Optional[str] = None
        self.export_result: Optional[Dict[str, Any]] = None
        self.telegram_message = None
        self.row_id: Optional[int] = None

    def export_original(self) -> Dict[str, Any]:
        """Export the original asset from Apple Photos to staging directory."""
        mgr = ApplePhotosManager()
        result = mgr.export_original_asset(
            self.photo_info,
            self.staging_dir,
            verify_checksum=True,
        )
        self.exported_path = result["exported_path"]
        self.source_sha256 = result["source_sha256"]
        self.export_result = result
        return result

    def _prepare_upload_target(self) -> Tuple[str, bool]:
        """
        Determine the actual file path to upload based on upload_mode.
        Returns (path_to_upload, was_converted_for_preview).
        """
        if not self.exported_path or not os.path.exists(self.exported_path):
            raise FileNotFoundError(f"Exported file not found: {self.exported_path}")

        if self.upload_mode == "document":
            self.preview_upload_path = self.exported_path
            self.converted_for_preview = False
            return self.exported_path, False

        # Preview mode
        exported = Path(self.exported_path)
        ext = exported.suffix.lower()
        is_video = bool(self.photo_info.ismovie)

        if not is_video:
            preview_jpg = _prepare_photo_preview(exported, self.staging_dir)
            if preview_jpg != exported:
                self.preview_upload_path = str(preview_jpg)
                self.converted_for_preview = True
                return str(preview_jpg), True
        else:
            # Transcode MOV → MP4 so Telegram plays it inline.
            # Telegram's player only streams H.264/H.265 inside an MPEG-4
            # container; raw QuickTime .MOV files appear as grey unplayable
            # blobs even with DocumentAttributeVideo + supports_streaming=True.
            mp4_path = _convert_mov_to_mp4(exported, self.staging_dir)
            if mp4_path != exported:
                self.preview_upload_path = str(mp4_path)
                self.converted_for_preview = True
                return str(mp4_path), True

        self.preview_upload_path = self.exported_path
        self.converted_for_preview = False
        return self.exported_path, False

    def dry_run_preview(self) -> Dict[str, Any]:
        """
        Generate a dry-run upload preview showing exactly what would be sent.
        No network calls are made.
        """
        if not self.export_result:
            self.export_original()

        ext = Path(self.photo_info.original_filename).suffix.upper().lstrip(".")
        is_video = bool(self.photo_info.ismovie)
        orig_dims = _get_image_dimensions(self.exported_path) if not is_video else None

        if self.upload_mode == "preview":
            upload_target, converted = self._prepare_upload_target()
            if is_video:
                orig_ext = Path(self.photo_info.original_filename).suffix.lower()
                if converted and orig_ext != ".mp4":
                    method = "send_file(force_document=False, supports_streaming=True)  # MOV→MP4 transcode via AVFoundation"
                    recompression = "YES — QuickTime .MOV transcoded to H.264/AAC .MP4 for Telegram inline playback"
                else:
                    method = "send_file(force_document=False, supports_streaming=True)  # inline playable video preview"
                    recompression = "Minimal — MP4 container passed through; Telegram streams natively"
            elif converted:
                method = "send_file(force_document=False) via JPEG preview conversion  # inline photo preview"
                recompression = "YES — HEIC converted to JPEG + Telegram server recompresses photo previews & strips EXIF"
            else:
                method = "send_file(force_document=False)  # inline photo preview"
                recompression = "YES — Telegram server recompresses photo previews (<=2560px) & strips EXIF"
        else:
            upload_target = self.exported_path
            converted = False
            method = "send_file(force_document=True)  # preserves original bytes"
            recompression = "NONE (force_document bypasses Telegram image compression)"

        preview = {
            "action": "DRY-RUN PREVIEW (no data transmitted)",
            "upload_mode": self.upload_mode,
            "uuid": self.photo_info.uuid,
            "original_filename": self.photo_info.original_filename,
            "media_type": "video" if is_video else "photo",
            "format": ext,
            "original_dimensions": f"{orig_dims[0]}x{orig_dims[1]}" if orig_dims else "N/A",
            "capture_date": self.photo_info.date.isoformat() if self.photo_info.date else "N/A",
            "filesize_bytes": self.export_result["filesize_bytes"],
            "filesize_human": _format_size(self.export_result["filesize_bytes"]),
            "source_sha256": self.source_sha256,
            "exported_staging_path": self.exported_path,
            "upload_file_path": upload_target,
            "converted_heic_to_jpeg": converted and not is_video,
            "converted_mov_to_mp4": converted and is_video,
            "destination": "Telegram Saved Messages ('me')",
            "upload_method": method,
            "recompression_risk": recompression,
            "automatic_scheduling": "DISABLED",
            "automatic_deletion": "DISABLED",
        }
        return preview

    def record_pending(self) -> int:
        """Record the pending upload in SQLite tracker before transmission."""
        if not self.exported_path or not os.path.exists(self.exported_path):
            raise FileNotFoundError(f"Exported file not found: {self.exported_path}")
        is_video = bool(self.photo_info.ismovie)
        ext = Path(self.photo_info.original_filename).suffix.upper().lstrip(".")

        exp = getattr(self, "export_result", {}) if isinstance(getattr(self, "export_result", {}), dict) else {}
        is_live = bool(exp.get("is_live_photo", False))
        comp_path = exp.get("companion_exported_path") if is_live else None
        comp_name = Path(comp_path).name if comp_path else None
        comp_size = exp.get("companion_filesize_bytes") if is_live else None
        comp_sha = exp.get("companion_sha256") if is_live else None
        live_id = exp.get("live_photo_id") if is_live else None

        self.row_id = self.tracker.record_upload(
            uuid=self.photo_info.uuid,
            original_filename=self.photo_info.original_filename,
            media_type="video" if is_video else "photo",
            format=ext,
            capture_date=self.photo_info.date.isoformat() if self.photo_info.date else None,
            original_filesize=os.path.getsize(self.exported_path),
            source_sha256=self.source_sha256,
            exported_path=self.exported_path,
            upload_mode=self.upload_mode,
            status="pending",
            is_live_photo=is_live,
            live_photo_id=live_id,
            companion_filename=comp_name,
            companion_filesize=comp_size,
            companion_sha256=comp_sha,
        )
        # Gallery bookkeeping is strictly best-effort: a missing metadata field
        # or thumbnail must never block the upload or its staging cleanup.
        try:
            from dayvault.metadata import extract_and_store

            extract_and_store(
                self.tracker,
                self.row_id,
                self.exported_path,
                photo_info=self.photo_info,
            )
        except Exception:
            pass
        return self.row_id

    def record_delivery(self, msg, converted: bool) -> Dict[str, Any]:
        """Store Telegram delivery metadata from an already-sent Message."""
        self.telegram_message = msg
        tg_file_id, tg_file_size, delivered_type = _extract_telegram_media_metadata(msg)
        self.tracker.update_telegram_delivery(
            row_id=self.row_id,
            telegram_message_id=msg.id,
            telegram_file_id=tg_file_id,
            telegram_file_size=tg_file_size,
        )
        return {
            "telegram_message_id": msg.id,
            "telegram_file_id": tg_file_id,
            "telegram_file_size": tg_file_size,
            "grouped_id": getattr(msg, "grouped_id", None),
            "delivered_type": delivered_type,
            "converted_for_preview": converted,
            "delivered": True,
        }

    async def upload_to_telegram(
        self,
        client: DayVaultTelegramClient,
        caption: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Upload the staged asset to Telegram Saved Messages according to upload_mode.
        """
        if not self.exported_path or not os.path.exists(self.exported_path):
            raise FileNotFoundError(f"Exported file not found: {self.exported_path}")

        upload_target, converted = self._prepare_upload_target()
        is_video = bool(self.photo_info.ismovie)

        if not caption:
            date_str = self.photo_info.date.strftime("%Y-%m-%d %H:%M") if self.photo_info.date else "N/A"
            caption = (
                f"📸 DayVault ({self.upload_mode})\n"
                f"File: {self.photo_info.original_filename}\n"
                f"Date: {date_str}\n"
                f"Orig Size: {_format_size(os.path.getsize(self.exported_path))}\n"
                f"Orig SHA-256: {self.source_sha256[:16]}..."
            )

        self.record_pending()

        if self.upload_mode == "document":
            msg = await client.client.send_file(
                "me",
                upload_target,
                caption=caption,
                force_document=True,
                attributes=[DocumentAttributeFilename(self.photo_info.original_filename)],
            )
        else:
            attributes = None
            thumb_path = None
            if is_video:
                w, h, duration = get_video_display_dimensions_and_duration(upload_target)
                attributes = [
                    DocumentAttributeVideo(
                        duration=duration,
                        w=w,
                        h=h,
                        supports_streaming=True,
                    )
                ]
                thumb_path = generate_video_thumbnail(upload_target, self.staging_dir)

            try:
                msg = await client.client.send_file(
                    "me",
                    upload_target,
                    caption=caption,
                    force_document=False,
                    supports_streaming=is_video,
                    attributes=attributes,
                    thumb=str(thumb_path) if thumb_path else None,
                )
            finally:
                if thumb_path and thumb_path.exists():
                    try:
                        thumb_path.unlink()
                    except OSError:
                        pass

        delivery_info = self.record_delivery(msg, converted)

        # Upload Live Photo companion video if present
        exp = getattr(self, "export_result", {}) if isinstance(getattr(self, "export_result", {}), dict) else {}
        is_live = bool(exp.get("is_live_photo", False))
        comp_path = exp.get("companion_exported_path")
        if is_live and comp_path and os.path.exists(comp_path):
            comp_name = Path(comp_path).name
            live_id = exp.get("live_photo_id")
            comp_upload_target = comp_path
            comp_converted = False
            comp_thumb = None

            if self.upload_mode == "preview":
                mp4_path = _convert_mov_to_mp4(Path(comp_path), self.staging_dir)
                if mp4_path != Path(comp_path):
                    comp_upload_target = str(mp4_path)
                    comp_converted = True
                w, h, duration = get_video_display_dimensions_and_duration(comp_upload_target)
                comp_attr = [
                    DocumentAttributeVideo(duration=duration, w=w, h=h, supports_streaming=True)
                ]
                comp_thumb = generate_video_thumbnail(comp_upload_target, self.staging_dir)
                try:
                    comp_msg = await client.client.send_file(
                        "me",
                        comp_upload_target,
                        caption=f"🎬 Live Photo Motion Video\nOriginal: {comp_name}\nID: {live_id or 'N/A'}",
                        force_document=False,
                        supports_streaming=True,
                        attributes=comp_attr,
                        thumb=str(comp_thumb) if comp_thumb else None,
                    )
                finally:
                    if comp_thumb and comp_thumb.exists():
                        try:
                            comp_thumb.unlink()
                        except OSError:
                            pass
                    if comp_converted and Path(comp_upload_target).exists() and Path(comp_upload_target) != Path(comp_path):
                        try:
                            Path(comp_upload_target).unlink()
                        except OSError:
                            pass
            else:
                comp_msg = await client.client.send_file(
                    "me",
                    comp_upload_target,
                    caption=f"🎬 Live Photo Motion Video: {comp_name}",
                    force_document=True,
                    attributes=[DocumentAttributeFilename(comp_name)],
                )

            comp_file_id, comp_file_size, _ = _extract_telegram_media_metadata(comp_msg)
            self.tracker.update_live_photo_delivery(
                row_id=self.row_id,
                telegram_message_id=msg.id,
                companion_telegram_message_id=comp_msg.id,
                telegram_file_id=delivery_info.get("telegram_file_id"),
                telegram_file_size=delivery_info.get("telegram_file_size"),
                companion_telegram_file_id=comp_file_id,
            )
            delivery_info["companion_telegram_message_id"] = comp_msg.id
            delivery_info["companion_telegram_file_id"] = comp_file_id

        return delivery_info

    async def verify_integrity(
        self,
        client: DayVaultTelegramClient,
    ) -> Dict[str, Any]:
        """
        Download the uploaded file back from Telegram and compare integrity,
        file size, and dimensions against the original.
        """
        if not self.telegram_message:
            raise RuntimeError("No Telegram message to verify. Upload first.")

        download_dir = self.staging_dir / "verification"
        download_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(download_dir, 0o700)

        is_photo_preview = isinstance(self.telegram_message.media, MessageMediaPhoto)
        dl_ext = ".jpg" if is_photo_preview else Path(self.photo_info.original_filename).suffix
        download_path = download_dir / f"verify_{Path(self.photo_info.original_filename).stem}{dl_ext}"

        downloaded = await client.client.download_media(
            self.telegram_message,
            file=str(download_path),
        )

        if not downloaded or not os.path.exists(downloaded):
            raise RuntimeError(f"Failed to download media from Telegram message {self.telegram_message.id}")

        downloaded_sha256 = compute_sha256(downloaded)
        downloaded_size = os.path.getsize(downloaded)
        orig_size = os.path.getsize(self.exported_path)

        orig_dims = _get_image_dimensions(self.exported_path) if not self.photo_info.ismovie else None
        dl_dims = _get_image_dimensions(downloaded) if not self.photo_info.ismovie else None

        integrity_match = (downloaded_sha256 == self.source_sha256)
        size_match = (downloaded_size == orig_size)
        recompression_detected = not integrity_match

        if integrity_match:
            notes = "Bit-perfect integrity verified. Zero recompression."
            status = "verified"
        elif self.upload_mode == "preview":
            size_delta_pct = ((downloaded_size - orig_size) / orig_size * 100) if orig_size else 0
            notes = (
                f"Preview mode delivered as inline media. Telegram server recompressed "
                f"({orig_size} -> {downloaded_size} bytes, {size_delta_pct:+.1f}%), "
                f"dims {orig_dims} -> {dl_dims}."
            )
            status = "verified_preview"
        else:
            notes = (
                f"INTEGRITY MISMATCH! Source SHA-256: {self.source_sha256}, "
                f"Downloaded SHA-256: {downloaded_sha256}"
            )
            status = "failed"

        self.tracker.update_verification(
            row_id=self.row_id,
            downloaded_sha256=downloaded_sha256,
            integrity_match=integrity_match,
            recompression_detected=recompression_detected,
            notes=notes,
            status=status,
        )

        if os.path.exists(downloaded):
            os.remove(downloaded)

        return {
            "upload_mode": self.upload_mode,
            "delivered_as_photo_preview": is_photo_preview,
            "source_sha256": self.source_sha256,
            "downloaded_sha256": downloaded_sha256,
            "source_filesize": orig_size,
            "downloaded_filesize": downloaded_size,
            "source_dimensions": orig_dims,
            "downloaded_dimensions": dl_dims,
            "integrity_match": integrity_match,
            "size_match": size_match,
            "recompression_detected": recompression_detected,
            "verification_notes": notes,
            "status": status,
        }

    def get_tracker_record(self) -> Optional[Dict[str, Any]]:
        """Retrieve the full SQLite record for this upload session."""
        if self.row_id:
            return self.tracker.get_upload(self.row_id)
        return None


class BatchUploadSession:
    """
    Controlled grouped-album upload session for uploading multiple assets (up to 10)
    together in Telegram's default inline preview gallery format.
    """

    MAX_ALBUM_SIZE = 10

    def __init__(
        self,
        photo_infos: list,
        tracker: Optional[UploadTracker] = None,
        staging_dir: Optional[Path] = None,
        keep_temp: bool = True,
        upload_mode: str = "preview",
    ):
        if not photo_infos:
            raise ValueError("BatchUploadSession requires at least one asset.")
        if len(photo_infos) > self.MAX_ALBUM_SIZE:
            raise ValueError(
                f"Telegram grouped albums support at most {self.MAX_ALBUM_SIZE} items per batch; "
                f"got {len(photo_infos)}."
            )
        self.tracker = tracker or UploadTracker()
        self.upload_mode = upload_mode
        self.keep_temp = keep_temp
        self.sessions = [
            UploadSession(
                photo_info=p,
                tracker=self.tracker,
                staging_dir=staging_dir,
                keep_temp=keep_temp,
                upload_mode=upload_mode,
            )
            for p in photo_infos
        ]

    def prepare_all(self) -> list[Dict[str, Any]]:
        """Export originals and prepare preview upload targets for every asset in the batch."""
        previews = []
        for s in self.sessions:
            previews.append(s.dry_run_preview())
        return previews

    async def upload_album(
        self,
        client: DayVaultTelegramClient,
        album_caption: Optional[str] = None,
    ) -> list[Dict[str, Any]]:
        """
        Upload all prepared items at once as a single Telegram grouped media album.
        """
        targets = []
        converted_flags = []
        for s in self.sessions:
            if not s.exported_path or not os.path.exists(s.exported_path):
                s.export_original()
            target, converted = s._prepare_upload_target()
            s.record_pending()
            targets.append(target)
            converted_flags.append(converted)

        if album_caption is None:
            names = ", ".join(s.photo_info.original_filename for s in self.sessions)
            album_caption = f"📸 DayVault Album ({len(self.sessions)} items, {self.upload_mode})\n{names}"

        # Put album caption on the first item only so Telegram displays it neatly under the album grid
        captions = [album_caption] + [""] * (len(targets) - 1)

        messages = await client.client.send_file(
            "me",
            targets,
            caption=captions,
            force_document=(self.upload_mode == "document"),
        )
        if not isinstance(messages, list):
            messages = [messages]

        if len(messages) != len(self.sessions):
            raise RuntimeError(
                f"Expected {len(self.sessions)} delivered album messages, got {len(messages)}."
            )

        deliveries = []
        for s, msg, conv in zip(self.sessions, messages, converted_flags):
            deliveries.append(s.record_delivery(msg, conv))
        return deliveries

    async def verify_all(self, client: DayVaultTelegramClient) -> list[Dict[str, Any]]:
        """Inspect and verify all delivered album messages against their sources."""
        verifications = []
        for s in self.sessions:
            verifications.append(await s.verify_integrity(client))
        return verifications

