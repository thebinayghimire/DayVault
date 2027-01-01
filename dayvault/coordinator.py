"""
dayvault.coordinator
~~~~~~~~~~~~~~~~~~~~
Single-session synchronization coordinator.

Ownership model:
- Exactly one :class:`DayVaultEngine` owns one persistent Telegram client and
  one iCloud Photos manager.
- Exactly one sync session may run at a time. Manual runs, scheduled runs, and
  retries all go through :class:`SyncCoordinator`.

The coordinator never re-implements upload logic. It discovers iCloud assets,
selects the ones that still need delivery, and delegates every transfer to the
existing :class:`dayvault.icloud.ICloudZeroStorageUploader`.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import inspect
import logging
import random
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from telethon.errors import FloodWaitError

from dayvault.client import DayVaultTelegramClient
from dayvault.events import EventBus
from dayvault.icloud import (
    ICloudAuthError,
    ICloudCancelled,
    ICloudMediaItem,
    ICloudPhotosManager,
    ICloudZeroStorageUploader,
)
from dayvault.sources.base import SourceCancelled
from dayvault.sources.gphotos_source import (
    GPHOTOS_AUTH_MESSAGE,
    GooglePhotosAuthError,
    GooglePhotosCancelled,
    GooglePhotosManager,
    gphotos_interactive_auth_active,
    wait_for_gphotos_interactive_auth,
)
from dayvault.sources.usb_source import (
    UsbDeviceLockedError,
    UsbDeviceNotFoundError,
    UsbError,
    UsbPhotosManager,
    UsbTimeoutError,
)
from dayvault.keychain import KeychainError
from dayvault.notifications import Notifier
from dayvault.security import sanitize_error, sanitize_filename, sanitize_text
from dayvault.settings import SettingsStore, parse_sync_after
from dayvault.system_monitor import SystemMonitor, evaluate_power_policy
from dayvault.tracker import UploadTracker

logger = logging.getLogger("dayvault.coordinator")

USB_PLUG_IN_TRIGGER = "usb_plug_in"

MAX_CONSECUTIVE_FAILURES = 5
MAX_REPORT_FAILURES = 10


class SyncError(Exception):
    """Base error for synchronization orchestration."""


class SyncBusyError(SyncError):
    """Raised when a sync session is already running."""


class TelegramAuthRequired(SyncError):
    """Raised when the Telegram session is missing or unauthorized."""


class ICloudReauthRequired(SyncError):
    """Raised when the saved iCloud session cannot be used non-interactively."""


class GooglePhotosReauthRequired(SyncError):
    """Raised when the saved Google Photos browser session is missing or expired."""


class UsbConnectionRequired(SyncError):
    """Raised when no unlocked USB iPhone or camera is ready."""


class SyncState:
    IDLE = "idle"
    PREPARING = "preparing"
    RUNNING = "running"
    PAUSING = "pausing"
    PAUSED = "paused"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    ACTIVE = {PREPARING, RUNNING, PAUSING, PAUSED, CANCELLING}


ICLOUD_REAUTH_MESSAGE = (
    "iCloud reauthentication required. Run 'dayvault icloud-auth' in Terminal, "
    "then try again."
)
TELEGRAM_AUTH_MESSAGE = (
    "Telegram session is not authorized. Run 'dayvault auth' in Terminal, "
    "then try again."
)


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _new_session_id() -> str:
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"sync_{stamp}_{uuid.uuid4().hex[:6]}"


def _created_sort_key(item: ICloudMediaItem) -> str:
    created = item.created
    if created is None:
        return ""
    try:
        return created.isoformat()
    except Exception:  # pragma: no cover - defensive
        return ""


def _duration_text(seconds: float) -> str:
    seconds = max(0, int(seconds))
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


# ---------------------------------------------------------------------------
# Engine adapter
# ---------------------------------------------------------------------------
class DayVaultEngine:
    """
    Adapter around the existing Telegram client, iCloud manager, and uploader.

    It intentionally exposes only what the coordinator needs, so tests can
    substitute a fake engine without touching Telegram or Apple services.
    """

    def __init__(
        self,
        tracker: UploadTracker,
        staging_dir,
        client_factory: Optional[Callable[[], DayVaultTelegramClient]] = None,
        icloud_factory: Optional[Callable[[], ICloudPhotosManager]] = None,
        gphotos_factory: Optional[Callable[[], GooglePhotosManager]] = None,
        usb_factory: Optional[Callable[[], UsbPhotosManager]] = None,
    ):
        self.tracker = tracker
        self.staging_dir = staging_dir
        self._client_factory = client_factory
        self._icloud_factory = icloud_factory
        self._gphotos_factory = gphotos_factory
        self._usb_factory = usb_factory
        self._telegram: Optional[DayVaultTelegramClient] = None
        self._icloud: Optional[ICloudPhotosManager] = None
        self._gphotos: Optional[GooglePhotosManager] = None
        self._usb: Optional[UsbPhotosManager] = None
        self._uploaders: Dict[str, ICloudZeroStorageUploader] = {}
        self._account: Optional[str] = None
        self._lock = threading.RLock()

    # -- factories -----------------------------------------------------
    def _create_client(self) -> DayVaultTelegramClient:
        if self._client_factory is not None:
            return self._client_factory()
        return DayVaultTelegramClient(prompt_if_missing=False, allow_media_upload=True)

    def _create_icloud(self) -> ICloudPhotosManager:
        if self._icloud_factory is not None:
            return self._icloud_factory()
        return ICloudPhotosManager()

    def _create_gphotos(self) -> GooglePhotosManager:
        if self._gphotos_factory is not None:
            return self._gphotos_factory()
        return GooglePhotosManager()

    def _create_usb(self) -> UsbPhotosManager:
        if self._usb_factory is not None:
            return self._usb_factory()
        return UsbPhotosManager()

    def get_usb_manager(self) -> UsbPhotosManager:
        """Return the shared USB device manager for this process."""
        with self._lock:
            if self._usb is None:
                self._usb = self._create_usb()
            return self._usb

    def get_gphotos_manager(self) -> GooglePhotosManager:
        """Return the shared Google Photos manager for this process.

        A single manager must own the persistent browser profile so interactive
        sign-in and background sync never fight over Chromium's SingletonLock.
        """
        with self._lock:
            if self._gphotos is None:
                self._gphotos = self._create_gphotos()
            return self._gphotos

    # -- readiness -----------------------------------------------------
    async def ensure_telegram(self) -> Dict[str, Any]:
        with self._lock:
            telegram = self._telegram
        if telegram is not None:
            try:
                if telegram.client.is_connected() and await telegram.client.is_user_authorized():
                    return {"connected": True, "account": self._account}
            except Exception:
                pass
            await self._disconnect_telegram()

        try:
            telegram = self._create_client()
        except KeychainError as exc:
            raise TelegramAuthRequired(TELEGRAM_AUTH_MESSAGE) from exc
        except Exception as exc:
            raise TelegramAuthRequired(TELEGRAM_AUTH_MESSAGE) from exc

        try:
            authorized = await telegram.connect()
        except Exception as exc:
            try:
                await telegram.disconnect()
            except Exception:
                pass
            raise SyncError(
                f"Could not connect to Telegram: {sanitize_error(exc, 200)}"
            ) from exc

        if not authorized:
            try:
                await telegram.disconnect()
            except Exception:
                pass
            raise TelegramAuthRequired(TELEGRAM_AUTH_MESSAGE)

        try:
            me = await telegram.get_me()
            self._account = sanitize_text(
                getattr(me, "username", None) or getattr(me, "first_name", None) or "account",
                64,
            )
        except Exception:
            self._account = "account"

        with self._lock:
            self._telegram = telegram
        logger.info("Telegram ready for synchronization.")
        return {"connected": True, "account": self._account}

    async def require_telegram(self) -> DayVaultTelegramClient:
        """Ensure the shared Telegram client is connected and return it."""
        await self.ensure_telegram()
        with self._lock:
            telegram = self._telegram
        if telegram is None:  # pragma: no cover - defensive
            raise TelegramAuthRequired(TELEGRAM_AUTH_MESSAGE)
        return telegram

    async def ensure_icloud(self) -> Dict[str, Any]:
        with self._lock:
            icloud = self._icloud
        if icloud is not None and icloud.is_authenticated:
            return {"authenticated": True}

        if icloud is None:
            icloud = self._create_icloud()
            with self._lock:
                self._icloud = icloud

        try:
            await asyncio.to_thread(icloud.authenticate, interactive=False)
        except ICloudAuthError as exc:
            raise ICloudReauthRequired(ICLOUD_REAUTH_MESSAGE) from exc
        except Exception as exc:
            raise SyncError(
                f"Could not authenticate with iCloud: {sanitize_error(exc, 200)}"
            ) from exc

        logger.info("iCloud ready for synchronization.")
        return {"authenticated": True}

    async def _wait_for_gphotos_interactive_auth(self) -> None:
        if gphotos_interactive_auth_active():
            await asyncio.to_thread(wait_for_gphotos_interactive_auth, 310.0)

    async def ensure_gphotos(self) -> Dict[str, Any]:
        await self._wait_for_gphotos_interactive_auth()
        with self._lock:
            gphotos = self._gphotos
        if gphotos is not None and gphotos.is_authenticated:
            return {"authenticated": True}

        if gphotos is None:
            gphotos = self._create_gphotos()
            with self._lock:
                self._gphotos = gphotos

        try:
            await asyncio.to_thread(gphotos.authenticate, interactive=False)
        except GooglePhotosAuthError as exc:
            raise GooglePhotosReauthRequired(GPHOTOS_AUTH_MESSAGE) from exc
        except Exception as exc:
            raise SyncError(
                f"Could not authenticate with Google Photos: {sanitize_error(exc, 200)}"
            ) from exc

        logger.info("Google Photos ready for synchronization.")
        return {"authenticated": True}

    async def ensure_usb(self) -> Dict[str, Any]:
        usb = self.get_usb_manager()
        try:
            await asyncio.to_thread(usb.authenticate, interactive=False)
        except (UsbDeviceNotFoundError, UsbDeviceLockedError) as exc:
            raise UsbConnectionRequired(str(exc)) from exc
        except UsbTimeoutError as exc:
            raise UsbConnectionRequired(
                "Image Capture timed out. Unlock your iPhone and tap Trust if prompted."
            ) from exc
        except UsbError as exc:
            raise SyncError(
                f"USB device error: {sanitize_error(exc, 200)}"
            ) from exc
        except Exception as exc:
            raise SyncError(
                f"Could not connect to USB device: {sanitize_error(exc, 200)}"
            ) from exc
        logger.info("USB device ready for synchronization (%s).", usb.device_name or "USB")
        return {"authenticated": True, "device": usb.device_name}

    async def _disconnect_telegram(self) -> None:
        with self._lock:
            telegram = self._telegram
            self._telegram = None
        if telegram is None:
            return
        try:
            await telegram.disconnect()
        except Exception:
            pass

    # -- discovery / transfer -----------------------------------------
    async def discover_media(self, media_type: str) -> List[ICloudMediaItem]:
        with self._lock:
            icloud = self._icloud
        if icloud is None:
            await self.ensure_icloud()
            with self._lock:
                icloud = self._icloud
        if icloud is None:  # pragma: no cover - defensive
            raise ICloudReauthRequired(ICLOUD_REAUTH_MESSAGE)

        try:
            items = await asyncio.to_thread(
                icloud.discover_media, media_type=media_type, limit=None
            )
        except Exception as exc:
            message = sanitize_error(exc, 240)
            lowered = message.lower()
            if "auth" in lowered or "2fa" in lowered or "session" in lowered:
                raise ICloudReauthRequired(ICLOUD_REAUTH_MESSAGE) from exc
            raise SyncError(f"iCloud discovery failed: {message}") from exc
        return items

    async def discover_gphotos_media(
        self,
        media_type: str,
        after_date: Optional[_dt.datetime] = None,
    ) -> List[Any]:
        await self._wait_for_gphotos_interactive_auth()
        with self._lock:
            gphotos = self._gphotos
        if gphotos is None:
            await self.ensure_gphotos()
            with self._lock:
                gphotos = self._gphotos
        if gphotos is None:  # pragma: no cover - defensive
            raise GooglePhotosReauthRequired(GPHOTOS_AUTH_MESSAGE)

        try:
            kwargs: Dict[str, Any] = {"media_type": media_type, "limit": None}
            params = inspect.signature(gphotos.discover_media).parameters
            if "known_ids" in params:
                known_ids = set(self.tracker.get_successful_uuids(source_provider="gphotos"))
                known_ids |= set(self.tracker.get_successful_uuids())
                kwargs["known_ids"] = known_ids
            if "stop_after_known_streak" in params:
                kwargs["stop_after_known_streak"] = 0
            if after_date is not None and "after_date" in params:
                kwargs["after_date"] = after_date
            items = await asyncio.to_thread(gphotos.discover_media, **kwargs)
        except GooglePhotosAuthError as exc:
            raise GooglePhotosReauthRequired(GPHOTOS_AUTH_MESSAGE) from exc
        except Exception as exc:
            message = sanitize_error(exc, 240)
            raise SyncError(f"Google Photos discovery failed: {message}") from exc
        return items

    async def discover_new_gphotos_media(
        self,
        tracker: UploadTracker,
        media_type: str,
        limit: Optional[int] = None,
        after_date: Optional[_dt.datetime] = None,
    ) -> List[Any]:
        await self._wait_for_gphotos_interactive_auth()
        with self._lock:
            gphotos = self._gphotos
        if gphotos is None:
            await self.ensure_gphotos()
            with self._lock:
                gphotos = self._gphotos
        if gphotos is None:  # pragma: no cover - defensive
            raise GooglePhotosReauthRequired(GPHOTOS_AUTH_MESSAGE)

        try:
            kwargs: Dict[str, Any] = {
                "tracker": tracker,
                "media_type": media_type,
                "limit": limit,
            }
            if after_date is not None and "after_date" in inspect.signature(gphotos.discover_new_media).parameters:
                kwargs["after_date"] = after_date
            items = await asyncio.to_thread(gphotos.discover_new_media, **kwargs)
        except GooglePhotosAuthError as exc:
            raise GooglePhotosReauthRequired(GPHOTOS_AUTH_MESSAGE) from exc
        except Exception as exc:
            message = sanitize_error(exc, 240)
            raise SyncError(f"Google Photos discovery failed: {message}") from exc
        return items

    async def discover_usb_media(
        self, media_type: str, should_cancel: Optional[Callable[[], bool]] = None
    ) -> List[Any]:
        return await self.discover_new_usb_media(
            self.tracker, media_type, should_cancel=should_cancel
        )

    async def discover_new_usb_media(
        self,
        tracker: UploadTracker,
        media_type: str,
        limit: Optional[int] = None,
        should_cancel: Optional[Callable[[], bool]] = None,
    ) -> List[Any]:
        usb = self.get_usb_manager()
        try:
            return await asyncio.to_thread(
                usb.discover_new_media, tracker, media_type=media_type, limit=limit,
                should_cancel=should_cancel, keep_open=True,
            )
        except SourceCancelled:
            raise
        except (UsbDeviceNotFoundError, UsbDeviceLockedError) as exc:
            raise UsbConnectionRequired(str(exc)) from exc
        except UsbTimeoutError as exc:
            raise UsbConnectionRequired(
                "Image Capture timed out. Unlock your iPhone and tap Trust if prompted."
            ) from exc
        except Exception as exc:
            raise SyncError(
                f"Failed to scan USB device: {sanitize_error(exc, 200)}"
            ) from exc

    async def discover_new_media(
        self, tracker: UploadTracker, media_type: str, limit: Optional[int] = None
    ) -> List[ICloudMediaItem]:
        with self._lock:
            icloud = self._icloud
        if icloud is None:
            await self.ensure_icloud()
            with self._lock:
                icloud = self._icloud
        if icloud is None:  # pragma: no cover - defensive
            raise ICloudReauthRequired(ICLOUD_REAUTH_MESSAGE)

        try:
            items = await asyncio.to_thread(
                icloud.discover_new_media,
                tracker=tracker,
                media_type=media_type,
                limit=limit,
            )
        except Exception as exc:
            message = sanitize_error(exc, 240)
            lowered = message.lower()
            if "auth" in lowered or "2fa" in lowered or "session" in lowered:
                raise ICloudReauthRequired(ICLOUD_REAUTH_MESSAGE) from exc
            raise SyncError(f"iCloud discovery failed: {message}") from exc
        return items

    def _uploader(self, upload_mode: str) -> ICloudZeroStorageUploader:
        with self._lock:
            uploader = self._uploaders.get(upload_mode)
            if uploader is None:
                uploader = ICloudZeroStorageUploader(
                    tracker=self.tracker,
                    staging_dir=self.staging_dir,
                    upload_mode=upload_mode,
                )
                self._uploaders[upload_mode] = uploader
            return uploader

    def preview_item(self, item: ICloudMediaItem, upload_mode: str) -> Dict[str, Any]:
        return self._uploader(upload_mode).preview_item(item)

    async def upload_item(
        self,
        item: ICloudMediaItem,
        upload_mode: str,
        *,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        should_cancel: Optional[Callable[[], bool]] = None,
        sync_session_id: Optional[str] = None,
        attempt_number: int = 1,
        verify: bool = False,
    ) -> Dict[str, Any]:
        with self._lock:
            telegram = self._telegram
        if telegram is None:
            raise TelegramAuthRequired(TELEGRAM_AUTH_MESSAGE)
        upload_target = self._uploader(upload_mode)
        return await upload_target.stream_and_upload(
            item,
            telegram,
            progress_callback=progress_callback,
            should_cancel=should_cancel,
            sync_session_id=sync_session_id,
            attempt_number=attempt_number,
            verify=verify,
            strict_sha256_dedup=bool(getattr(item, "_strict_sha256_dedup", False)),
        )

    # -- status / shutdown --------------------------------------------
    def status(self) -> Dict[str, Any]:
        with self._lock:
            telegram = self._telegram
            icloud = self._icloud
            gphotos = self._gphotos
            usb = self._usb
            account = self._account
        return {
            "telegram_connected": bool(
                telegram is not None and telegram.client.is_connected()
            ),
            "telegram_account": account,
            "icloud_authenticated": bool(
                icloud is not None and icloud.is_authenticated
            ),
            "gphotos_authenticated": bool(
                gphotos is not None and gphotos.is_authenticated
            ),
            "usb_connected": bool(usb is not None and usb.is_authenticated),
            "usb_device": usb.device_name if usb is not None else None,
        }

    async def close(self) -> None:
        await self._disconnect_telegram()
        with self._lock:
            icloud = self._icloud
            self._icloud = None
            gphotos = self._gphotos
            self._gphotos = None
            usb = self._usb
            self._usb = None
        if icloud is not None:
            try:
                await asyncio.to_thread(icloud.close)
            except Exception:
                pass
        if gphotos is not None:
            try:
                await asyncio.to_thread(gphotos.close)
            except Exception:
                pass
        if usb is not None:
            try:
                await asyncio.to_thread(usb.close)
            except Exception:
                pass

    async def release_idle_resources(self) -> None:
        """Release source sessions between sync runs."""
        with self._lock:
            gphotos = self._gphotos
            usb = self._usb
        if usb is not None:
            await asyncio.to_thread(usb.close)
        if gphotos is not None and hasattr(gphotos, "close_browser"):
            try:
                await asyncio.to_thread(gphotos.close_browser)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Coordinator
# ---------------------------------------------------------------------------
class SyncCoordinator:
    """Owns the only sync session and the only engine instance."""

    def __init__(
        self,
        engine: DayVaultEngine,
        tracker: UploadTracker,
        settings: SettingsStore,
        events: EventBus,
        monitor: Optional[SystemMonitor] = None,
        notifier: Optional[Notifier] = None,
        staging_dir=None,
        *,
        sleep: Optional[Callable[[float], Any]] = None,
        monotonic: Optional[Callable[[], float]] = None,
        jitter: Optional[Callable[[float, float], float]] = None,
        pause_poll_seconds: float = 1.0,
    ):
        self.engine = engine
        self.tracker = tracker
        self.settings = settings
        self.events = events
        self.monitor = monitor or SystemMonitor()
        self.notifier = notifier or Notifier()
        self.staging_dir = staging_dir or getattr(engine, "staging_dir", None)
        self._sleep = sleep or asyncio.sleep
        self._monotonic = monotonic or time.monotonic
        self._jitter = jitter or random.uniform
        self.pause_poll_seconds = max(0.05, float(pause_poll_seconds))

        self._status_lock = threading.RLock()
        self._task: Optional[asyncio.Task] = None
        self._cancel_requested = False
        self._pause_requested = False
        self._pause_reason: Optional[str] = None
        self._status: Dict[str, Any] = self._blank_status()

    # ------------------------------------------------------------------
    # Status helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _blank_status() -> Dict[str, Any]:
        return {
            "state": SyncState.IDLE,
            "active": False,
            "trigger": None,
            "session_id": None,
            "started_at": None,
            "finished_at": None,
            "duration_seconds": None,
            "current_item": None,
            "items_discovered": 0,
            "items_pending": 0,
            "items_processed": 0,
            "items_uploaded": 0,
            "items_skipped": 0,
            "items_failed": 0,
            "bytes_transferred": 0,
            "overall_percent": 0.0,
            "paused": False,
            "pause_reason": None,
            "cancel_requested": False,
            "last_error": None,
            "auth_required": None,
            "report": None,
        }

    def _update_status(self, **changes: Any) -> None:
        with self._status_lock:
            self._status.update(changes)

    def _current_status(self) -> Dict[str, Any]:
        with self._status_lock:
            return dict(self._status)

    def snapshot(self) -> Dict[str, Any]:
        with self._status_lock:
            status = dict(self._status)
            if isinstance(status.get("current_item"), dict):
                status["current_item"] = dict(status["current_item"])
        status["active"] = self.is_running()
        try:
            status["engine"] = self.engine.status()
        except Exception:
            status["engine"] = {
                "telegram_connected": False,
                "telegram_account": None,
                "icloud_authenticated": False,
            }
        return status

    def is_running(self) -> bool:
        task = self._task
        return task is not None and not task.done()

    @property
    def cancel_requested(self) -> bool:
        return self._cancel_requested

    # ------------------------------------------------------------------
    # Public controls
    # ------------------------------------------------------------------
    async def request_start(self, trigger: str = "manual", retry_only: bool = False) -> Dict[str, Any]:
        """
        Start a sync session in the background and return immediately.

        Raises SyncBusyError when another session is active.
        """
        if self.is_running():
            raise SyncBusyError("A synchronization session is already running.")
        self._cancel_requested = False
        self._pause_requested = False
        self._pause_reason = None
        self._task = asyncio.create_task(self._run(trigger=trigger, retry_only=retry_only))
        return self.snapshot()

    async def wait(self) -> None:
        task = self._task
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:  # pragma: no cover - shutdown path
                pass

    def request_cancel(self) -> bool:
        if not self.is_running():
            return False
        self._cancel_requested = True
        self._pause_requested = False
        self._set_state(SyncState.CANCELLING, paused=False, pause_reason=None)
        self.events.publish(
            "sync_cancel_requested",
            {"message": "Cancelling after the current step."},
            level="warning",
        )
        return True

    def request_pause(self) -> bool:
        if not self.is_running() or self._pause_requested:
            return False
        self._pause_requested = True
        self._pause_reason = "manual"
        self._set_state(SyncState.PAUSING, paused=False, pause_reason="manual")
        self.events.publish(
            "sync_pausing",
            {"message": "Pausing after the current item."},
            level="info",
        )
        return True

    def resume(self) -> bool:
        if not self._pause_requested and not self._current_status().get("paused"):
            return False
        self._pause_requested = False
        self._pause_reason = None
        self._set_state(SyncState.RUNNING, paused=False, pause_reason=None)
        self.events.publish("sync_resumed", {"message": "Resuming synchronization."})
        return True

    def _set_state(self, state: str, **changes: Any) -> None:
        self._update_status(state=state, **changes)
        payload = {"state": state}
        payload.update({key: value for key, value in changes.items() if value is not None})
        self.events.publish("sync_state", payload)

    def _check_cancel(self) -> None:
        if self._cancel_requested:
            raise ICloudCancelled("Cancelled by user.")

    def _pause_session(self, reason: str, message: str) -> None:
        self._pause_requested = True
        self._pause_reason = reason
        self._set_state(SyncState.PAUSED, paused=True, pause_reason=reason)
        self.events.publish("sync_paused", {"reason": reason, "message": message}, level="warning")

    def _resume_from_auto(self) -> None:
        self._pause_requested = False
        self._pause_reason = None
        self._set_state(SyncState.RUNNING, paused=False, pause_reason=None)
        self.events.publish("sync_resumed", {"message": "Conditions recovered; resuming."})

    async def _wait_if_paused(self, settings: Dict[str, Any]) -> None:
        while self._pause_requested:
            self._check_cancel()
            if self._pause_reason in ("battery", "power") and settings.get("resume_on_ac"):
                try:
                    power = self.monitor.get_power_status()
                    if power.source == "AC":
                        self._resume_from_auto()
                        return
                except Exception:
                    pass
            if self._pause_reason == "network":
                try:
                    if self.monitor.get_network_status(force=True) == "online":
                        self._resume_from_auto()
                        return
                except Exception:
                    pass
            await self._sleep(self.pause_poll_seconds)
            self._check_cancel()

    # ------------------------------------------------------------------
    # Main session
    # ------------------------------------------------------------------
    async def _run(self, trigger: str, retry_only: bool = False) -> None:
        started = self._monotonic()
        started_at = _dt.datetime.now(_dt.timezone.utc).isoformat()
        session_id = _new_session_id()
        settings = self.settings.get()
        media_type = settings.get("media_type", "all")
        media_source = settings.get("media_source", "icloud")
        if media_source not in ("icloud", "gphotos", "usb", "both"):
            media_source = "icloud"
        use_icloud = media_source in ("icloud", "both")
        use_gphotos = media_source in ("gphotos", "both")
        use_usb = media_source == "usb"
        upload_mode = "preview" if use_usb else settings.get("upload_mode", "preview")
        if trigger == USB_PLUG_IN_TRIGGER and (
            not use_usb
            or not settings.get("auto_sync_enabled")
            or settings.get("automation_paused")
            or settings.get("schedule") == "disabled"
        ):
            return
        strict_dedup = bool(settings.get("strict_sha256_dedup", True))
        dry_run = bool(settings.get("dry_run"))
        max_retries = int(settings.get("max_retries", 3) or 0)
        max_items = int(settings.get("max_items_per_session", 0) or 0)

        failures: List[Dict[str, str]] = []
        status = "failed"
        error_message: Optional[str] = None
        auth_required: Optional[str] = None
        items_uploaded = 0
        items_skipped = 0
        items_failed = 0
        items_processed = 0
        bytes_transferred = 0
        discovered = 0
        pending = 0
        consecutive_failures = 0

        self._update_status(
            state=SyncState.PREPARING,
            active=True,
            trigger=trigger,
            session_id=session_id,
            started_at=started_at,
            finished_at=None,
            duration_seconds=None,
            current_item=None,
            items_discovered=0,
            items_pending=0,
            items_processed=0,
            items_uploaded=0,
            items_skipped=0,
            items_failed=0,
            bytes_transferred=0,
            overall_percent=0.0,
            paused=False,
            pause_reason=None,
            cancel_requested=False,
            last_error=None,
            auth_required=None,
            report=None,
        )
        self.events.publish(
            "sync_started",
            {
                "session_id": session_id,
                "trigger": trigger,
                "mode": upload_mode,
                "media_type": media_type,
                "dry_run": dry_run,
                "retry_only": retry_only,
            },
        )

        try:
            self.tracker.create_sync_session(
                session_id, trigger, upload_mode, media_type, started_at=started_at
            )

            self._check_cancel()
            block = self._environment_block(settings)
            if block is not None and not dry_run:
                _, reason, message = block
                error_message = message
                status = "skipped"
                self.events.publish(
                    "sync_skipped", {"reason": reason, "message": message}, level="warning"
                )
            else:
                if not dry_run:
                    self.events.publish(
                        "sync_preflight", {"step": "telegram", "message": "Connecting to Telegram…"}
                    )
                    await self.engine.ensure_telegram()
                if use_icloud:
                    self.events.publish(
                        "sync_preflight", {"step": "icloud", "message": "Connecting to iCloud…"}
                    )
                    await self.engine.ensure_icloud()
                if use_gphotos:
                    self.events.publish(
                        "sync_preflight", {"step": "gphotos", "message": "Connecting to Google Photos…"}
                    )
                    await self.engine.ensure_gphotos()

                self._check_cancel()
                self._set_state(SyncState.RUNNING)
                inventory: List[Any] = []
                is_realtime = trigger in ("realtime", "fsevents")
                if use_icloud:
                    self.events.publish(
                        "sync_preflight",
                        {"step": "inventory", "message": "Scanning iCloud Photos…"},
                    )
                    if is_realtime and hasattr(self.engine, "discover_new_media"):
                        icloud_items = await self.engine.discover_new_media(
                            self.tracker, media_type, limit=max_items if max_items > 0 else 50
                        )
                    else:
                        icloud_items = await self.engine.discover_media(media_type)
                    if strict_dedup and media_source == "both":
                        for it in icloud_items:
                            setattr(it, "_strict_sha256_dedup", True)
                    inventory.extend(icloud_items)

                if use_gphotos:
                    gphotos_include_older = bool(settings.get("gphotos_include_older", False))
                    gphotos_after_date: Optional[_dt.datetime] = None
                    if not gphotos_include_older and not retry_only:
                        try:
                            gphotos_after_date = parse_sync_after(settings.get("gphotos_sync_after"))
                        except Exception:
                            gphotos_after_date = None
                        if gphotos_after_date is None:
                            baseline_iso = _utc_now()
                            try:
                                settings = self.settings.update({"gphotos_sync_after": baseline_iso})
                            except Exception:
                                pass
                            gphotos_after_date = parse_sync_after(baseline_iso)

                    self.events.publish(
                        "sync_preflight",
                        {"step": "inventory", "message": "Scanning Google Photos (append-only)…"},
                    )
                    if is_realtime and hasattr(self.engine, "discover_new_gphotos_media"):
                        fn = self.engine.discover_new_gphotos_media
                        if gphotos_after_date is not None and "after_date" in inspect.signature(fn).parameters:
                            gphotos_items = await fn(
                                self.tracker,
                                media_type,
                                limit=max_items if max_items > 0 else 50,
                                after_date=gphotos_after_date,
                            )
                        else:
                            gphotos_items = await fn(
                                self.tracker, media_type, limit=max_items if max_items > 0 else 50
                            )
                    else:
                        fn = self.engine.discover_gphotos_media
                        if gphotos_after_date is not None and "after_date" in inspect.signature(fn).parameters:
                            gphotos_items = await fn(media_type, after_date=gphotos_after_date)
                        else:
                            gphotos_items = await fn(media_type)
                    if gphotos_after_date is not None and not retry_only:
                        filtered_gp: List[Any] = []
                        for it in gphotos_items:
                            created = getattr(it, "created", None)
                            if created is None:
                                continue
                            created_utc = (
                                created.replace(tzinfo=_dt.timezone.utc)
                                if created.tzinfo is None
                                else created.astimezone(_dt.timezone.utc)
                            )
                            if created_utc >= gphotos_after_date:
                                filtered_gp.append(it)
                        gphotos_items = filtered_gp
                    if strict_dedup:
                        for it in gphotos_items:
                            setattr(it, "_strict_sha256_dedup", True)
                    inventory.extend(gphotos_items)

                if use_usb:
                    self.events.publish(
                        "sync_preflight",
                        {
                            "step": "inventory",
                            "message": "Loading the USB catalog. Unlock your iPhone and tap Trust if prompted.",
                        },
                    )
                    if (
                        is_realtime and trigger != USB_PLUG_IN_TRIGGER
                        and hasattr(self.engine, "discover_new_usb_media")
                    ):
                        usb_items = await self.engine.discover_new_usb_media(
                            self.tracker, media_type, limit=max_items if max_items > 0 else 50,
                            should_cancel=lambda: self._cancel_requested,
                        )
                    else:
                        usb_items = await self.engine.discover_usb_media(
                            media_type, should_cancel=lambda: self._cancel_requested
                        )
                    if strict_dedup:
                        for it in usb_items:
                            setattr(it, "_strict_sha256_dedup", True)
                    inventory.extend(usb_items)

                inventory = [item for item in inventory if getattr(item, "id", None)]
                inventory.sort(key=_created_sort_key, reverse=True)
                discovered = len(inventory)

                candidates, skipped = self._select_candidates(
                    inventory, settings, retry_only=retry_only
                )
                items_skipped = skipped
                if max_items > 0:
                    candidates = candidates[:max_items]
                pending = len(candidates)
                self._update_status(
                    items_discovered=discovered,
                    items_pending=pending,
                    items_skipped=items_skipped,
                )
                self.events.publish(
                    "sync_inventory",
                    {
                        "discovered": discovered,
                        "pending": pending,
                        "skipped": items_skipped,
                    },
                )

                if dry_run:
                    for index, item in enumerate(candidates, start=1):
                        self._check_cancel()
                        preview = self.engine.preview_item(item, upload_mode)
                        preview["index"] = index
                        preview["total"] = pending
                        self.events.publish("sync_preview_item", preview)
                        items_processed += 1
                    status = "completed"
                else:
                    for index, item in enumerate(candidates, start=1):
                        await self._wait_if_paused(settings)
                        self._check_cancel()

                        block = self._environment_block(settings)
                        if block is not None:
                            _, reason, message = block
                            self._pause_session(reason, message)
                            await self._wait_if_paused(settings)
                            self._check_cancel()

                        self._prepare_disk(item, settings)
                        self._update_status(
                            current_item={
                                "id": item.id,
                                "filename": sanitize_filename(item.filename),
                                "media_type": "video" if item.is_video else "photo",
                                "size_bytes": int(item.size or 0),
                                "index": index,
                                "total": pending,
                                "stage": "starting",
                                "percent": 0.0,
                            },
                        )
                        self.events.publish(
                            "sync_item_started",
                            {
                                "index": index,
                                "total": pending,
                                "filename": sanitize_filename(item.filename),
                                "media_type": "video" if item.is_video else "photo",
                                "size_bytes": int(item.size or 0),
                            },
                        )

                        try:
                            result = await self._upload_with_retries(
                                item,
                                settings,
                                upload_mode=upload_mode,
                                session_id=session_id,
                                max_retries=max_retries,
                            )
                        except (TelegramAuthRequired, ICloudReauthRequired, GooglePhotosReauthRequired, UsbConnectionRequired):
                            raise
                        except SyncError as exc:
                            items_failed += 1
                            consecutive_failures += 1
                            message = sanitize_error(exc, 300)
                            failures.append(
                                {"filename": sanitize_filename(item.filename), "error": message}
                            )
                            self._update_status(last_error=message)
                            self.events.publish(
                                "sync_item_failed",
                                {
                                    "filename": sanitize_filename(item.filename),
                                    "error": message,
                                    "will_retry": False,
                                },
                                level="error",
                            )
                            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                                error_message = (
                                    f"Stopped after {consecutive_failures} consecutive failures."
                                )
                                self.events.publish(
                                    "sync_aborted",
                                    {"message": error_message},
                                    level="warning",
                                )
                                break
                        else:
                            consecutive_failures = 0
                            if result.get("status") == "skipped":
                                items_skipped += 1
                            else:
                                items_uploaded += 1
                                size = int(result.get("size_bytes") or item.size or 0)
                                bytes_transferred += size
                                self.events.publish(
                                    "sync_item_completed",
                                    {
                                        "filename": sanitize_filename(item.filename),
                                        "status": result.get("status"),
                                        "telegram_message_id": result.get("telegram_message_id"),
                                        "size_bytes": size,
                                        "verified": result.get("status") in ("verified", "verified_preview"),
                                    },
                                    level="success",
                                )
                        finally:
                            items_processed += 1
                            progress = (
                                round(items_processed / pending * 100, 1) if pending else 100.0
                            )
                            self._update_status(
                                items_processed=items_processed,
                                items_uploaded=items_uploaded,
                                items_skipped=items_skipped,
                                items_failed=items_failed,
                                bytes_transferred=bytes_transferred,
                                overall_percent=progress,
                                current_item=None,
                            )

                    if error_message is not None:
                        status = "failed" if items_uploaded == 0 else "completed_with_errors"
                    elif items_failed:
                        status = "completed_with_errors"
                    else:
                        status = "completed"

        except (ICloudCancelled, GooglePhotosCancelled, SourceCancelled):
            status = "cancelled"
            error_message = "Cancelled by user."
            self.events.publish(
                "sync_cancelled", {"message": "Synchronization cancelled."}, level="warning"
            )
        except TelegramAuthRequired as exc:
            status = "failed"
            auth_required = "telegram"
            error_message = str(exc)
            self.events.publish(
                "auth_required",
                {
                    "provider": "telegram",
                    "message": str(exc),
                    "action": "dayvault auth",
                },
                level="error",
            )
        except ICloudReauthRequired as exc:
            status = "failed"
            auth_required = "icloud"
            error_message = str(exc)
            self.events.publish(
                "auth_required",
                {
                    "provider": "icloud",
                    "message": str(exc),
                    "action": "dayvault icloud-auth",
                },
                level="error",
            )
        except GooglePhotosReauthRequired as exc:
            status = "failed"
            auth_required = "gphotos"
            error_message = str(exc)
            self.events.publish(
                "auth_required",
                {
                    "provider": "gphotos",
                    "message": str(exc),
                    "action": "dayvault gphotos-auth",
                },
                level="error",
            )
        except UsbConnectionRequired as exc:
            status = "failed"
            auth_required = "usb"
            error_message = str(exc)
            self.events.publish(
                "auth_required",
                {
                    "provider": "usb",
                    "message": str(exc),
                    "action": "Connect and unlock your iPhone via USB",
                },
                level="warning",
            )
        except SyncError as exc:
            status = "failed"
            error_message = sanitize_error(exc, 300)
        except Exception as exc:  # pragma: no cover - unexpected orchestration error
            logger.exception("Unexpected synchronization failure")
            status = "failed"
            error_message = sanitize_error(exc, 300)
        finally:
            duration = max(0.0, self._monotonic() - started)
            finished_at = _utc_now()
            report = self._build_report(
                status=status,
                trigger=trigger,
                session_id=session_id,
                duration=duration,
                discovered=discovered,
                pending=pending,
                uploaded=items_uploaded,
                skipped=items_skipped,
                failed=items_failed,
                bytes_transferred=bytes_transferred,
                failures=failures,
                error=error_message,
                dry_run=dry_run,
            )

            try:
                self.tracker.finish_sync_session(
                    session_id,
                    status=status,
                    ended_at=finished_at,
                    items_discovered=discovered,
                    items_uploaded=items_uploaded,
                    items_skipped=items_skipped,
                    items_failed=items_failed,
                    bytes_transferred=bytes_transferred,
                    error=error_message,
                    report_text=report,
                )
            except Exception:  # pragma: no cover - ledger best effort
                logger.warning("Could not finalize sync session %s", session_id)

            final_state = {
                "completed": SyncState.COMPLETED,
                "completed_with_errors": SyncState.COMPLETED,
                "failed": SyncState.FAILED,
                "cancelled": SyncState.CANCELLED,
                "skipped": SyncState.IDLE,
            }.get(status, SyncState.FAILED)

            self._update_status(
                state=final_state,
                active=False,
                finished_at=finished_at,
                duration_seconds=round(duration, 3),
                items_discovered=discovered,
                items_pending=pending,
                items_processed=items_processed,
                items_uploaded=items_uploaded,
                items_skipped=items_skipped,
                items_failed=items_failed,
                bytes_transferred=bytes_transferred,
                overall_percent=100.0 if status != "failed" else self._current_status().get("overall_percent", 0.0),
                current_item=None,
                paused=False,
                pause_reason=None,
                cancel_requested=False,
                last_error=error_message,
                auth_required=auth_required,
                report=report,
                last_status=status,
            )
            events_payload = {
                "session_id": session_id,
                "status": status,
                "state": final_state,
                "duration_seconds": round(duration, 3),
                "items_uploaded": items_uploaded,
                "items_skipped": items_skipped,
                "items_failed": items_failed,
                "bytes_transferred": bytes_transferred,
                "report": report,
                "error": error_message,
            }
            if status in ("completed", "completed_with_errors"):
                self.events.publish("sync_completed", events_payload, level="success")
            elif status == "cancelled":
                self.events.publish("sync_finished", events_payload, level="warning")
            elif status == "skipped":
                self.events.publish("sync_finished", events_payload, level="warning")
            else:
                self.events.publish("sync_failed", events_payload, level="error")

            await self._notify(status, settings, items_uploaded, items_failed, error_message)
            if hasattr(self.engine, "release_idle_resources"):
                try:
                    await self.engine.release_idle_resources()
                except Exception:
                    pass
            logger.info(
                "Sync %s finished with status=%s uploaded=%d skipped=%d failed=%d",
                session_id,
                status,
                items_uploaded,
                items_skipped,
                items_failed,
            )

    # ------------------------------------------------------------------
    # Session helpers
    # ------------------------------------------------------------------
    def _select_candidates(
        self,
        inventory: List[ICloudMediaItem],
        settings: Dict[str, Any],
        retry_only: bool,
    ) -> Tuple[List[ICloudMediaItem], int]:
        max_retries = int(settings.get("max_retries", 3) or 0)
        successful = self.tracker.get_successful_uuids()
        exhausted = self.tracker.get_retry_excluded_uuids(max_retries)

        if retry_only:
            eligible_rows = self.tracker.get_eligible_failed(max_retries)
            wanted = {row.get("uuid") for row in eligible_rows if row.get("uuid")}
            selected: List[ICloudMediaItem] = []
            skipped = 0
            for item in inventory:
                if item.id in wanted:
                    selected.append(item)
                else:
                    skipped += 1
            return selected, skipped

        selected = []
        skipped = 0
        for item in inventory:
            if item.id in successful or item.id in exhausted:
                skipped += 1
                continue
            selected.append(item)
        return selected, skipped

    def _environment_block(
        self, settings: Dict[str, Any]
    ) -> Optional[Tuple[str, str, str]]:
        """Return ``(kind, reason, message)`` when the environment forbids a run."""
        try:
            power = self.monitor.get_power_status()
            should_pause, reason = evaluate_power_policy(power, settings)
            if should_pause:
                return "power", "power", reason or "Power conditions require a pause."
        except Exception:
            pass

        try:
            network = self.monitor.get_network_status()
            if network == "offline":
                return (
                    "network",
                    "network",
                    "No network connection. Synchronization will resume when online.",
                )
        except Exception:
            pass
        return None

    def _prepare_disk(self, item: ICloudMediaItem, settings: Dict[str, Any]) -> None:
        if self.staging_dir is None:
            return
        margin = int(settings.get("storage_safety_margin_mb", 500) or 0)
        try:
            ok, disk = self.monitor.has_space_for(
                self.staging_dir, int(item.size or 0), margin_mb=margin
            )
        except Exception:
            return
        if not ok:
            free = disk.get("free_bytes")
            if free is None:
                detail = "free disk space could not be determined"
            else:
                detail = f"{_format_bytes(int(free))} available"
            raise SyncError(
                "Not enough free disk space for the next transient download "
                f"({detail})."
            )

    async def _upload_with_retries(
        self,
        item: ICloudMediaItem,
        settings: Dict[str, Any],
        *,
        upload_mode: str,
        session_id: str,
        max_retries: int,
    ) -> Dict[str, Any]:
        attempt = 1
        base_delay = int(settings.get("retry_delay_seconds", 30) or 30)
        verify = (
            getattr(item, "source_provider", None) == "usb"
            or bool(settings.get("verify_after_upload", False))
        )

        while True:
            self._check_cancel()
            try:
                return await self.engine.upload_item(
                    item,
                    upload_mode,
                    progress_callback=self._on_progress,
                    should_cancel=lambda: self._cancel_requested,
                    sync_session_id=session_id,
                    attempt_number=attempt,
                    verify=verify,
                )
            except (ICloudCancelled, GooglePhotosCancelled, SourceCancelled):
                raise
            except (UsbDeviceLockedError, UsbDeviceNotFoundError) as exc:
                raise UsbConnectionRequired(str(exc)) from exc
            except (TelegramAuthRequired, ICloudReauthRequired, GooglePhotosReauthRequired):
                raise
            except FloodWaitError as exc:
                wait_seconds = max(1, int(getattr(exc, "seconds", 0) or 0))
                self.events.publish(
                    "retry_wait",
                    {
                        "filename": sanitize_filename(item.filename),
                        "seconds": wait_seconds,
                        "reason": "telegram_flood_wait",
                    },
                    level="warning",
                )
                await self._sleep_cancellable(float(wait_seconds))
            except Exception as exc:
                if attempt > max_retries:
                    raise SyncError(sanitize_error(exc, 300)) from exc
                delay = float(base_delay) * (2 ** (attempt - 1))
                delay += self._jitter(0.0, max(1.0, delay * 0.25))
                self.events.publish(
                    "sync_item_retry",
                    {
                        "filename": sanitize_filename(item.filename),
                        "attempt": attempt,
                        "max_attempts": max_retries + 1,
                        "delay_seconds": round(delay, 1),
                        "error": sanitize_error(exc, 200),
                    },
                    level="warning",
                )
                await self._sleep_cancellable(delay)
                attempt += 1

    async def _sleep_cancellable(self, seconds: float) -> None:
        remaining = float(seconds)
        while remaining > 0:
            self._check_cancel()
            step = min(remaining, 1.0)
            await self._sleep(step)
            remaining -= step
        self._check_cancel()

    def _on_progress(self, payload: Dict[str, Any]) -> None:
        """Progress callback from the uploader (possibly a worker thread)."""
        if not isinstance(payload, dict):
            return
        stage = str(payload.get("stage") or "progress")
        filename = payload.get("filename")
        if filename:
            filename = sanitize_filename(filename)
        percent = payload.get("percent")
        if isinstance(percent, (int, float)):
            percent = round(float(percent), 1)

        with self._status_lock:
            current = self._status.get("current_item")
            if isinstance(current, dict):
                current = dict(current)
                if filename:
                    current["filename"] = filename
                current["stage"] = stage
                if percent is not None:
                    current["percent"] = percent
                if payload.get("bytes_transferred") is not None:
                    current["bytes_transferred"] = int(payload["bytes_transferred"])
                if payload.get("total_bytes") is not None:
                    current["total_bytes"] = int(payload["total_bytes"])
                self._status["current_item"] = current

        event_data = {
            "stage": stage,
            "filename": filename,
            "percent": percent,
            "bytes_transferred": payload.get("bytes_transferred"),
            "total_bytes": payload.get("total_bytes"),
            "telegram_message_id": payload.get("telegram_message_id"),
            "cleanup_verified": (
                payload.get("verified") if stage == "cleanup" else None
            ),
        }
        self.events.publish("sync_progress", event_data)

    def _build_report(
        self,
        *,
        status: str,
        trigger: str,
        session_id: str,
        duration: float,
        discovered: int,
        pending: int,
        uploaded: int,
        skipped: int,
        failed: int,
        bytes_transferred: int,
        failures: List[Dict[str, str]],
        error: Optional[str],
        dry_run: bool,
    ) -> str:
        lines = [
            "DayVault Sync Report",
            f"Session: {session_id}",
            f"Trigger: {trigger}",
            f"Status: {status}",
            f"Duration: {_duration_text(duration)}",
            f"Discovered: {discovered}",
            f"Pending at start: {pending}",
        ]
        if dry_run:
            lines.append(f"Dry run: {pending} item(s) would be uploaded. No data transmitted.")
        else:
            lines.append(
                f"Uploaded: {uploaded} ({_format_bytes(bytes_transferred)})"
            )
            lines.append(f"Skipped: {skipped}")
            lines.append(f"Failed: {failed}")
        if error:
            lines.append(f"Note: {sanitize_text(error, 300)}")
        if failures:
            lines.append("Failures:")
            for failure in failures[:MAX_REPORT_FAILURES]:
                lines.append(
                    f"  - {failure['filename']}: {sanitize_text(failure['error'], 200)}"
                )
            if len(failures) > MAX_REPORT_FAILURES:
                lines.append(f"  … and {len(failures) - MAX_REPORT_FAILURES} more")
        return "\n".join(lines)

    async def _notify(
        self,
        status: str,
        settings: Dict[str, Any],
        uploaded: int,
        failed: int,
        error: Optional[str],
    ) -> None:
        if not settings.get("notifications_enabled", True):
            return
        if settings.get("dry_run"):
            return
        try:
            if status in ("completed", "completed_with_errors") and settings.get(
                "notify_on_complete", True
            ):
                message = f"Uploaded {uploaded} item(s)."
                if failed:
                    message += f" {failed} failed."
                await asyncio.to_thread(self.notifier.send, "DayVault backup complete", message)
            elif status == "failed" and settings.get("notify_on_failure", True):
                await asyncio.to_thread(
                    self.notifier.send,
                    "DayVault backup failed",
                    sanitize_text(error or "Synchronization failed.", 200),
                )
        except Exception:
            logger.debug("Notification delivery failed", exc_info=True)


def _format_bytes(value: int) -> str:
    size = float(max(0, int(value)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"
