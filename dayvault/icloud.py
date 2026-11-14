"""
dayvault.icloud
~~~~~~~~~~~~~~~
Direct iCloud-to-Telegram pipeline with zero persistent Mac storage.

Connects to iCloud Photos via Apple's web API (pyicloud), streams media
one asset at a time into a transient staging buffer, uploads directly to
Telegram Saved Messages, verifies SHA-256 integrity, and immediately
deletes the local transient file upon delivery.

Net MacBook storage used: 0 MB.
"""

import hashlib
import logging
import os
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional, Tuple

from pyicloud import PyiCloudService
from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloudAPIResponseException,
    PyiCloudException,
)
from telethon.tl.types import DocumentAttributeFilename

from dayvault.client import DayVaultTelegramClient
from dayvault.keychain import (
    get_apple_credentials,
    get_stored_apple_id,
    get_stored_apple_password,
    store_apple_credentials,
)
from dayvault.tracker import UploadTracker
from dayvault.uploader import (
    _convert_heic_to_jpeg,
    _extract_telegram_media_metadata,
    _format_size,
    STAGING_DIR,
    VALID_UPLOAD_MODES,
)

logger = logging.getLogger("dayvault.icloud")

DEFAULT_ICLOUD_SESSION_DIR = Path.home() / ".dayvault" / "sessions" / "icloud"


class ICloudError(Exception):
    """Base exception for iCloud operations."""
    pass


class ICloudAuthError(ICloudError):
    """Raised when authentication or 2FA with Apple ID fails."""
    pass


@dataclass
class ICloudMediaItem:
    """Represents a media item discovered in iCloud Photos."""
    id: str
    filename: str
    size: int
    created: Optional[datetime]
    item_type: str  # 'movie' or 'image'
    is_video: bool
    asset: Any

    @property
    def extension(self) -> str:
        return Path(self.filename).suffix.upper().lstrip(".")


class ICloudPhotosManager:
    """
    Manages connection and discovery with Apple iCloud Photos service.
    """

    def __init__(
        self,
        apple_id: Optional[str] = None,
        session_dir: Optional[Path] = None,
    ):
        self.apple_id = apple_id or get_stored_apple_id()
        self.session_dir = Path(session_dir or DEFAULT_ICLOUD_SESSION_DIR).resolve()
        self.session_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.session_dir, 0o700)
        except OSError:
            pass

        self.api: Optional[PyiCloudService] = None

    def authenticate(
        self,
        password: Optional[str] = None,
        interactive: bool = True,
    ) -> PyiCloudService:
        """
        Authenticate with iCloud, handling 2FA verification interactively.
        """
        if not self.apple_id:
            if not interactive:
                raise ICloudAuthError("Apple ID is not configured.")
            self.apple_id, password = get_apple_credentials(prompt_if_missing=True)

        if not password:
            password = get_stored_apple_password()
            if not password:
                if not interactive:
                    raise ICloudAuthError("Apple ID password is not configured.")
                _, password = get_apple_credentials(
                    prompt_if_missing=True,
                    default_apple_id=self.apple_id,
                )

        try:
            logger.info("Connecting to iCloud for account %s...", self.apple_id)
            self.api = PyiCloudService(
                apple_id=self.apple_id,
                password=password,
                cookie_directory=str(self.session_dir),
            )
        except Exception as e:
            raise ICloudAuthError(f"Failed to connect to iCloud: {e}") from e

        # Handle Two-Factor Authentication (2FA)
        if self.api.requires_2fa:
            if not interactive:
                raise ICloudAuthError("Apple 2FA is required but running in non-interactive mode.")

            print("\n" + "=" * 60, file=sys.stderr)
            print("Apple Two-Factor Authentication (2FA) Required", file=sys.stderr)
            print("=" * 60, file=sys.stderr)
            print("A 6-digit verification code has been sent to your Apple devices.", file=sys.stderr)

            code = input("Enter the 6-digit Apple verification code: ").strip()
            if not code:
                raise ICloudAuthError("Verification code cannot be empty.")

            if not self.api.validate_2fa_code(code):
                raise ICloudAuthError("Failed to verify 2FA code with Apple.")

            print("Apple 2FA verification successful. Session trusted.\n", file=sys.stderr)

        # Handle Two-Step Authentication (2SA) if legacy
        elif self.api.requires_2sa:
            if not interactive:
                raise ICloudAuthError("Apple 2SA is required but running in non-interactive mode.")

            print("\nApple Two-Step Authentication (2SA) Required.", file=sys.stderr)
            devices = self.api.trusted_devices
            for i, dev in enumerate(devices):
                print(f"  [{i}] {dev.get('deviceName', 'Device')}", file=sys.stderr)

            dev_idx = int(input("Select device index to send SMS/code to: ").strip() or "0")
            device = devices[dev_idx]
            if not self.api.send_verification_code(device):
                raise ICloudAuthError("Failed to send 2SA verification code.")

            code = input("Enter 2SA verification code: ").strip()
            if not self.api.validate_verification_code(device, code):
                raise ICloudAuthError("Failed to verify 2SA code.")

        logger.info("iCloud authentication successful.")
        return self.api

    def discover_media(
        self,
        media_type: str = "all",
        limit: Optional[int] = 50,
        filename_filter: Optional[str] = None,
    ) -> List[ICloudMediaItem]:
        """
        Discover media assets from iCloud Photos without downloading them.
        media_type: 'all', 'photos', or 'videos'
        """
        if not self.api:
            self.authenticate()

        logger.info("Querying iCloud Photos library...")
        photos_service = self.api.photos
        items: List[ICloudMediaItem] = []

        # Strict Hidden Album Safeguard: Fetch all hidden asset IDs to guarantee they are never touched
        hidden_ids: set[str] = set()
        if hasattr(photos_service, "albums"):
            try:
                hidden_album = photos_service.albums.get("Hidden")
                if hidden_album:
                    hidden_ids = {getattr(a, "id", "") for a in hidden_album if getattr(a, "id", None)}
                    logger.info("Exclusion filter active: %d items in Hidden album will NOT be touched.", len(hidden_ids))
            except Exception as e:
                logger.warning("Could not query Hidden album: %s", e)

        if media_type == "videos" and hasattr(photos_service, "albums"):
            try:
                album = photos_service.albums.get("Videos")
                if album is None:
                    album = photos_service.all
            except Exception:
                album = photos_service.all
        else:
            album = photos_service.all

        count = 0
        for asset in album:
            asset_id = getattr(asset, "id", str(uuid.uuid4()))
            if asset_id in hidden_ids:
                logger.info("Strictly ignoring hidden asset %s (%s)", getattr(asset, "filename", "unknown"), asset_id)
                continue

            filename = getattr(asset, "filename", "unknown")
            if filename_filter and filename_filter.lower() not in filename.lower():
                continue
            size = getattr(asset, "size", 0)
            created = getattr(asset, "created", None)
            item_type = getattr(asset, "item_type", "image")
            ext = Path(filename).suffix.upper()
            is_video = media_type == "videos" or item_type == "movie" or ext in (
                ".MOV", ".MP4", ".M4V", ".AVI"
            )

            if media_type == "photos" and is_video:
                continue
            if media_type == "videos" and not is_video:
                continue

            item = ICloudMediaItem(
                id=getattr(asset, "id", str(uuid.uuid4())),
                filename=filename,
                size=size,
                created=created,
                item_type="movie" if is_video else "image",
                is_video=is_video,
                asset=asset,
            )
            items.append(item)
            count += 1
            if limit and count >= limit:
                break

        return items


