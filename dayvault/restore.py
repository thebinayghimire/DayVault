"""
dayvault.restore
~~~~~~~~~~~~~~~~
Restore backed-up media from Telegram Saved Messages to a local folder.

Safety properties:

- One restore at a time.
- Downloads to a hidden ``.dayvault-restore-*.part`` file in the destination
  directory, then hard-links it to the final name so an existing file can never
  be overwritten.
- Conflict-safe names (``IMG_0001 (1).jpg``).
- Files are mode ``0600``; a restore directory created by DayVault is mode
  ``0700`` (pre-existing user folders keep their permissions).
- The delivered SHA-256 is compared with the original ledger hash. Document-mode
  uploads are expected to match; preview-mode uploads may be recompressed by
  Telegram and are labelled accordingly.
- Every attempt is recorded in the ``restores`` SQLite table.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from telethon.tl.types import (
    DocumentAttributeFilename,
    MessageMediaDocument,
    MessageMediaPhoto,
)

from dayvault.events import EventBus
from dayvault.photos import compute_sha256
from dayvault.security import sanitize_error, sanitize_filename, sanitize_text
from dayvault.tracker import SUCCESS_STATUSES, UploadTracker

logger = logging.getLogger("dayvault.restore")

DEFAULT_RESTORE_DIR = Path.home() / "Downloads" / "DayVault Restore"
MAX_CONFLICT_ATTEMPTS = 1000

_EXT_BY_MIME = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
}


class RestoreError(Exception):
    """Base exception for restore operations."""


class RestoreBusyError(RestoreError):
    """Raised when another restore is already running."""


class RestoreUnavailableError(RestoreError):
    """Raised when a ledger row cannot be restored."""


class RestoreNotFoundError(RestoreUnavailableError):
    """Raised when the requested backup does not exist."""


def _utc_now() -> str:
    import datetime as _dt

    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _unique_candidate(root: Path, filename: str, index: int) -> Path:
    if index == 0:
        return root / filename
    path = Path(filename)
    suffix = path.suffix
    stem = path.stem if suffix else filename
    return root / f"{stem} ({index}){suffix}"


def _link_unique(root: Path, filename: str, temp_path: Path) -> tuple[Path, bool]:
    """Hard-link temp_path to a conflict-free final name atomically."""
    for index in range(MAX_CONFLICT_ATTEMPTS):
        candidate = _unique_candidate(root, filename, index)
        try:
            os.link(temp_path, candidate)
        except FileExistsError:
            continue
        except OSError as exc:
            raise RestoreError(
                f"Could not finalize the restored file: {sanitize_error(exc, 200)}"
            ) from exc
        return candidate, index > 0
    raise RestoreError("Could not find a conflict-free filename.")


def _free_candidate(root: Path, filename: str) -> tuple[Path, bool]:
    """Best-effort display path before the atomic final link."""
    for index in range(MAX_CONFLICT_ATTEMPTS):
        candidate = _unique_candidate(root, filename, index)
        if not candidate.exists():
            return candidate, index > 0
    raise RestoreError("Could not find a conflict-free filename.")


def restore_filename(row: Dict[str, Any], message: Any) -> str:
    """Choose a safe output filename based on the original row and message."""
    original = sanitize_filename(row.get("original_filename"))
    media = getattr(message, "media", None)

    if isinstance(media, MessageMediaPhoto):
        stem = Path(original).stem or "photo"
        return sanitize_filename(f"{stem}.jpg")

    if isinstance(media, MessageMediaDocument) and media.document:
        mode = (row.get("upload_mode") or "").lower()
        attributes = getattr(media.document, "attributes", None) or []
        if mode == "document":
            for attribute in attributes:
                if isinstance(attribute, DocumentAttributeFilename):
                    name = getattr(attribute, "file_name", None)
                    if name:
                        return sanitize_filename(name)
        suffix = Path(original).suffix
        if not suffix:
            suffix = _EXT_BY_MIME.get(getattr(media.document, "mime_type", "") or "", "")
        stem = Path(original).stem or "file"
        return sanitize_filename(f"{stem}{suffix}")

    return original


class RestoreService:
    """Single-flight restore coordinator used by the dashboard and CLI."""

    def __init__(
        self,
        *,
        tracker: UploadTracker,
        engine,
        events: EventBus,
        monitor=None,
        settings=None,
        restore_dir: Optional[str | Path] = None,
        clock=time.monotonic,
    ):
        self.tracker = tracker
        self.engine = engine
        self.events = events
        self.monitor = monitor
        self.settings = settings
        self.restore_dir = Path(restore_dir or DEFAULT_RESTORE_DIR).expanduser()
        self._clock = clock
        self._state_lock = threading.Lock()
        self._task: Optional[asyncio.Task] = None
        self._state: Dict[str, Any] = {
            "active": False,
            "state": "idle",
            "restore_id": None,
            "upload_id": None,
            "filename": None,
            "stage": None,
            "percent": None,
            "bytes_transferred": 0,
            "total_bytes": 0,
            "destination_path": None,
            "started_at": None,
            "completed_at": None,
            "last_error": None,
            "integrity_match": None,
            "verified": None,
        }

    # -- state ---------------------------------------------------------
    def _set_state(self, **changes: Any) -> None:
        with self._state_lock:
            self._state.update(changes)

    def snapshot(self) -> Dict[str, Any]:
        with self._state_lock:
            snapshot = dict(self._state)
        snapshot["active"] = bool(
            self._task is not None and not self._task.done()
        )
        snapshot["restore_dir"] = sanitize_text(str(self.restore_dir), 300)
        return snapshot

    # -- validation ----------------------------------------------------
    def _load_restorable(self, upload_id: int) -> Dict[str, Any]:
        try:
            row_id = int(upload_id)
        except (TypeError, ValueError):
            raise RestoreUnavailableError("Invalid backup identifier.") from None
        row = self.tracker.get_upload(row_id)
        if not row:
            raise RestoreNotFoundError("Backup not found.")
        if row.get("status") not in SUCCESS_STATUSES:
            raise RestoreUnavailableError(
                "Only successfully uploaded backups can be restored."
            )
        if not row.get("telegram_message_id"):
            raise RestoreUnavailableError(
                "This backup has no Telegram message to restore."
            )
        return row

    def _busy(self) -> bool:
        return self._task is not None and not self._task.done()

    # -- public entry points ------------------------------------------
    async def start(
        self,
        upload_id: int,
        *,
        dest_dir: Optional[str | Path] = None,
    ) -> Dict[str, Any]:
        """Start a background restore and return immediately."""
        row = self._load_restorable(upload_id)
        if self._busy():
            raise RestoreBusyError("A restore is already running.")

        restore_id = f"restore_{uuid.uuid4().hex[:20]}"
        snapshot = {
            "active": True,
            "state": "pending",
            "restore_id": restore_id,
            "upload_id": int(row["id"]),
            "filename": row.get("original_filename"),
            "stage": "queued",
            "percent": 0.0,
            "bytes_transferred": 0,
            "total_bytes": int(
                row.get("telegram_file_size")
                or row.get("original_filesize")
                or 0
            ),
            "destination_path": None,
            "started_at": _utc_now(),
            "completed_at": None,
            "last_error": None,
            "integrity_match": None,
            "verified": None,
        }
        self._set_state(**snapshot)
        self._task = asyncio.create_task(
            self._background(restore_id, int(row["id"]), dest_dir)
        )
        return self.snapshot()

    async def restore_now(
        self,
        upload_id: int,
        *,
        dest_dir: Optional[str | Path] = None,
    ) -> Dict[str, Any]:
        """Run a restore synchronously (used by the CLI)."""
        row = self._load_restorable(upload_id)
        if self._busy():
            raise RestoreBusyError("A restore is already running.")
        restore_id = f"restore_{uuid.uuid4().hex[:20]}"
        return await self._run(restore_id, int(row["id"]), dest_dir)

    async def _background(
        self,
        restore_id: str,
        upload_id: int,
        dest_dir: Optional[str | Path],
    ) -> None:
        try:
            await self._run(restore_id, upload_id, dest_dir)
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Restore %s failed", restore_id)

    # -- execution -----------------------------------------------------
    async def _run(
        self,
        restore_id: str,
        upload_id: int,
        dest_dir: Optional[str | Path],
    ) -> Dict[str, Any]:
        row = self._load_restorable(upload_id)
        original_name = sanitize_filename(row.get("original_filename"))
        expected_sha = row.get("source_sha256") or None
        verify_required = (
            (row.get("upload_mode") or "").lower() == "document"
            and bool(expected_sha)
        )
        expected_size = int(
            row.get("telegram_file_size") or row.get("original_filesize") or 0
        )
        started_at = _utc_now()

        self._set_state(
            active=True,
            state="preparing",
            restore_id=restore_id,
            upload_id=upload_id,
            filename=original_name,
            stage="preparing",
            percent=0.0,
            bytes_transferred=0,
            total_bytes=expected_size,
            destination_path=None,
            started_at=started_at,
            completed_at=None,
            last_error=None,
            integrity_match=None,
            verified=None,
        )

        root = Path(dest_dir or self.restore_dir).expanduser()
        existed = root.exists()
        try:
            root.mkdir(parents=True, exist_ok=True)
            if not existed:
                os.chmod(root, 0o700)
        except OSError as exc:
            raise RestoreError(
                f"Could not create the restore folder: {sanitize_error(exc, 200)}"
            ) from exc
        if not root.is_dir():
            raise RestoreError("The restore destination is not a directory.")
        root = root.resolve()

        if self.monitor is not None and expected_size:
            margin_mb = 0
            if self.settings is not None:
                try:
                    margin_mb = int(
                        self.settings.get().get("storage_safety_margin_mb", 0) or 0
                    )
                except Exception:
                    margin_mb = 0
            try:
                enough, _disk = self.monitor.has_space_for(
                    root, expected_size, margin_mb=margin_mb
                )
            except Exception:
                enough = True
            if not enough:
                raise RestoreError(
                    "Not enough free disk space for this restore."
                )

        temp_path = root / f".dayvault-restore-{restore_id}.part"
        db_row_created = False
        final_path: Optional[Path] = None
        actual_sha: Optional[str] = None
        size_bytes = 0
        integrity_match: Optional[bool] = None

        try:
            # Record the attempt before touching Telegram so even very early
            # failures are auditable. The filename is refreshed once the
            # Telegram message reveals the delivered format.
            tentative_path, tentative_renamed = _free_candidate(root, original_name)
            self.tracker.create_restore(
                restore_id=restore_id,
                upload_id=int(row["id"]),
                uuid=str(row.get("uuid") or ""),
                filename=original_name,
                destination_path=str(tentative_path),
                expected_sha256=expected_sha,
                verify_required=verify_required,
                conflict_renamed=tentative_renamed,
                started_at=started_at,
                is_live_photo=bool(row.get("is_live_photo")),
            )
            db_row_created = True

            self._set_state(
                filename=original_name,
                destination_path=sanitize_text(str(tentative_path), 500),
                stage="locating",
                percent=None,
            )
            self.events.publish(
                "restore_started",
                {
                    "restore_id": restore_id,
                    "upload_id": int(row["id"]),
                    "filename": original_name,
                    "destination_path": sanitize_text(str(tentative_path), 500),
                },
            )

            telegram = await self.engine.require_telegram()
            client = getattr(telegram, "client", None)
            if client is None:  # pragma: no cover - defensive
                raise RestoreError("Telegram is not available.")

            message = await client.get_messages(
                "me", ids=int(row["telegram_message_id"])
            )
            if isinstance(message, list):
                message = message[0] if message else None
            if message is None:
                raise RestoreError(
                    "The Telegram message for this backup no longer exists."
                )
            if not getattr(message, "media", None):
                raise RestoreError(
                    "The Telegram message does not contain downloadable media."
                )

            filename = restore_filename(row, message)
            final_path, renamed = _free_candidate(root, filename)
            if filename != original_name or final_path != tentative_path:
                self.tracker.update_restore_target(
                    restore_id, filename, str(final_path), renamed
                )

            self._set_state(
                filename=filename,
                destination_path=sanitize_text(str(final_path), 500),
                stage="downloading",
                percent=0.0,
            )

            last_emit = {"percent": -1.0, "at": 0.0}

            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError as exc:
                    raise RestoreError(
                        "Could not clear a stale restore temp file: "
                        f"{sanitize_error(exc, 160)}"
                    ) from exc

            def progress(current: int, total: int) -> None:
                total_bytes = int(total or expected_size or 0)
                current_bytes = int(current or 0)
                percent = (
                    round(current_bytes / total_bytes * 100, 1)
                    if total_bytes
                    else None
                )
                now = self._clock()
                if (
                    percent is not None
                    and last_emit["percent"] >= 0
                    and abs(percent - last_emit["percent"]) < 0.5
                    and now - last_emit["at"] < 0.5
                ):
                    return
                last_emit["percent"] = -1.0 if percent is None else percent
                last_emit["at"] = now
                self._set_state(
                    stage="downloading",
                    percent=percent,
                    bytes_transferred=current_bytes,
                    total_bytes=total_bytes,
                )
                self.events.publish(
                    "restore_progress",
                    {
                        "restore_id": restore_id,
                        "filename": filename,
                        "percent": percent,
                        "bytes_transferred": current_bytes,
                        "total_bytes": total_bytes,
                    },
                )

            await client.download_media(
                message,
                file=str(temp_path),
                progress_callback=progress,
            )
            if not temp_path.exists():
                raise RestoreError("Telegram did not deliver the file.")
            os.chmod(temp_path, 0o600)
            size_bytes = temp_path.stat().st_size
            if size_bytes <= 0:
                raise RestoreError("The downloaded file is empty.")

            self._set_state(stage="verifying", percent=100.0)
            actual_sha = await asyncio.to_thread(compute_sha256, temp_path)
            if expected_sha:
                integrity_match = actual_sha.lower() == expected_sha.lower()

            self._set_state(stage="finalizing")
            final_path, renamed = _link_unique(root, filename, temp_path)
            try:
                temp_path.unlink()
            except OSError:
                logger.warning("Could not remove restore temp file %s", temp_path)

            final_companion_path: Optional[Path] = None
            if row.get("is_live_photo") and row.get("companion_telegram_message_id"):
                comp_msg_id = int(row["companion_telegram_message_id"])
                try:
                    comp_message = await client.get_messages("me", ids=comp_msg_id)
                    if isinstance(comp_message, list):
                        comp_message = comp_message[0] if comp_message else None
                    if comp_message and getattr(comp_message, "media", None):
                        comp_ext = Path(row.get("companion_filename") or "motion.mov").suffix or ".MOV"
                        comp_target_name = f"{final_path.stem}{comp_ext}"
                        companion_temp_path = root / f".dayvault-restore-{restore_id}-companion.part"
                        if companion_temp_path.exists():
                            companion_temp_path.unlink()
                        await client.download_media(comp_message, file=str(companion_temp_path))
                        if companion_temp_path.exists() and companion_temp_path.stat().st_size > 0:
                            os.chmod(companion_temp_path, 0o600)
                            comp_size = companion_temp_path.stat().st_size
                            final_companion_path, _ = _link_unique(root, comp_target_name, companion_temp_path)
                            size_bytes += comp_size
                            try:
                                companion_temp_path.unlink()
                            except OSError:
                                pass

                            try:
                                import makelive
                                makelive.make_live_photo(
                                    str(final_path),
                                    str(final_companion_path),
                                    asset_id=row.get("live_photo_id"),
                                )
                                logger.info(
                                    "Successfully rebound Live Photo pairing: %s <-> %s",
                                    final_path.name,
                                    final_companion_path.name,
                                )
                            except Exception as make_err:
                                logger.debug("Could not rebind Live Photo metadata: %s", make_err)
                except Exception as comp_err:
                    logger.warning("Could not restore Live Photo companion video: %s", comp_err)

            self.tracker.update_restore_destination(
                restore_id, str(final_path), renamed, filename=final_path.name
            )
            if verify_required and integrity_match is False:
                notes = (
                    "Restored, but the SHA-256 does not match the original. "
                    "Telegram may have altered the file."
                )
            elif verify_required:
                notes = "Bit-exact restore verified against the original SHA-256."
            elif integrity_match:
                notes = "Restored; the delivered SHA-256 matches the original."
            else:
                notes = (
                    "Restored from a preview-mode upload. Telegram may recompress "
                    "media, so the original SHA-256 may not match."
                )

            completed_at = _utc_now()
            self.tracker.finish_restore(
                restore_id,
                "completed",
                actual_sha256=actual_sha,
                bytes_transferred=size_bytes,
                integrity_match=integrity_match,
                notes=notes,
                completed_at=completed_at,
                companion_restored_path=str(final_companion_path) if final_companion_path else None,
            )
            self._set_state(
                active=False,
                state="completed",
                stage="completed",
                percent=100.0,
                bytes_transferred=size_bytes,
                total_bytes=size_bytes,
                destination_path=sanitize_text(str(final_path), 500),
                completed_at=completed_at,
                integrity_match=integrity_match,
                verified=bool(integrity_match),
            )
            self.events.publish(
                "restore_completed",
                {
                    "restore_id": restore_id,
                    "upload_id": int(row["id"]),
                    "filename": final_path.name,
                    "destination_path": sanitize_text(str(final_path), 500),
                    "size_bytes": size_bytes,
                    "integrity_match": integrity_match,
                    "verified": bool(integrity_match),
                    "preview": not verify_required,
                    "is_live_photo": bool(row.get("is_live_photo")),
                    "companion_path": str(final_companion_path) if final_companion_path else None,
                },
                level="success",
            )
            return {
                "ok": True,
                "restore_id": restore_id,
                "upload_id": int(row["id"]),
                "filename": final_path.name,
                "destination_path": sanitize_text(str(final_path), 500),
                "size_bytes": size_bytes,
                "sha256": actual_sha,
                "integrity_match": integrity_match,
                "verified": bool(integrity_match),
                "preview": not verify_required,
                "conflict_renamed": renamed,
                "is_live_photo": bool(row.get("is_live_photo")),
                "companion_path": str(final_companion_path) if final_companion_path else None,
            }

        except asyncio.CancelledError:
            message = "Restore cancelled."
            if db_row_created:
                try:
                    self.tracker.finish_restore(
                        restore_id,
                        "failed",
                        bytes_transferred=size_bytes,
                        error=message,
                    )
                except Exception:
                    pass
            self._set_state(
                active=False,
                state="idle",
                stage="cancelled",
                last_error=message,
                completed_at=_utc_now(),
            )
            self.events.publish(
                "restore_failed",
                {
                    "restore_id": restore_id,
                    "upload_id": int(row["id"]),
                    "filename": original_name,
                    "error": message,
                },
                level="warning",
            )
            raise
        except Exception as exc:
            message = sanitize_error(exc, 300)
            if db_row_created:
                try:
                    self.tracker.finish_restore(
                        restore_id,
                        "failed",
                        bytes_transferred=size_bytes,
                        error=message,
                    )
                except Exception:
                    logger.exception("Could not record failed restore")
            self._set_state(
                active=False,
                state="failed",
                stage="failed",
                last_error=message,
                completed_at=_utc_now(),
            )
            self.events.publish(
                "restore_failed",
                {
                    "restore_id": restore_id,
                    "upload_id": int(row["id"]),
                    "filename": original_name,
                    "error": message,
                },
                level="error",
            )
            raise
        finally:
            # Always remove the transient part file, including when the
            # download is cancelled mid-stream.
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    logger.warning("Could not remove restore temp file %s", temp_path)

    async def close(self) -> None:
        task = self._task
        self._task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
