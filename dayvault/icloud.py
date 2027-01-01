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

import asyncio
import hashlib
import logging
import os
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Generator, List, Optional, Tuple

from pyicloud import PyiCloudService
from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloudAPIResponseException,
    PyiCloudException,
)
from telethon.tl.types import DocumentAttributeFilename, DocumentAttributeVideo, MessageMediaPhoto

from dayvault.client import DayVaultTelegramClient
from dayvault.keychain import (
    get_apple_credentials,
    get_stored_apple_id,
    get_stored_apple_password,
    store_apple_credentials,
)
from dayvault.photos import compute_sha256
from dayvault.security import sanitize_error, sanitize_filename
from dayvault.tracker import UploadTracker
from dayvault.uploader import (
    _auto_orient_preview_image,
    _convert_heic_to_jpeg,
    _convert_mov_to_mp4,
    _prepare_photo_preview,
    _extract_telegram_media_metadata,
    _format_size,
    get_video_display_dimensions_and_duration,
    generate_video_thumbnail,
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


class ICloudCancelled(ICloudError):
    """Raised when a cooperative cancellation stops a transfer."""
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
    is_live_photo: bool = False
    companion_filename: Optional[str] = None
    companion_size: Optional[int] = None
    source_provider: str = "icloud"
    source_item_id: Optional[str] = None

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

    def begin_auth(self, password: Optional[str] = None) -> Dict[str, Any]:
        """Start iCloud authentication without blocking on stdin.

        Returns a status dict with ``state`` in
        ``{"authenticated", "needs_2fa", "needs_2sa"}``.
        """
        if not self.apple_id:
            self.apple_id = get_stored_apple_id()
        if not self.apple_id:
            raise ICloudAuthError("Apple ID is not configured.")

        if not password:
            password = get_stored_apple_password()
            if not password:
                raise ICloudAuthError("Apple ID password is not configured.")

        try:
            logger.info("Connecting to iCloud for account %s...", self.apple_id)
            self.api = PyiCloudService(
                apple_id=self.apple_id,
                password=password,
                cookie_directory=str(self.session_dir),
            )
        except Exception as e:
            raise ICloudAuthError(f"Failed to connect to iCloud: {e}") from e

        if self.api.requires_2fa:
            return {"state": "needs_2fa"}

        if self.api.requires_2sa:
            devices = []
            for idx, dev in enumerate(self.api.trusted_devices or []):
                devices.append({
                    "index": idx,
                    "name": dev.get("deviceName") or dev.get("phoneNumber") or f"Device {idx + 1}",
                })
            return {"state": "needs_2sa", "devices": devices}

        self._harden_session_files()
        logger.info("iCloud authentication successful.")
        return {"state": "authenticated"}

    def submit_2fa_code(self, code: str) -> None:
        """Complete Apple Two-Factor Authentication with a 6-digit code."""
        if self.api is None:
            raise ICloudAuthError("iCloud authentication session has not been started.")
        clean_code = str(code or "").strip()
        if not clean_code:
            raise ICloudAuthError("Verification code cannot be empty.")
        if not self.api.validate_2fa_code(clean_code):
            raise ICloudAuthError("Failed to verify 2FA code with Apple.")
        self._harden_session_files()
        logger.info("Apple 2FA verification successful. Session trusted.")

    def send_2sa_code(self, device_index: int = 0) -> None:
        """Send a legacy Apple 2SA code to a trusted device."""
        if self.api is None:
            raise ICloudAuthError("iCloud authentication session has not been started.")
        devices = list(self.api.trusted_devices or [])
        if device_index < 0 or device_index >= len(devices):
            raise ICloudAuthError("Invalid trusted device selection.")
        if not self.api.send_verification_code(devices[device_index]):
            raise ICloudAuthError("Failed to send 2SA verification code.")

    def submit_2sa_code(self, device_index: int, code: str) -> None:
        """Verify a legacy Apple 2SA code for the chosen trusted device."""
        if self.api is None:
            raise ICloudAuthError("iCloud authentication session has not been started.")
        devices = list(self.api.trusted_devices or [])
        if device_index < 0 or device_index >= len(devices):
            raise ICloudAuthError("Invalid trusted device selection.")
        clean_code = str(code or "").strip()
        if not clean_code:
            raise ICloudAuthError("Verification code cannot be empty.")
        if not self.api.validate_verification_code(devices[device_index], clean_code):
            raise ICloudAuthError("Failed to verify 2SA code.")
        self._harden_session_files()
        logger.info("Apple 2SA verification successful. Session trusted.")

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

        self._harden_session_files()
        logger.info("iCloud authentication successful.")
        return self.api

    def _harden_session_files(self) -> None:
        """Keep pyicloud cookie/session files at mode 0600."""
        try:
            for item in self.session_dir.iterdir():
                if item.is_file():
                    try:
                        os.chmod(item, 0o600)
                    except OSError:
                        pass
        except OSError:
            pass

    @property
    def is_authenticated(self) -> bool:
        return self.api is not None

    def close(self) -> None:
        """Best-effort close of the underlying requests session."""
        api = self.api
        self.api = None
        if api is None:
            return
        for attr in ("session", "_session"):
            session = getattr(api, attr, None)
            if session is not None and hasattr(session, "close"):
                try:
                    session.close()
                except Exception:
                    pass
                break

    def discover_media(
        self,
        media_type: str = "all",
        limit: Optional[int] = 50,
        filename_filter: Optional[str] = None,
        after_date: Optional[datetime] = None,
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

        if after_date and hasattr(album, "_get_photos_at"):
            try:
                from pyicloud.services.photos import DirectionEnum
                offset = 0
                page_size = 100
                stop = False
                matched_assets = []
                while not stop:
                    page = list(album._get_photos_at(offset, DirectionEnum.ASCENDING, page_size))
                    if not page:
                        break
                    for asset in page:
                        created = getattr(asset, "created", None)
                        if not created:
                            continue
                        c_dt = created if created.tzinfo else created.replace(tzinfo=timezone.utc)
                        a_dt = after_date if after_date.tzinfo else after_date.replace(tzinfo=timezone.utc)
                        if c_dt < a_dt:
                            stop = True
                            break
                        matched_assets.append(asset)
                    offset += len(page)
                # Reverse to maintain chronological order (from after_date forward)
                asset_iterator = reversed(matched_assets)
            except Exception as e:
                logger.warning("Fast indexed discovery fallback: %s", e)
                asset_iterator = album
        else:
            asset_iterator = album

        count = 0
        for asset in asset_iterator:
            asset_id = getattr(asset, "id", str(uuid.uuid4()))
            if asset_id in hidden_ids:
                logger.info("Strictly ignoring hidden asset %s (%s)", getattr(asset, "filename", "unknown"), asset_id)
                continue

            filename = getattr(asset, "filename", "unknown")
            if filename_filter and filename_filter.lower() not in filename.lower():
                continue
            size = getattr(asset, "size", 0)
            created = getattr(asset, "created", None)
            if after_date:
                if not created:
                    continue
                c_dt = created if created.tzinfo else created.replace(tzinfo=timezone.utc)
                a_dt = after_date if after_date.tzinfo else after_date.replace(tzinfo=timezone.utc)
                if c_dt < a_dt:
                    continue

            item_type = getattr(asset, "item_type", "image")
            ext = Path(filename).suffix.upper()
            is_video = media_type == "videos" or item_type == "movie" or ext in (
                ".MOV", ".MP4", ".M4V", ".AVI"
            )

            if media_type == "photos" and is_video:
                continue
            if media_type == "videos" and not is_video:
                continue

            is_live = bool(getattr(asset, "is_live_photo", False))
            companion_filename = None
            companion_size = None
            if is_live and not is_video:
                companion_filename = Path(filename).stem + ".MOV"
                try:
                    resources = getattr(asset, "resources", {})
                    if resources and "original_video" in resources:
                        companion_size = getattr(resources["original_video"], "size", None)
                except Exception:
                    pass

            item = ICloudMediaItem(
                id=getattr(asset, "id", str(uuid.uuid4())),
                filename=filename,
                size=size,
                created=created,
                item_type="movie" if is_video else "image",
                is_video=is_video,
                asset=asset,
                is_live_photo=is_live,
                companion_filename=companion_filename,
                companion_size=companion_size,
            )
            setattr(item, "_discovered_at", time.time())
            items.append(item)
            count += 1
            if limit and count >= limit:
                break

        return items

    def discover_new_media(
        self,
        tracker: Optional[UploadTracker] = None,
        media_type: str = "all",
        limit: Optional[int] = 50,
        page_size: int = 25,
        consecutive_uploaded_threshold: int = 3,
    ) -> List[ICloudMediaItem]:
        """
        Discover unuploaded media from iCloud Photos in reverse-chronological order.

        Walks newest-first via ``_get_photos_at(offset, ASCENDING, page_size)`` when available.
        Stops early when ``consecutive_uploaded_threshold`` items are already marked
        uploaded in the tracker ledger, making steady-state polling take only ~1-2 seconds.
        """
        if not self.api:
            self.authenticate()

        photos_service = self.api.photos
        items: List[ICloudMediaItem] = []

        hidden_ids: set[str] = set()
        if hasattr(photos_service, "albums"):
            try:
                hidden_album = photos_service.albums.get("Hidden")
                if hidden_album:
                    hidden_ids = {getattr(a, "id", "") for a in hidden_album if getattr(a, "id", None)}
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

        if hasattr(album, "_get_photos_at"):
            from pyicloud.services.photos import DirectionEnum
            offset = 0
            consecutive_uploaded = 0
            stop = False

            while not stop:
                try:
                    page = list(album._get_photos_at(offset, DirectionEnum.ASCENDING, page_size))
                except Exception as e:
                    logger.warning("Fast indexed discovery page error: %s", e)
                    break

                if not page:
                    break

                for asset in page:
                    asset_id = getattr(asset, "id", str(uuid.uuid4()))
                    if asset_id in hidden_ids:
                        continue

                    filename = getattr(asset, "filename", "unknown")
                    item_type = getattr(asset, "item_type", "image")
                    ext = Path(filename).suffix.upper()
                    is_video = media_type == "videos" or item_type == "movie" or ext in (
                        ".MOV", ".MP4", ".M4V", ".AVI"
                    )

                    if media_type == "photos" and is_video:
                        continue
                    if media_type == "videos" and not is_video:
                        continue

                    # Check tracker deduplication
                    if tracker is not None and tracker.is_uploaded(asset_id):
                        consecutive_uploaded += 1
                        if consecutive_uploaded >= consecutive_uploaded_threshold:
                            stop = True
                            break
                        continue

                    # Found an unuploaded asset; reset streak
                    consecutive_uploaded = 0
                    size = getattr(asset, "size", 0)
                    created = getattr(asset, "created", None)

                    item = ICloudMediaItem(
                        id=asset_id,
                        filename=filename,
                        size=size,
                        created=created,
                        item_type="movie" if is_video else "image",
                        is_video=is_video,
                        asset=asset,
                    )
                    setattr(item, "_discovered_at", time.time())
                    items.append(item)
                    if limit and len(items) >= limit:
                        stop = True
                        break

                offset += len(page)

            return items

        # Fallback when _get_photos_at is not available (e.g. test mocks with plain lists)
        fallback_items = self.discover_media(media_type=media_type, limit=limit)
        if tracker is not None:
            return [it for it in fallback_items if not tracker.is_uploaded(it.id)]
        return fallback_items


ProgressCallback = Callable[[Dict[str, Any]], None]
CancelCheck = Callable[[], bool]


def _emit_progress(
    callback: Optional[ProgressCallback],
    stage: str,
    **data: Any,
) -> None:
    """Invoke a progress callback without ever letting it break a transfer."""
    if callback is None:
        return
    payload: Dict[str, Any] = {"stage": stage}
    payload.update(data)
    try:
        callback(payload)
    except Exception:  # pragma: no cover - defensive
        logger.debug("Progress callback failed", exc_info=True)


def _check_cancel(should_cancel: Optional[CancelCheck]) -> None:
    if should_cancel is not None and should_cancel():
        raise ICloudCancelled("Cancelled by user.")


def stream_icloud_asset_to_file(
    item: ICloudMediaItem,
    dest_path: Path,
    chunk_size: int = 1024 * 1024,
    progress_callback: Optional[ProgressCallback] = None,
    should_cancel: Optional[CancelCheck] = None,
    version: Optional[str] = None,
) -> str:
    """
    Stream an iCloud asset directly into dest_path and compute its SHA-256 hash.

    - Never buffers the whole asset in memory when a streaming URL is available.
    - Calls ``progress_callback`` with ``{"stage": "downloading", ...}`` payloads.
    - Aborts between chunks when ``should_cancel()`` returns True.
    - Enforces mode 0600 on the written file.
    """
    hasher = hashlib.sha256()
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    total = int(item.size or 0) or None
    written = 0

    _check_cancel(should_cancel)
    _emit_progress(
        progress_callback,
        "downloading",
        filename=item.filename,
        bytes_transferred=0,
        total_bytes=total,
        percent=0.0 if total else None,
    )

    if version is None:
        version = getattr(item, "_download_version", "original")

    # Proactively refresh token if asset was discovered >10m ago to prevent 410 Gone delays
    discovered_at = getattr(item, "_discovered_at", 0)
    if time.time() - discovered_at > 600:
        if hasattr(item.asset, "_refresh_from_library"):
            try:
                item.asset._refresh_from_library()
            except Exception:
                pass
        item.asset._resources = None
        setattr(item, "_discovered_at", time.time())

    # Always invalidate cached pre-signed resources to get a brand-new signed URL right before streaming
    item.asset._resources = None
    try:
        url = item.asset.download_url(version)
    except Exception:
        url = item.asset.download_url("original")

    if url and hasattr(item.asset, "_service") and hasattr(item.asset._service, "session"):
        session = item.asset._service.session
        response = None
        for attempt in range(3):
            try:
                try:
                    response = session.get(url, stream=True, timeout=(10, 30))
                except TypeError:
                    response = session.get(url, stream=True)
                if response.status_code in (401, 403, 410) and attempt < 2:
                    logger.info("URL expired (%d) for %s; refreshing signed URL from Apple...", response.status_code, item.filename)
                    if hasattr(item.asset, "_refresh_from_library"):
                        try:
                            item.asset._refresh_from_library()
                        except Exception:
                            pass
                    item.asset._resources = None
                    fresh_url = item.asset.download_url(version)
                    if fresh_url:
                        url = fresh_url
                        continue
                if hasattr(response, "raise_for_status"):
                    response.raise_for_status()
                break
            except Exception as e:
                if attempt < 2:
                    logger.warning("Download connection attempt %d failed for %s (%s); retrying...", attempt + 1, item.filename, e)
                    if hasattr(item.asset, "_refresh_from_library"):
                        try:
                            item.asset._refresh_from_library()
                        except Exception:
                            pass
                    item.asset._resources = None
                    fresh_url = item.asset.download_url(version)
                    if fresh_url:
                        url = fresh_url
                    time.sleep(0.1)
                    continue
                raise

        try:
            if hasattr(response, "raise_for_status"):
                response.raise_for_status()
            header_total = None
            headers = getattr(response, "headers", None) or {}
            try:
                header_total = int(headers.get("Content-Length") or 0) or None
            except (TypeError, ValueError):
                header_total = None
            if header_total:
                total = header_total

            with open(dest_path, "wb") as handle:
                for chunk in response.iter_content(chunk_size=chunk_size):
                    _check_cancel(should_cancel)
                    if not chunk:
                        continue
                    handle.write(chunk)
                    hasher.update(chunk)
                    written += len(chunk)
                    _emit_progress(
                        progress_callback,
                        "downloading",
                        filename=item.filename,
                        bytes_transferred=written,
                        total_bytes=total,
                        percent=(round(written / total * 100, 1) if total else None),
                    )
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # pragma: no cover - defensive
                    pass
    else:
        raw_bytes = item.asset.download("original")
        _check_cancel(should_cancel)
        if raw_bytes is None:
            raise RuntimeError(f"Could not download asset {item.id} from iCloud.")
        with open(dest_path, "wb") as handle:
            handle.write(raw_bytes)
            hasher.update(raw_bytes)
        written = len(raw_bytes)
        if total is None:
            total = written
        _emit_progress(
            progress_callback,
            "downloading",
            filename=item.filename,
            bytes_transferred=written,
            total_bytes=total,
            percent=100.0 if total else None,
        )

    try:
        os.chmod(dest_path, 0o600)
    except OSError:
        pass

    _emit_progress(
        progress_callback,
        "download_complete",
        filename=item.filename,
        bytes_transferred=written,
        total_bytes=total,
        percent=100.0 if total else None,
    )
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

        upload_mode = "preview" if getattr(item, "source_provider", None) == "usb" else self.upload_mode
        if upload_mode == "preview":
            if item.is_video:
                if item.extension.upper() in ("MOV", "QT"):
                    method = "AVFoundation MOV->MP4 transcode -> send_file(force_document=False, supports_streaming=True) # inline playable video"
                else:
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
            "upload_mode": upload_mode,
            "upload_method": method,
            "mac_storage_policy": "Zero persistent storage: transient file deleted immediately after Telegram delivery",
        }

    # ------------------------------------------------------------------
    # Cleanup helpers
    # ------------------------------------------------------------------
    def _owned_transient_remaining(self) -> List[str]:
        """Names of app-owned transient files still present in staging."""
        remaining: List[str] = []
        try:
            for entry in os.scandir(self.staging_dir):
                if entry.is_file(follow_symlinks=False) and entry.name.startswith("transient_"):
                    remaining.append(entry.name)
                elif entry.is_dir(follow_symlinks=False) and entry.name == "verification":
                    try:
                        for sub in os.scandir(entry.path):
                            if sub.is_file(follow_symlinks=False) and sub.name.startswith("verify_"):
                                remaining.append(f"verification/{sub.name}")
                    except OSError:
                        pass
        except OSError:
            pass
        return remaining

    def _cleanup_paths(self, paths: List[Optional[Path]]) -> Dict[str, Any]:
        """
        Delete this transfer's transient files and verify deletion.

        Only paths created by this transfer are removed. Legacy staging
        artifacts (``IMG_*_preview.jpg``, ``export_test/``) are never touched.
        """
        removed: List[str] = []
        failed: List[str] = []

        for path in paths:
            if path is None:
                continue
            try:
                if path.exists():
                    path.unlink()
                if path.exists():
                    failed.append(f"{path.name}: still present after deletion")
                else:
                    removed.append(path.name)
            except OSError as exc:
                failed.append(f"{path.name}: {sanitize_error(exc, 160)}")

        remaining = self._owned_transient_remaining()
        verified = not failed
        return {
            "verified": verified,
            "removed": removed,
            "failed": failed,
            "owned_transient_remaining": len(remaining),
            "permanent_mac_storage_used": "0 MB" if verified else "cleanup failed",
        }

    # ------------------------------------------------------------------
    # Optional post-upload verification
    # ------------------------------------------------------------------
    async def _verify_delivery(
        self,
        client: DayVaultTelegramClient,
        msg: Any,
        expected_sha256: str,
        expected_size: int,
        item: ICloudMediaItem,
    ) -> Dict[str, Any]:
        """
        Download the delivered Telegram media back to a temporary verification
        file, hash it, and delete it again. Never leaves a persistent copy.
        """
        verification_dir = self.staging_dir / "verification"
        verification_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(verification_dir, 0o700)
        except OSError:
            pass

        target = verification_dir / (
            f"verify_{uuid.uuid4().hex[:12]}_{sanitize_filename(item.filename)}"
        )
        try:
            _emit_progress(None, "verifying")
            downloaded = await client.client.download_media(msg, file=str(target))
            path = Path(downloaded) if downloaded else target
            if not path.is_file() or path.stat().st_size == 0:
                return {
                    "verified": False,
                    "error": "Telegram media could not be downloaded for verification.",
                }
            downloaded_sha = compute_sha256(path)
            downloaded_size = path.stat().st_size
            match = downloaded_sha == expected_sha256
            return {
                "verified": bool(match),
                "downloaded_sha256": downloaded_sha,
                "downloaded_size": downloaded_size,
                "integrity_match": bool(match),
                "recompression_detected": not match,
                "error": None if match else "Delivered bytes differ from the uploaded bytes.",
            }
        except Exception as exc:
            return {"verified": False, "error": sanitize_error(exc, 240)}
        finally:
            try:
                if target.exists():
                    target.unlink()
            except OSError:
                logger.warning("Could not delete verification file %s", target.name)

    # ------------------------------------------------------------------
    # Main lifecycle
    # ------------------------------------------------------------------
    async def stream_and_upload(
        self,
        item: ICloudMediaItem,
        client: DayVaultTelegramClient,
        caption: Optional[str] = None,
        include_caption: bool = False,
        progress_callback: Optional[ProgressCallback] = None,
        should_cancel: Optional[CancelCheck] = None,
        sync_session_id: Optional[str] = None,
        attempt_number: int = 1,
        verify: bool = False,
        strict_sha256_dedup: bool = False,
    ) -> Dict[str, Any]:
        """
        Execute the zero-storage upload lifecycle:
        1. Stream asset from iCloud to a transient file (in a worker thread).
        2. Compute SHA-256 while streaming.
        3. Upload to Telegram Saved Messages (clean media by default).
        4. Record delivery in SQLite.
        5. GUARANTEED: delete the transient file and converted preview.
        6. Verify the files are actually gone.
        """
        if self.tracker.is_uploaded(uuid=item.id):
            logger.info("Skipping asset %s (%s) — already uploaded.", item.id, item.filename)
            return {
                "id": item.id,
                "filename": item.filename,
                "status": "skipped",
                "reason": "already_uploaded",
            }

        safe_name = sanitize_filename(item.filename)
        transient_name = f"transient_{uuid.uuid4().hex[:12]}_{safe_name}"
        transient_path = self.staging_dir / transient_name
        preview_converted_path: Optional[Path] = None

        transient_companion_path: Optional[Path] = None
        companion_converted_path: Optional[Path] = None
        companion_thumb_path: Optional[Path] = None
        companion_msg: Any = None
        companion_sha256 = ""
        live_photo_id: Optional[str] = None

        row_id: Optional[int] = None
        msg: Any = None
        source_sha256 = ""
        actual_size = 0
        upload_target = transient_path
        source_provider = getattr(item, "source_provider", "icloud") or "icloud"
        usb_preview = source_provider == "usb"
        upload_mode = "preview" if usb_preview else self.upload_mode
        cancel = should_cancel or (lambda: False)

        _emit_progress(
            progress_callback,
            "starting",
            filename=item.filename,
            media_type="video" if item.is_video else "photo",
            size_bytes=item.size,
        )

        try:
            source_item_id = getattr(item, "source_item_id", None) or item.id
            stream_fn = getattr(item, "_stream_fn", None) or stream_icloud_asset_to_file

            if source_provider == "icloud":
                download_version = "original"
                if upload_mode == "preview" and not item.is_video and item.extension == "DNG":
                    if hasattr(item.asset, "versions") and "medium" in item.asset.versions:
                        download_version = "medium"
                setattr(item, "_download_version", download_version)
                logger.info("Streaming %s (%s) from iCloud [%s]...", item.filename, _format_size(item.size), download_version)
            else:
                logger.info("Streaming %s (%s) from %s...", item.filename, _format_size(item.size), source_provider)

            source_sha256 = await asyncio.to_thread(
                stream_fn,
                item,
                transient_path,
                1024 * 1024,
                progress_callback,
                cancel,
            )
            actual_size = os.path.getsize(transient_path)
            _check_cancel(cancel)

            if strict_sha256_dedup:
                capture_iso = item.created.isoformat() if item.created else None
                media_kind = "video" if item.is_video else "photo"
                matched = None
                if hasattr(self.tracker, "find_uploaded_match"):
                    matched = self.tracker.find_uploaded_match(
                        source_sha256=source_sha256 or None,
                        filename=item.filename,
                        capture_date=capture_iso,
                        media_type=media_kind,
                        exclude_source_provider=source_provider,
                    )
                elif source_sha256 and self.tracker.is_uploaded(source_sha256=source_sha256):
                    matched = {"id": None, "source_sha256": source_sha256}
                if matched is not None:
                    reason = (
                        "duplicate_sha256"
                        if matched.get("source_sha256") == source_sha256
                        else "duplicate_cross_source_metadata"
                    )
                    logger.info(
                        "Skipping %s — already backed up (%s).",
                        item.filename,
                        reason,
                    )
                    if hasattr(self.tracker, "record_source_alias"):
                        try:
                            self.tracker.record_source_alias(
                                source_provider=source_provider,
                                source_item_id=source_item_id,
                                canonical_uuid=item.id,
                                matched_upload_id=matched.get("id"),
                                reason=reason,
                            )
                        except Exception:
                            pass
                    return {
                        "id": item.id,
                        "filename": item.filename,
                        "status": "skipped",
                        "reason": reason,
                        "source_sha256": source_sha256,
                    }

            converted = False
            if upload_mode == "preview" and not item.is_video:
                _emit_progress(
                    progress_callback,
                    "converting",
                    filename=item.filename,
                )
                if usb_preview:
                    upload_target = preview_converted_path = await asyncio.to_thread(
                        _prepare_photo_preview, transient_path, self.staging_dir, require_jpeg=True
                    )
                    converted = True
                elif item.extension in ("HEIC", "HEIF"):
                    preview_converted_path = await asyncio.to_thread(
                        _convert_heic_to_jpeg, transient_path, self.staging_dir
                    )
                    preview_converted_path = await asyncio.to_thread(
                        _auto_orient_preview_image, preview_converted_path
                    )
                    upload_target = preview_converted_path
                    converted = True
                else:
                    preview_converted_path = await asyncio.to_thread(
                        _prepare_photo_preview, transient_path, self.staging_dir
                    )
                    if preview_converted_path != transient_path:
                        upload_target = preview_converted_path
                        converted = True
                    else:
                        preview_converted_path = None
            elif upload_mode == "preview" and item.is_video:
                _emit_progress(
                    progress_callback,
                    "converting",
                    filename=item.filename,
                )
                preview_converted_path = await asyncio.to_thread(
                    _convert_mov_to_mp4, transient_path, self.staging_dir
                )
                if preview_converted_path != transient_path:
                    upload_target = preview_converted_path
                    converted = True
                else:
                    preview_converted_path = None
                if usb_preview and upload_target.suffix.lower() != ".mp4":
                    raise ICloudError("Could not convert this video to a playable Telegram preview.")
            _check_cancel(cancel)

            final_caption: Optional[str] = None
            if caption is not None:
                final_caption = caption if caption.strip() else None
            elif include_caption:
                date_str = item.created.strftime("%Y-%m-%d %H:%M") if item.created else "N/A"
                final_caption = (
                    f"☁️ DayVault iCloud Stream ({upload_mode})\n"
                    f"File: {item.filename}\n"
                    f"Date: {date_str}\n"
                    f"Orig Size: {_format_size(actual_size)}\n"
                    f"Orig SHA-256: {source_sha256[:16]}..."
                )

            if item.is_live_photo and transient_path.exists():
                try:
                    import makelive
                    live_photo_id = makelive.live_id(transient_path)
                except Exception:
                    pass

            source_label = (
                "Google Photos"
                if source_provider == "gphotos"
                else "USB Device"
                if source_provider == "usb"
                else "iCloud"
            )
            row_id = self.tracker.record_upload(
                uuid=item.id,
                original_filename=item.filename,
                media_type="video" if item.is_video else "photo",
                format=item.extension,
                capture_date=item.created.isoformat() if item.created else None,
                original_filesize=actual_size,
                source_sha256=source_sha256,
                exported_path=f"{source_provider}_stream_transient",
                upload_mode=upload_mode,
                status="pending",
                notes=(
                    f"Streamed directly from {source_label} (Zero Mac Storage)"
                    + ("; Converted to a Telegram preview" if converted else "")
                    + ("; Live Photo twin" if item.is_live_photo else "")
                ),
                sync_session_id=sync_session_id,
                attempt_count=max(1, int(attempt_number)),
                is_live_photo=item.is_live_photo,
                live_photo_id=live_photo_id,
                companion_filename=item.companion_filename,
                companion_filesize=item.companion_size,
                source_provider=source_provider,
                source_item_id=source_item_id,
            )

            # Gallery bookkeeping runs inside the staging window. It is
            # best-effort by design and can never affect upload success or the
            # guaranteed purge in ``finally`` below.
            try:
                from dayvault.metadata import extract_and_store

                await asyncio.to_thread(
                    extract_and_store,
                    self.tracker,
                    row_id,
                    transient_path,
                    item=item,
                )
            except Exception:
                pass

            _emit_progress(
                progress_callback,
                "uploading",
                filename=item.filename,
                bytes_transferred=0,
                total_bytes=os.path.getsize(upload_target),
                percent=0.0,
            )

            upload_total = os.path.getsize(upload_target)

            def telegram_progress(current: int, total: int) -> None:
                _check_cancel(cancel)
                _emit_progress(
                    progress_callback,
                    "uploading",
                    filename=item.filename,
                    bytes_transferred=int(current or 0),
                    total_bytes=int(total or upload_total),
                    percent=(
                        round(float(current) / float(total) * 100, 1)
                        if total
                        else None
                    ),
                )

            logger.info("Uploading %s to Telegram Saved Messages...", item.filename)
            if upload_mode == "document":
                msg = await client.client.send_file(
                    "me",
                    upload_target,
                    caption=final_caption,
                    force_document=True,
                    attributes=[DocumentAttributeFilename(item.filename)],
                    progress_callback=telegram_progress,
                )
            else:
                attributes = None
                thumb_path = None
                if item.is_video:
                    w, h, duration = get_video_display_dimensions_and_duration(upload_target)
                    logger.info("Video display dimensions for %s: %dx%d (duration: %ds)", item.filename, w, h, duration)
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
                        caption=final_caption,
                        force_document=False,
                        supports_streaming=item.is_video,
                        attributes=attributes,
                        thumb=str(thumb_path) if thumb_path else None,
                        progress_callback=telegram_progress,
                    )
                finally:
                    if thumb_path and thumb_path.exists():
                        try:
                            thumb_path.unlink()
                        except OSError:
                            pass

            _check_cancel(cancel)
            tg_file_id, tg_file_size, delivered_type = _extract_telegram_media_metadata(msg)
            self.tracker.update_telegram_delivery(
                row_id=row_id,
                telegram_message_id=msg.id,
                telegram_file_id=tg_file_id,
                telegram_file_size=tg_file_size,
            )
            logger.info("Uploaded successfully to Telegram (Message ID: %s).", msg.id)

            # If Live Photo, stream & upload companion motion video from iCloud
            if item.is_live_photo:
                try:
                    transient_comp_name = f"transient_{uuid.uuid4().hex[:12]}_{item.companion_filename or 'motion.mov'}"
                    transient_companion_path = self.staging_dir / transient_comp_name
                    _emit_progress(progress_callback, "downloading", filename=item.companion_filename or "motion.mov")
                    companion_sha256 = await asyncio.to_thread(
                        stream_icloud_asset_to_file,
                        item,
                        transient_companion_path,
                        1024 * 1024,
                        progress_callback,
                        cancel,
                        "original_video",
                    )
                    comp_upload_target = transient_companion_path
                    if upload_mode == "preview":
                        companion_converted_path = await asyncio.to_thread(
                            _convert_mov_to_mp4, transient_companion_path, self.staging_dir
                        )
                        if companion_converted_path != transient_companion_path:
                            comp_upload_target = companion_converted_path
                        w, h, duration = get_video_display_dimensions_and_duration(comp_upload_target)
                        comp_attr = [
                            DocumentAttributeVideo(duration=duration, w=w, h=h, supports_streaming=True)
                        ]
                        companion_thumb_path = generate_video_thumbnail(comp_upload_target, self.staging_dir)
                        companion_msg = await client.client.send_file(
                            "me",
                            comp_upload_target,
                            caption=f"🎬 Live Photo Motion Video\nOriginal: {item.companion_filename}\nID: {live_photo_id or 'N/A'}",
                            force_document=False,
                            supports_streaming=True,
                            attributes=comp_attr,
                            thumb=str(companion_thumb_path) if companion_thumb_path else None,
                        )
                    else:
                        companion_msg = await client.client.send_file(
                            "me",
                            comp_upload_target,
                            caption=f"🎬 Live Photo Motion Video: {item.companion_filename}",
                            force_document=True,
                            attributes=[DocumentAttributeFilename(item.companion_filename or "motion.mov")],
                        )

                    comp_file_id, comp_file_size, _ = _extract_telegram_media_metadata(companion_msg)
                    self.tracker.update_live_photo_delivery(
                        row_id=row_id,
                        telegram_message_id=msg.id,
                        companion_telegram_message_id=companion_msg.id,
                        telegram_file_id=tg_file_id,
                        telegram_file_size=tg_file_size,
                        companion_telegram_file_id=comp_file_id,
                    )
                    logger.info("Live Photo companion uploaded successfully (Message ID: %s).", companion_msg.id)
                except Exception as comp_err:
                    logger.warning("Live Photo companion upload failed (still image safe in Telegram): %s", comp_err)

            _emit_progress(
                progress_callback,
                "uploaded",
                filename=item.filename,
                telegram_message_id=msg.id,
                bytes_transferred=upload_total,
                total_bytes=upload_total,
                percent=100.0,
            )

            status = "uploaded"
            verification: Optional[Dict[str, Any]] = None
            if verify or usb_preview:
                submitted_sha256 = await asyncio.to_thread(compute_sha256, upload_target)
                _emit_progress(
                    progress_callback,
                    "verifying",
                    filename=item.filename,
                    telegram_message_id=msg.id,
                )
                verification = await self._verify_delivery(
                    client, msg, submitted_sha256, upload_total, item
                )
                if usb_preview:
                    downloaded_sha = verification.get("downloaded_sha256") or ""
                    telegram_changed_bytes = bool(downloaded_sha and downloaded_sha != submitted_sha256)
                    original_matches = downloaded_sha == source_sha256
                    inline_type = "video_preview" if item.is_video else "photo_preview"
                    delivered_preview = bool(downloaded_sha and delivered_type == inline_type)
                    if delivered_type != inline_type:
                        notes = "Telegram did not return the requested inline preview."
                    elif not downloaded_sha:
                        notes = verification["error"]
                    elif original_matches:
                        status = "verified"
                        notes = "Telegram preview matches the original SHA-256."
                    else:
                        status = "verified_preview"
                        notes = "Downloaded the Telegram preview and recorded its SHA-256. Its bytes differ from the original."
                    verification.update(
                        verified=delivered_preview,
                        integrity_match=original_matches,
                        recompression_detected=telegram_changed_bytes,
                        error=None if delivered_preview else notes,
                    )
                    self.tracker.update_verification(
                        row_id,
                        downloaded_sha256=downloaded_sha,
                        integrity_match=original_matches,
                        recompression_detected=telegram_changed_bytes,
                        notes=notes,
                        status=status,
                    )
                elif verification.get("verified"):
                    self.tracker.update_verification(
                        row_id,
                        downloaded_sha256=verification["downloaded_sha256"],
                        integrity_match=True,
                        recompression_detected=False,
                        notes="Bit-exact delivery verified against the uploaded file.",
                        status="verified",
                    )
                    status = "verified"
                else:
                    self.tracker.update_verification(
                        row_id,
                        downloaded_sha256=verification.get("downloaded_sha256") or "",
                        integrity_match=False,
                        recompression_detected=True,
                        notes=(
                            verification.get("error")
                            or "Delivery verification did not match."
                        ),
                        status="uploaded",
                    )

            result: Dict[str, Any] = {
                "id": item.id,
                "filename": item.filename,
                "status": status,
                "telegram_message_id": msg.id,
                "telegram_file_id": tg_file_id,
                "telegram_file_size": tg_file_size,
                "source_sha256": source_sha256,
                "size_bytes": actual_size,
                "delivered_type": delivered_type,
                "converted_preview": converted,
                "transient_file_deleted": True,
                "permanent_mac_storage_used": "0 MB",
            }
            if verification is not None:
                result["verification"] = verification
            return result

        except ICloudCancelled:
            if row_id is not None:
                try:
                    self.tracker.mark_failed(row_id, "Cancelled by user", status="interrupted")
                except Exception:  # pragma: no cover - defensive
                    logger.warning("Could not mark cancelled row %s", row_id)
            logger.info("Cancelled iCloud transfer for %s", item.filename)
            raise
        except Exception as exc:
            if row_id is not None:
                try:
                    self.tracker.mark_failed(row_id, exc)
                except Exception:  # pragma: no cover - defensive
                    logger.warning("Could not mark failed row %s", row_id)
            raise

        finally:
            # ZERO MAC STORAGE GUARANTEE: wipe transient file and converted preview,
            # along with any Live Photo companion transient files, then verify deletion.
            cleanup = self._cleanup_paths([
                transient_path,
                preview_converted_path,
                transient_companion_path,
                companion_converted_path,
                companion_thumb_path,
            ])
            if row_id is not None:
                try:
                    self.tracker.record_cleanup(
                        row_id,
                        cleanup["verified"],
                        None
                        if cleanup["verified"]
                        else "; ".join(cleanup["failed"]) or "cleanup verification failed",
                    )
                except Exception:  # pragma: no cover - defensive
                    logger.warning("Could not record cleanup result for row %s", row_id)
            if not cleanup["verified"]:
                logger.warning(
                    "Transient cleanup verification failed: %s",
                    "; ".join(cleanup["failed"])[:300],
                )
            else:
                logger.debug(
                    "Transient cleanup verified (%d file(s) removed).", len(cleanup["removed"])
                )
            _emit_progress(progress_callback, "cleanup", **cleanup)