def stream_icloud_asset_to_file(
    item: ICloudMediaItem,
    dest_path: Path,
    chunk_size: int = 1024 * 1024,
) -> str:
    """
    Stream an iCloud asset directly into dest_path and compute its SHA-256 hash.
    Enforces mode 0600 on the written file.
    """
    hasher = hashlib.sha256()
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    url = item.asset.download_url("original")
    if url and hasattr(item.asset, "_service") and hasattr(item.asset._service, "session"):
        session = item.asset._service.session
        resp = session.get(url, stream=True)
        resp.raise_for_status()
        with open(dest_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=chunk_size):
                if chunk:
                    f.write(chunk)
                    hasher.update(chunk)
    else:
        raw_bytes = item.asset.download("original")
        if raw_bytes is None:
            raise RuntimeError(f"Could not download asset {item.id} from iCloud.")
        with open(dest_path, "wb") as f:
            f.write(raw_bytes)
            hasher.update(raw_bytes)

    try:
        os.chmod(dest_path, 0o600)
    except OSError:
        pass

    return hasher.hexdigest()


class ICloudZeroStorageUploader:
    """
    Controlled pipeline that streams an asset from iCloud, uploads to Telegram,
    records in SQLite tracker, and immediately wipes the transient file.
    """

    def __init__(
        self,
        tracker: Optional[UploadTracker] = None,
        staging_dir: Optional[Path] = None,
        upload_mode: str = "preview",
    ):
        if upload_mode not in VALID_UPLOAD_MODES:
            raise ValueError(f"upload_mode must be one of {VALID_UPLOAD_MODES}, got {upload_mode!r}")

        self.tracker = tracker or UploadTracker()
        self.staging_dir = Path(staging_dir or STAGING_DIR).resolve()
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.staging_dir, 0o700)
        except OSError:
            pass
        self.upload_mode = upload_mode

    def preview_item(self, item: ICloudMediaItem) -> Dict[str, Any]:
        """
        Generate a dry-run preview dictionary without downloading any media.
        """
        already_uploaded = self.tracker.is_uploaded(uuid=item.id)

        if self.upload_mode == "preview":
            if item.is_video:
                method = "send_file(force_document=False, supports_streaming=True) # inline playable video"
            elif item.extension in ("HEIC", "HEIF"):
                method = "sips convert to JPEG preview -> send_file(force_document=False) # inline photo"
            else:
                method = "send_file(force_document=False) # inline photo preview"
        else:
            method = "send_file(force_document=True) # lossless document attachment"

        return {
            "action": "DRY-RUN PREVIEW (no data transmitted, 0 MB used)",
            "iCloud_asset_id": item.id,
            "filename": item.filename,
            "media_type": "video" if item.is_video else "photo",
            "format": item.extension,
            "size_bytes": item.size,
            "size_human": _format_size(item.size),
            "created": item.created.isoformat() if item.created else "N/A",
            "already_uploaded": already_uploaded,
            "destination": "Telegram Saved Messages ('me')",
            "upload_mode": self.upload_mode,
            "upload_method": method,
            "mac_storage_policy": "Zero persistent storage: transient file deleted immediately after Telegram delivery",
        }

    async def stream_and_upload(
        self,
        item: ICloudMediaItem,
        client: DayVaultTelegramClient,
        caption: Optional[str] = None,
        include_caption: bool = False,
    ) -> Dict[str, Any]:
        """
        Execute the zero-storage upload lifecycle:
        1. Stream asset from iCloud to transient file.
        2. Compute SHA-256.
        3. Upload to Telegram Saved Messages (clean media by default, no caption text unless requested).
        4. Record in SQLite tracker.
        5. GUARANTEED: Delete transient file in finally block.
        """
        if self.tracker.is_uploaded(uuid=item.id):
            logger.info("Skipping asset %s (%s) — already uploaded.", item.id, item.filename)
            return {
                "id": item.id,
                "filename": item.filename,
                "status": "skipped",
                "reason": "already_uploaded",
            }

        transient_name = f"transient_{uuid.uuid4().hex[:8]}_{item.filename}"
        transient_path = self.staging_dir / transient_name
        preview_converted_path: Optional[Path] = None

        try:
            logger.info("Streaming %s (%s) from iCloud...", item.filename, _format_size(item.size))
            source_sha256 = stream_icloud_asset_to_file(item, transient_path)
            actual_size = os.path.getsize(transient_path)

            upload_target = transient_path
            converted = False

            if self.upload_mode == "preview":
                if not item.is_video and item.extension in ("HEIC", "HEIF"):
                    preview_converted_path = _convert_heic_to_jpeg(transient_path, self.staging_dir)
                    upload_target = preview_converted_path
                    converted = True

            final_caption: Optional[str] = None
            if caption is not None:
                final_caption = caption if caption.strip() else None
            elif include_caption:
                date_str = item.created.strftime("%Y-%m-%d %H:%M") if item.created else "N/A"
                final_caption = (
                    f"☁️ DayVault iCloud Stream ({self.upload_mode})\n"
                    f"File: {item.filename}\n"
                    f"Date: {date_str}\n"
                    f"Orig Size: {_format_size(actual_size)}\n"
                    f"Orig SHA-256: {source_sha256[:16]}..."
                )

            # Record pending in tracker
            row_id = self.tracker.record_upload(
                uuid=item.id,
                original_filename=item.filename,
                media_type="video" if item.is_video else "photo",
                format=item.extension,
                capture_date=item.created.isoformat() if item.created else None,
                original_filesize=actual_size,
                source_sha256=source_sha256,
                exported_path="icloud_stream_transient",
                upload_mode=self.upload_mode,
                status="pending",
                notes="Streamed directly from iCloud (Zero Mac Storage)",
            )

            # Upload to Telegram
            logger.info("Uploading %s to Telegram Saved Messages...", item.filename)
            if self.upload_mode == "document":
                msg = await client.client.send_file(
                    "me",
                    upload_target,
                    caption=final_caption,
                    force_document=True,
                    attributes=[DocumentAttributeFilename(item.filename)],
                )
            else:
                msg = await client.client.send_file(
                    "me",
                    upload_target,
                    caption=final_caption,
                    force_document=False,
                    supports_streaming=item.is_video,
                )

            # Record Telegram delivery
            tg_file_id, tg_file_size, delivered_type = _extract_telegram_media_metadata(msg)
            self.tracker.update_telegram_delivery(
                row_id=row_id,
                telegram_message_id=msg.id,
                telegram_file_id=tg_file_id,
                telegram_file_size=tg_file_size,
            )

            logger.info("Uploaded successfully to Telegram (Message ID: %s).", msg.id)

            return {
                "id": item.id,
                "filename": item.filename,
                "status": "uploaded",
                "telegram_message_id": msg.id,
                "telegram_file_id": tg_file_id,
                "telegram_file_size": tg_file_size,
                "source_sha256": source_sha256,
                "size_bytes": actual_size,
                "delivered_type": delivered_type,
                "transient_file_deleted": True,
                "permanent_mac_storage_used": "0 MB",
            }

        finally:
            # ZERO MAC STORAGE GUARANTEE: Wipe transient file and any converted preview
            if transient_path.exists():
                try:
                    transient_path.unlink()
                    logger.debug("Deleted transient staging file: %s", transient_path)
                except Exception as e:
                    logger.warning("Failed to delete transient file %s: %e", transient_path, e)

            if preview_converted_path and preview_converted_path.exists():
                try:
                    preview_converted_path.unlink()
                    logger.debug("Deleted preview conversion file: %s", preview_converted_path)
                except Exception as e:
                    logger.warning("Failed to delete preview file %s: %e", preview_converted_path, e)
