"""
dayvault.web_server
~~~~~~~~~~~~~~~~~~~
Loopback-only HTTP server for the DayVault dashboard.

Security posture:
- Binds only to 127.0.0.1.
- Validates the Host header to block DNS rebinding.
- Validates Origin / Sec-Fetch-Site for state-changing requests.
- Requires ``application/json`` for JSON mutation bodies and caps them at 1 MB.
- Sends a strict Content-Security-Policy and never embeds secrets in responses.
- Serves a dependency-free static dashboard (no CDN, no build step).

The server runs in a background thread. All asyncio work (starting a sync,
refreshing inventory) is scheduled onto the main event loop with
``asyncio.run_coroutine_threadsafe``.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import errno
try:
    import fcntl
except ImportError:
    fcntl = None
import json
import logging
import os
import platform
import queue
import stat
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from dayvault import __version__
from dayvault.backfill import BackfillBusyError, BackfillRunner
from dayvault.events import EventBus, format_heartbeat, format_retry
from dayvault.fetch import (
    FetchError,
    FetchNotFoundError,
    FetchUnavailableError,
    MediaFetcher,
)
from dayvault.gallery import GalleryRepository
from dayvault.preview import PreviewCache
from dayvault.restore import (
    RestoreBusyError,
    RestoreNotFoundError,
    RestoreUnavailableError,
)
from dayvault.security import is_loopback_host, sanitize_error, sanitize_filename, sanitize_text
from dayvault.settings import SettingsError, SettingsStore, SettingsValidationError
from dayvault.tracker import UploadTracker
from dayvault.web_auth import (
    ICloudWebAuthManager,
    TelegramWebAuthManager,
    icloud_readiness,
    telegram_readiness,
)

logger = logging.getLogger("dayvault.web")

MAX_BODY_BYTES = 1024 * 1024
MAX_SSE_CLIENTS = 16
SSE_HEARTBEAT_SECONDS = 15
SYSTEM_CACHE_SECONDS = 4.0
STATIC_DIR = Path(__file__).resolve().parent / "static"

STATIC_FILES: Dict[str, Tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/static/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/motion-tokens.css": ("motion-tokens.css", "text/css; charset=utf-8"),
    "/static/motion-tokens.css": ("motion-tokens.css", "text/css; charset=utf-8"),
    "/motion-components.css": ("motion-components.css", "text/css; charset=utf-8"),
    "/static/motion-components.css": ("motion-components.css", "text/css; charset=utf-8"),
    "/motion-responsive.css": ("motion-responsive.css", "text/css; charset=utf-8"),
    "/static/motion-responsive.css": ("motion-responsive.css", "text/css; charset=utf-8"),
    "/motion-engine.js": ("motion-engine.js", "text/javascript; charset=utf-8"),
    "/static/motion-engine.js": ("motion-engine.js", "text/javascript; charset=utf-8"),
    "/motion-interactions.js": ("motion-interactions.js", "text/javascript; charset=utf-8"),
    "/static/motion-interactions.js": ("motion-interactions.js", "text/javascript; charset=utf-8"),
    "/motion-scroll.js": ("motion-scroll.js", "text/javascript; charset=utf-8"),
    "/static/motion-scroll.js": ("motion-scroll.js", "text/javascript; charset=utf-8"),
    "/motion-navigation.js": ("motion-navigation.js", "text/javascript; charset=utf-8"),
    "/static/motion-navigation.js": ("motion-navigation.js", "text/javascript; charset=utf-8"),
    "/motion-feedback.js": ("motion-feedback.js", "text/javascript; charset=utf-8"),
    "/static/motion-feedback.js": ("motion-feedback.js", "text/javascript; charset=utf-8"),
    "/gallery.css": ("gallery.css", "text/css; charset=utf-8"),
    "/static/gallery.css": ("gallery.css", "text/css; charset=utf-8"),
    "/gallery-timeline.js": ("gallery-timeline.js", "text/javascript; charset=utf-8"),
    "/static/gallery-timeline.js": ("gallery-timeline.js", "text/javascript; charset=utf-8"),
    "/gallery-lightbox.js": ("gallery-lightbox.js", "text/javascript; charset=utf-8"),
    "/static/gallery-lightbox.js": ("gallery-lightbox.js", "text/javascript; charset=utf-8"),
    "/gallery.js": ("gallery.js", "text/javascript; charset=utf-8"),
    "/static/gallery.js": ("gallery.js", "text/javascript; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/static/favicon.svg": ("favicon.svg", "image/svg+xml"),
}

UPLOAD_FILTERS = {"all", "photo", "photos", "video", "videos", "uploaded", "failed", "verified"}
UPLOAD_SORTS = {"newest", "oldest"}

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
        "media-src 'self' blob:; "
        "connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}


class InstanceLockError(Exception):
    """Raised when another DayVault web process already holds the lock."""


class InstanceLock:
    """Process-wide advisory lock implemented with ``flock``."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self._fd: Optional[int] = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(fd)
                raise InstanceLockError(
                    "Another DayVault web process is already running."
                ) from exc
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self._fd = fd

    def release(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


class RequestError(Exception):
    """Internal HTTP error with a safe client-facing message."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)
        self.message = message


class WebApp:
    """Shared application context for request handlers."""

    def __init__(
        self,
        *,
        tracker: UploadTracker,
        settings: SettingsStore,
        events: EventBus,
        coordinator,
        scheduler=None,
        monitor,
        notifier=None,
        staging_dir: str | Path,
        restore=None,
        engine=None,
        watcher=None,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        static_dir: Optional[str | Path] = None,
        version: str = __version__,
        demo: bool = False,
        demo_dir: Optional[str | Path] = None,
        demo_cache_dir: Optional[str | Path] = None,
        thumbs=None,
        preview_cache=None,
    ):
        self.tracker = tracker
        self.settings = settings
        self.events = events
        self.coordinator = coordinator
        self.scheduler = scheduler
        self.monitor = monitor
        self.notifier = notifier
        self.staging_dir = Path(staging_dir)
        self.restore = restore
        self.engine = engine
        self.watcher = watcher
        self.loop = loop
        self.static_dir = Path(static_dir or STATIC_DIR)
        self.version = version
        self.demo = bool(demo)
        self.demo_dir = Path(demo_dir) if demo_dir else None
        self.demo_cache_dir = Path(demo_cache_dir) if demo_cache_dir else None
        self._thumbs = thumbs
        self._preview_cache = preview_cache
        self._media_fetcher = None
        self._backfill = None
        self._gallery = GalleryRepository(tracker)
        self.started_at = time.time()

        self._system_lock = threading.Lock()
        self._system_cache: Optional[Dict[str, Any]] = None
        self._system_cache_at = 0.0
        self._usb_status_lock = threading.Lock()
        self._usb_status: Dict[str, Any] = {"usb_connected": False, "usb_device": None}
        self._usb_status_at = 0.0
        self._usb_probe_running = False
        self._sse_lock = threading.Lock()
        self._sse_clients = 0
        self._gphotos_auth_lock = threading.Lock()
        self._gphotos_auth_in_progress = False
        self._gphotos_auth_last_result: Optional[str] = None
        self._gphotos_auth_last_message: str = ""
        self.provider_connected_at: Dict[str, float] = {}
        self.telegram_auth = TelegramWebAuthManager()
        self.icloud_auth = ICloudWebAuthManager()
        self._inventory_lock = threading.Lock()
        self._inventory: Dict[str, Any] = {
            "last_refresh_at": None,
            "count": None,
            "pending": None,
            "error": None,
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def usb_status(self) -> Dict[str, Any]:
        """Return the latest physical USB observation and refresh it off the request thread."""
        with self._usb_status_lock:
            if not self._usb_probe_running and time.monotonic() - self._usb_status_at >= 3:
                self._usb_probe_running = True
                threading.Thread(target=self._refresh_usb_status, daemon=True).start()
            return {
                **self._usb_status,
                "usb_checking": self._usb_status_at == 0,
            }

    def _refresh_usb_status(self) -> None:
        try:
            manager = self.engine.get_usb_manager()
            setup_error = manager.setup_issue()
            try:
                status = manager.probe()
            except Exception as exc:
                logger.debug("USB connection check failed: %s", sanitize_error(exc, 120))
                status = {"usb_connected": False, "usb_device": None}
            status["usb_setup_error"] = setup_error
        except Exception as exc:
            logger.debug("USB prerequisite check failed: %s", sanitize_error(exc, 120))
            status = {"usb_connected": False, "usb_device": None}
        with self._usb_status_lock:
            self._usb_status = status
            self._usb_status_at = time.monotonic()
            self._usb_probe_running = False

    def run_coro(self, coro, timeout: float = 8.0):
        loop = self.loop
        if loop is None or not loop.is_running():
            raise RequestError(503, "The application event loop is not running.")
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return future.result(timeout=timeout)
        except TimeoutError as exc:
            future.cancel()
            raise RequestError(504, "The operation timed out.") from exc

    # -- gallery helpers ----------------------------------------------
    @property
    def gallery(self) -> GalleryRepository:
        return self._gallery

    def thumb_store(self):
        if self._thumbs is None:
            from dayvault.metadata import get_thumb_store

            self._thumbs = get_thumb_store()
        return self._thumbs

    def preview_cache(self) -> PreviewCache:
        if self._preview_cache is None:
            cache_mb = int(self.settings.get().get("gallery_cache_mb", 500) or 500)
            root = None
            if self.demo and self.demo_cache_dir is not None:
                root = self.demo_cache_dir
            elif self.demo and self.demo_dir is not None:
                root = self.demo_dir.parent / "cache"
            if root is not None:
                root.mkdir(parents=True, exist_ok=True)
                self._preview_cache = PreviewCache(
                    root=root, cap_bytes=cache_mb * 1024 * 1024
                )
            else:
                self._preview_cache = PreviewCache(
                    cap_bytes=cache_mb * 1024 * 1024
                )
        return self._preview_cache

    def media_fetcher(self) -> Optional[MediaFetcher]:
        """Lazily build the on-demand Telegram media fetcher (None in demo)."""
        if self.demo:
            return None
        if self._media_fetcher is None:
            if self.engine is None:
                return None
            cache_mb = int(self.settings.get().get("gallery_cache_mb", 500) or 500)
            root = self.preview_cache().root
            self._media_fetcher = MediaFetcher(
                engine=self.engine,
                tracker=self.tracker,
                events=self.events,
                cache_root=root,
                loop=self.loop,
            )
        return self._media_fetcher

    def close_media_fetcher(self) -> None:
        if self._media_fetcher is not None:
            try:
                self._media_fetcher.close()
            except Exception:
                pass
            self._media_fetcher = None

    def backfill_runner(self) -> Optional[BackfillRunner]:
        """Lazily build the metadata backfill runner (None in demo)."""
        if self.demo:
            return None
        if self._backfill is None:
            self._backfill = BackfillRunner(
                self.tracker,
                monitor=self.monitor,
                events=self.events,
                is_busy=self._sync_active,
            )
        return self._backfill

    def _sync_active(self) -> bool:
        coordinator = self.coordinator
        if coordinator is None:
            return False
        try:
            if callable(getattr(coordinator, "is_running", None)):
                return bool(coordinator.is_running())
            snapshot = coordinator.snapshot()
            return bool(snapshot.get("active"))
        except Exception:
            return False

    def start_backfill(self, limit: int = 200, redownload: bool = False) -> Dict[str, Any]:
        """Schedule a backfill pass on the app loop and return its snapshot."""
        runner = self.backfill_runner()
        if runner is None:
            raise RequestError(503, "Backfill is not available in this mode.")
        if runner.snapshot().get("active"):
            raise RequestError(409, "A backfill is already running.")
        runner.limit = max(1, min(int(limit), 10_000))
        runner.redownload = bool(redownload)
        loop = self.loop

        async def _run() -> None:
            await asyncio.to_thread(runner.run)

        future = asyncio.run_coroutine_threadsafe(_run(), loop)
        future.add_done_callback(lambda _future: _future.result())
        return runner.snapshot()

    def system_snapshot(self) -> Dict[str, Any]:
        now = time.monotonic()
        with self._system_lock:
            if (
                self._system_cache is not None
                and now - self._system_cache_at < SYSTEM_CACHE_SECONDS
            ):
                return dict(self._system_cache)

        try:
            power = self.monitor.get_power_snapshot()
        except Exception:
            power = {"available": False, "source": "Unknown"}
        try:
            network = self.monitor.get_network_status()
        except Exception:
            network = "unknown"
        try:
            disk = self.monitor.get_disk_status(self.staging_dir)
        except Exception:
            disk = {"available": False}
        try:
            staging = self.monitor.staging_status(self.staging_dir)
        except Exception:
            staging = {"state": "unknown"}

        snapshot = {
            "power": power,
            "network": network,
            "disk": disk,
            "staging": staging,
        }
        with self._system_lock:
            self._system_cache = snapshot
            self._system_cache_at = now
        return dict(snapshot)

    def acquire_sse_slot(self) -> bool:
        with self._sse_lock:
            if self._sse_clients >= MAX_SSE_CLIENTS:
                return False
            self._sse_clients += 1
            return True

    def release_sse_slot(self) -> None:
        with self._sse_lock:
            self._sse_clients = max(0, self._sse_clients - 1)

    def begin_gphotos_auth(self) -> bool:
        """Claim the single Google Photos authorization slot."""
        from dayvault.sources.gphotos_source import begin_interactive_gphotos_auth

        with self._gphotos_auth_lock:
            if self._gphotos_auth_in_progress:
                return False
            if not begin_interactive_gphotos_auth():
                return False
            self._gphotos_auth_in_progress = True
            self._gphotos_auth_last_result = None
            self._gphotos_auth_last_message = ""
            return True

    def end_gphotos_auth(
        self, result: Optional[str] = None, message: str = ""
    ) -> None:
        from dayvault.sources.gphotos_source import end_interactive_gphotos_auth

        with self._gphotos_auth_lock:
            if self._gphotos_auth_in_progress:
                end_interactive_gphotos_auth()
            self._gphotos_auth_in_progress = False
            if result is not None:
                self._gphotos_auth_last_result = result
                self._gphotos_auth_last_message = message

    def gphotos_auth_in_progress(self) -> bool:
        with self._gphotos_auth_lock:
            return self._gphotos_auth_in_progress

    def gphotos_auth_last_result(self) -> Tuple[Optional[str], str]:
        with self._gphotos_auth_lock:
            return self._gphotos_auth_last_result, self._gphotos_auth_last_message

    def gphotos_auth_status(self) -> Tuple[bool, Optional[str], str]:
        with self._gphotos_auth_lock:
            return (
                self._gphotos_auth_in_progress,
                self._gphotos_auth_last_result,
                self._gphotos_auth_last_message,
            )

    def inventory(self) -> Dict[str, Any]:
        with self._inventory_lock:
            return dict(self._inventory)

    async def refresh_inventory(self) -> None:
        try:
            media_type = self.settings.get().get("media_type", "all")
            items = await self.coordinator.engine.discover_media(media_type)
            successful = self.tracker.get_successful_uuids()
            excluded = self.tracker.get_retry_excluded_uuids(
                int(self.settings.get().get("max_retries", 3) or 0)
            )
            pending = sum(
                1
                for item in items
                if item.id not in successful and item.id not in excluded
            )
            result = {
                "last_refresh_at": _dt.datetime.now(_dt.timezone.utc).isoformat(
                    timespec="seconds"
                ),
                "count": len(items),
                "pending": pending,
                "error": None,
            }
            with self._inventory_lock:
                self._inventory = result
            self.events.publish("inventory_refreshed", result, level="success")
        except Exception as exc:
            message = sanitize_error(exc, 240)
            with self._inventory_lock:
                self._inventory = {
                    **self._inventory,
                    "last_refresh_at": _dt.datetime.now(_dt.timezone.utc).isoformat(
                        timespec="seconds"
                    ),
                    "error": message,
                }
            self.events.publish(
                "inventory_failed", {"error": message}, level="error"
            )


def _status_payload(app: WebApp) -> Dict[str, Any]:
    sync = app.coordinator.snapshot()
    scheduler = app.scheduler.snapshot() if app.scheduler is not None else None
    last_session = app.tracker.get_last_sync_session()
    if last_session:
        last_session = dict(last_session)
        last_session.pop("report_text", None)

    current_item = sync.get("current_item")
    sync_progress = None
    if current_item:
        sync_progress = {
            "filename": current_item.get("filename"),
            "current_file": current_item.get("filename"),
            "media_type": current_item.get("media_type"),
            "type": current_item.get("media_type"),
            "file_size": current_item.get("size_bytes", 0),
            "size_bytes": current_item.get("size_bytes", 0),
            "phase": current_item.get("stage", "syncing"),
            "stage": current_item.get("stage", "syncing"),
            "progress": current_item.get("percent", 0.0),
            "percent": current_item.get("percent", 0.0),
            "completed_items": sync.get("items_uploaded", 0),
            "total_items": sync.get("items_pending", 0),
        }

    raw_state = sync.get("state", "idle")
    mapped_state = "syncing" if raw_state in ("running", "preparing") else raw_state

    metrics = app.tracker.get_metrics()
    last_sync_summary = None
    if metrics.get("last_success_timestamp"):
        try:
            ts = _dt.datetime.fromisoformat(metrics["last_success_timestamp"])
            local_ts = ts.astimezone()
            now = _dt.datetime.now(local_ts.tzinfo)
            if local_ts.date() == now.date():
                time_str = f"Today at {local_ts.strftime('%-I:%M %p')}"
            else:
                time_str = local_ts.strftime("%b %-d at %-I:%M %p")
            last_sync_summary = f"Last backup: {time_str} · Verified ({metrics.get('total', 0)} items)"
        except Exception:
            last_sync_summary = f"Last verified backup: {metrics.get('total', 0)} items"
    elif last_session and last_session.get("ended_at"):
        try:
            ts = _dt.datetime.fromisoformat(last_session["ended_at"])
            local_ts = ts.astimezone()
            now = _dt.datetime.now(local_ts.tzinfo)
            if local_ts.date() == now.date():
                time_str = f"Today at {local_ts.strftime('%-I:%M %p')}"
            else:
                time_str = local_ts.strftime("%b %-d at %-I:%M %p")
            last_sync_summary = f"Last session: {time_str}"
        except Exception:
            last_sync_summary = "Last backup: Verified"

    return {
        "ok": True,
        "state": mapped_state,
        "status": "ok",
        "last_sync_summary": last_sync_summary,
        "sync_progress": sync_progress,
        "version": app.version,
        "server_time": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "uptime_seconds": int(max(0, time.time() - app.started_at)),
        "sync": sync,
        "scheduler": scheduler,
        "metrics": metrics,
        "system": app.system_snapshot(),
        "settings": app.settings.get(),
        "options": app.settings.public()["options"],
        "last_session": last_session,
        "inventory": app.inventory(),
        "restore": app.restore.snapshot() if app.restore is not None else None,
        "watcher": app.watcher.status() if getattr(app, "watcher", None) is not None else None,
    }


def _safe_upload_row(row: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(row)
    exported = item.get("exported_path")
    if exported:
        if exported == "icloud_stream_transient":
            item["exported_path"] = "iCloud stream (transient)"
        elif exported == "gphotos_stream_transient":
            item["exported_path"] = "Google Photos stream (transient)"
        else:
            item["exported_path"] = Path(str(exported)).name
    for key in ("source_sha256", "downloaded_sha256"):
        value = item.get(key)
        if value and len(value) > 128:
            item[key] = value[:128]
    orig_fn = sanitize_text(item.get("original_filename"), 255)
    item["original_filename"] = orig_fn
    item["filename"] = orig_fn
    item["name"] = orig_fn
    file_size = item.get("file_size") or item.get("original_filesize") or 0
    item["file_size"] = file_size
    item["size_bytes"] = file_size
    sha = item.get("source_sha256") or item.get("downloaded_sha256") or ""
    item["sha256"] = sha
    item["checksum"] = sha
    item["timestamp"] = item.get("uploaded_at")
    item["notes"] = sanitize_text(item.get("notes"), 500) if item.get("notes") else None
    item["last_error"] = (
        sanitize_text(item.get("last_error"), 500) if item.get("last_error") else None
    )
    return item


def _safe_restore_row(row: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(row)
    item["filename"] = sanitize_text(item.get("filename"), 255)
    item["destination_path"] = sanitize_text(item.get("destination_path"), 500)
    item["error"] = sanitize_text(item.get("error"), 500) if item.get("error") else None
    item["notes"] = sanitize_text(item.get("notes"), 500) if item.get("notes") else None
    for key in ("expected_sha256", "actual_sha256"):
        value = item.get(key)
        if value and len(value) > 128:
            item[key] = value[:128]
    return item


def _diagnostics_payload(app: WebApp) -> Dict[str, Any]:
    db_path = Path(app.tracker.db_path)
    settings_path = Path(app.settings.path)

    def file_info(path: Path) -> Dict[str, Any]:
        info: Dict[str, Any] = {"path": sanitize_text(str(path), 300), "exists": path.exists()}
        try:
            st = path.stat()
            info["size_bytes"] = st.st_size
            info["mode"] = oct(stat.S_IMODE(st.st_mode))
        except OSError:
            pass
        return info

    try:
        journal = app.tracker.conn.execute("PRAGMA journal_mode").fetchone()[0]
    except Exception:
        journal = "unknown"

    return {
        "version": app.version,
        "python": sys.version.split()[0],
        "platform": f"{platform.system()} {platform.release()}",
        "database": {
            **file_info(db_path),
            "journal_mode": journal,
            "connection_ok": app.tracker.connection_ok(),
            "status_counts": app.tracker.get_status_counts(),
        },
        "settings": file_info(settings_path),
        "staging": app.system_snapshot().get("staging"),
        "sync": {
            "active": app.coordinator.is_running(),
            "session_id": app.coordinator.snapshot().get("session_id"),
        },
        "scheduler": app.scheduler.snapshot() if app.scheduler is not None else None,
        "inventory": app.inventory(),
    }


class DayVaultRequestHandler(BaseHTTPRequestHandler):
    """Request handler bound to a :class:`WebApp` via ``server.app``."""

    server_version = "DayVault"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # -- logging -------------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        logger.debug("HTTP %s", sanitize_text(fmt % args, 240))

    def log_error(self, fmt: str, *args: Any) -> None:  # noqa: A003
        logger.warning("HTTP %s", sanitize_text(fmt % args, 240))

    @property
    def app(self) -> WebApp:
        return self.server.app  # type: ignore[attr-defined]

    # -- response helpers ---------------------------------------------
    def _apply_security_headers(self) -> None:
        for key, value in SECURITY_HEADERS.items():
            self.send_header(key, value)

    def send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._apply_security_headers()
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_static(self, filename: str, content_type: str) -> None:
        path = self.app.static_dir / filename
        try:
            body = path.read_bytes()
        except OSError:
            raise RequestError(404, "Not found.")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self._apply_security_headers()
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_binary(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        cache_control: str = "private, max-age=3600",
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self._apply_security_headers()
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def send_not_modified(self, etag: str, cache_control: str) -> None:
        self.send_response(304)
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache_control)
        self._apply_security_headers()
        self.end_headers()

    def _serve_local_file(
        self,
        path: Path,
        content_type: str,
        *,
        cache_control: str = "private, max-age=3600",
        filename: Optional[str] = None,
        download: bool = False,
    ) -> None:
        try:
            size = path.stat().st_size
        except OSError:
            raise RequestError(404, "Media file not found.") from None
        etag = f'"{int(path.stat().st_mtime)}-{size}"'
        range_header = (self.headers.get("Range") or "").strip()
        start, end = 0, size - 1
        partial = False
        if range_header.startswith("bytes=") and size > 0:
            raw = range_header[len("bytes=") :].split(",", 1)[0].strip()
            try:
                if raw.startswith("-"):
                    suffix = int(raw[1:])
                    if suffix <= 0:
                        raise ValueError
                    start = max(0, size - suffix)
                else:
                    first, _, last = raw.partition("-")
                    start = int(first)
                    end = int(last) if last else size - 1
                if start < 0 or end < start or start >= size:
                    raise ValueError
                end = min(end, size - 1)
                partial = True
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self._apply_security_headers()
                self.end_headers()
                return

        length = max(0, end - start + 1) if size else 0
        status = 206 if partial else 200
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache_control)
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if filename:
            disposition = "attachment" if download else "inline"
            self.send_header(
                "Content-Disposition", f'{disposition}; filename="{filename}"'
            )
        self._apply_security_headers()
        self.end_headers()
        if self.command == "HEAD" or not length:
            return
        try:
            with path.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # -- validation ----------------------------------------------------
    def _validate_host(self) -> None:
        host = self.headers.get("Host")
        if not host:
            raise RequestError(400, "Missing Host header.")
        parsed = urlsplit("//" + host)
        if not is_loopback_host(parsed.hostname):
            raise RequestError(403, "Only loopback hosts are allowed.")
        expected_port = self.server.server_address[1]
        if parsed.port is not None and int(parsed.port) != int(expected_port):
            raise RequestError(403, "Host port does not match the server.")

    def _validate_origin(self) -> None:
        sec_fetch = (self.headers.get("Sec-Fetch-Site") or "").lower()
        if sec_fetch == "cross-site":
            raise RequestError(403, "Cross-site requests are not allowed.")

        origin = self.headers.get("Origin")
        if origin:
            parsed = urlsplit(origin)
            if parsed.scheme not in ("http", "https"):
                raise RequestError(403, "Invalid request origin.")
            if not is_loopback_host(parsed.hostname):
                raise RequestError(403, "Only loopback origins are allowed.")
            expected_port = self.server.server_address[1]
            if parsed.port is not None and int(parsed.port) != int(expected_port):
                raise RequestError(403, "Origin port does not match the server.")

    def _read_json(self) -> Dict[str, Any]:
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            raise RequestError(415, "Content-Type must be application/json.")

        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise RequestError(411, "Content-Length is required.")
        try:
            length = int(raw_length)
        except ValueError:
            raise RequestError(400, "Invalid Content-Length.") from None
        if length < 0:
            raise RequestError(400, "Invalid Content-Length.")
        if length > MAX_BODY_BYTES:
            # Drain a bounded amount so the client can read the 413 cleanly,
            # then close the connection; the payload is never parsed.
            try:
                self.rfile.read(min(length, MAX_BODY_BYTES * 2))
            except OSError:
                pass
            self.close_connection = True
            raise RequestError(413, "Request body is too large.")

        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise RequestError(400, "Body must be valid JSON.") from None
        if not isinstance(parsed, dict):
            raise RequestError(400, "JSON body must be an object.")
        return parsed

    def _query(self) -> Dict[str, list[str]]:
        return parse_qs(urlsplit(self.path).query, keep_blank_values=True)

    def _int_param(
        self,
        values: Dict[str, list[str]],
        name: str,
        default: int,
        minimum: int,
        maximum: int,
    ) -> int:
        raw = values.get(name, [None])[0]
        if raw is None or raw == "":
            return default
        try:
            parsed = int(raw)
        except (TypeError, ValueError):
            raise RequestError(400, f"{name} must be an integer.") from None
        return max(minimum, min(maximum, parsed))

    # -- dispatch ------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        try:
            self._validate_host()
            if method in ("POST", "PATCH", "PUT", "DELETE"):
                self._validate_origin()
            self._route(method)
        except RequestError as exc:
            self.close_connection = True
            if method != "HEAD":
                self.send_json(exc.status, {"ok": False, "error": exc.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("Unhandled web request error")
            if method != "HEAD":
                self.send_json(
                    500,
                    {"ok": False, "error": "An internal error occurred.", "detail": sanitize_error(exc, 160)},
                )

    def _route(self, method: str) -> None:
        path = unquote(urlsplit(self.path).path)
        app = self.app

        if method in ("GET", "HEAD"):
            if path in STATIC_FILES:
                filename, content_type = STATIC_FILES[path]
                self.send_static(filename, content_type)
                return
            if path == "/api/health":
                status = _status_payload(app)
                engine = status.get("sync", {}).get("engine", {})
                scheduler = status.get("scheduler", {})
                system = status.get("system", {})
                power = system.get("power", {})
                staging = system.get("staging", {})
                self.send_json(
                    200,
                    {
                        "ok": True,
                        "status": "ok",
                        "version": app.version,
                        "uptime_seconds": int(max(0, time.time() - app.started_at)),
                        "server": {"ok": True, "detail": "DayVault web engine active"},
                        "telegram": {
                            "connected": bool(engine.get("telegram_connected", True)),
                            "detail": f"Connected as {engine.get('telegram_account', 'Saved Messages')}" if engine.get("telegram_connected") else "Disconnected",
                        },
                        "icloud": {
                            "authenticated": bool(engine.get("icloud_authenticated", True)),
                            "detail": "Session active" if engine.get("icloud_authenticated") else "Authentication needed",
                        },
                        "gphotos": self._gphotos_health_summary(engine),
                        "scheduler": {
                            "running": bool(scheduler.get("running", True)),
                            "detail": f"Schedule: {scheduler.get('schedule', 'realtime')}",
                        },
                        "battery": {
                            "percent": power.get("battery_percent", 100),
                            "power_plugged": power.get("source") == "AC" or power.get("charging", True),
                            "low_battery_paused": False,
                        },
                        "network": {
                            "online": system.get("network") != "offline",
                            "detail": "Online",
                        },
                        "staging": {
                            "bytes": staging.get("size_bytes", 0),
                            "clean": staging.get("state") == "clean",
                        },
                        "watcher": {
                            "running": bool((status.get("watcher") or {}).get("running", False)),
                            "detail": (
                                "kqueue reactive kernel listener active (0% CPU)"
                                if (status.get("watcher") or {}).get("running")
                                else "Watcher idle"
                            ),
                        },
                    },
                )
                return
            if path == "/api/status":
                self.send_json(200, _status_payload(app))
                return
            if path == "/api/metrics":
                m = app.tracker.get_metrics()
                staging_info = app.system_snapshot().get("staging", {})
                total = m.get("total", 0)
                failed = m.get("failed", 0)
                success_rate = round((total / (total + failed) * 100), 1) if (total + failed) > 0 else 100.0
                inv = app.inventory() or {}
                inv_count = inv.get("count") or total
                self.send_json(
                    200,
                    {
                        "ok": True,
                        "metrics": m,
                        "storage_avoided_bytes": m.get("bytes", 0),
                        "bytes_saved": m.get("bytes", 0),
                        "staging_bytes": staging_info.get("size_bytes", 0),
                        "buffer_bytes": staging_info.get("size_bytes", 0),
                        "total_backed_up": total,
                        "uploaded_count": total,
                        "photos_backed_up": m.get("photos", 0),
                        "photos_count": m.get("photos", 0),
                        "videos_backed_up": m.get("videos", 0),
                        "videos_count": m.get("videos", 0),
                        "icloud_inventory": inv_count,
                        "total_icloud_items": inv_count,
                        "pending_count": m.get("pending", 0),
                        "success_rate": success_rate,
                        "backup_success_rate": success_rate,
                    },
                )
                return
            if path in ("/api/uploads", "/api/ledger"):
                self._get_uploads()
                return
            if path.startswith("/api/uploads/"):
                self._get_upload_detail(path)
                return
            if path == "/api/restores":
                self._get_restores()
                return
            if path.startswith("/api/restores/"):
                self._get_restore_detail(path)
                return
            if path == "/api/settings":
                payload = app.settings.public()
                settings_dict = payload.get("settings", {})
                self.send_json(200, {"ok": True, **settings_dict, **payload})
                return
            if path == "/api/sync/history":
                limit = self._int_param(self._query(), "limit", 20, 1, 100)
                sessions = app.tracker.list_sync_sessions(limit=limit)
                self.send_json(200, {"ok": True, "sessions": sessions})
                return
            if path == "/api/sync/report/last":
                session = app.tracker.get_last_sync_session()
                if not session:
                    raise RequestError(404, "No sync session has run yet.")
                self.send_json(200, {"ok": True, "session": session})
                return
            if path in ("/api/sync/events", "/api/events"):
                self._serve_events()
                return
            if path == "/api/events/recent":
                limit = self._int_param(self._query(), "limit", 50, 1, 200)
                self.send_json(200, {"ok": True, "events": app.events.recent(limit)})
                return
            if path == "/api/system/power":
                snapshot = app.system_snapshot()
                self.send_json(
                    200,
                    {
                        "ok": True,
                        "power": snapshot.get("power"),
                        "network": snapshot.get("network"),
                        "disk": snapshot.get("disk"),
                    },
                )
                return
            if path == "/api/diagnostics":
                self.send_json(200, {"ok": True, "diagnostics": _diagnostics_payload(app)})
                return
            if path == "/api/sources/status":
                self.send_json(200, self._sources_status_payload())
                return
            if path == "/api/auth/telegram/status":
                if app.demo:
                    self.send_json(200, {"ok": True, "state": "idle", "has_keys": False, "has_session": False})
                else:
                    self.send_json(200, {"ok": True, **app.telegram_auth.snapshot()})
                return
            if path == "/api/auth/icloud/status":
                if app.demo:
                    self.send_json(200, {"ok": True, "state": "idle", "has_credentials": False, "has_session": False})
                else:
                    self.send_json(200, {"ok": True, **app.icloud_auth.snapshot()})
                return
            if path == "/api/daemon/status":
                self._get_daemon_status()
                return
            if path == "/api/inventory":
                self.send_json(200, {"ok": True, "inventory": app.inventory()})
                return
            if path == "/api/gallery/timeline":
                self._gallery_timeline()
                return
            if path == "/api/gallery/heatmap":
                self._gallery_heatmap()
                return
            if path == "/api/gallery/assets":
                self._gallery_assets()
                return
            if path.startswith("/api/gallery/assets/"):
                self._gallery_asset_route(path)
                return
            if path == "/api/gallery/places":
                self._gallery_places()
                return
            if path == "/api/gallery/suggest":
                self._gallery_suggest()
                return
            if path == "/api/gallery/stats":
                self._gallery_stats()
                return
            if path == "/api/gallery/backfill":
                self._gallery_backfill_state()
                return
            raise RequestError(404, "Not found.")

        if method == "POST":
            if app.demo:
                raise RequestError(403, "Demo mode is read-only.")
            if path == "/api/gallery/backfill":
                self._gallery_backfill_start()
                return
            if path.startswith("/api/gallery/assets/") and path.endswith("/fetch"):
                self._gallery_fetch(path)
                return
            if path.startswith("/api/gallery/assets/") and path.endswith("/restore"):
                self._gallery_restore(path)
                return
            if path.startswith("/api/uploads/") and path.endswith("/restore"):
                self._start_restore(path)
                return
            if path == "/api/sync/start":
                self._start_sync(retry_only=False, trigger="manual")
                return
            if path == "/api/sync/retry-failed":
                self._start_sync(retry_only=True, trigger="retry")
                return
            if path == "/api/sync/cancel":
                self._simple_action(app.coordinator.request_cancel, "No sync session is running.")
                return
            if path == "/api/sync/pause":
                self._simple_action(
                    app.coordinator.request_pause, "No running sync session can be paused."
                )
                return
            if path == "/api/sync/resume":
                self._simple_action(app.coordinator.resume, "The session is not paused.")
                return
            if path == "/api/inventory/refresh":
                self._refresh_inventory()
                return
            if path == "/api/notifications/test":
                self._test_notification()
                return
            if path == "/api/staging/cleanup":
                self._cleanup_staging()
                return
            if path in ("/api/sync/auto", "/api/sync/automation"):
                self._update_auto_sync()
                return
            if path == "/api/settings":
                self._update_settings()
                return
            if path == "/api/gphotos/connect":
                self._start_gphotos_connect()
                return
            if path == "/api/auth/telegram/keys":
                self._save_telegram_keys()
                return
            if path == "/api/auth/telegram/qr":
                self._start_telegram_qr()
                return
            if path == "/api/auth/telegram/phone":
                self._start_telegram_phone()
                return
            if path == "/api/auth/telegram/code":
                self._submit_telegram_code()
                return
            if path == "/api/auth/telegram/password":
                self._submit_telegram_password()
                return
            if path == "/api/auth/telegram/cancel":
                self._cancel_telegram_auth()
                return
            if path == "/api/auth/icloud/start":
                self._start_icloud_auth()
                return
            if path == "/api/auth/icloud/2fa":
                self._submit_icloud_2fa()
                return
            if path == "/api/auth/icloud/2sa/send":
                self._send_icloud_2sa()
                return
            if path == "/api/auth/icloud/2sa/verify":
                self._submit_icloud_2sa()
                return
            if path == "/api/auth/icloud/cancel":
                self.send_json(200, {"ok": True, **app.icloud_auth.cancel()})
                return
            if path == "/api/daemon/install":
                self._install_daemon()
                return
            if path == "/api/daemon/uninstall":
                self._uninstall_daemon()
                return
            raise RequestError(404, "Not found.")

        if method == "PATCH" and path == "/api/settings":
            if app.demo:
                raise RequestError(403, "Demo mode is read-only.")
            self._update_settings()
            return

        raise RequestError(405, "Method not allowed.")

    # -- gallery endpoints --------------------------------------------
    def _gallery_filters(self) -> Dict[str, Any]:
        query = self._query()

        def one(name: str, default: str = "") -> str:
            return (query.get(name, [default])[0] or "").strip()

        filters: Dict[str, Any] = {
            "kind": one("kind"),
            "sort": (one("sort", "newest") or "newest").lower(),
            "cursor": one("cursor"),
            "place": one("place"),
            "city": one("city"),
            "country": one("country"),
            "person": one("person"),
            "label": one("label"),
            "album": one("album"),
            "q": one("q")[:200],
            "favorite": one("favorite").lower() in ("1", "true", "yes"),
            "has_gps": one("has_gps").lower() in ("1", "true", "yes"),
            "limit": self._int_param(query, "limit", 80, 1, 200),
        }
        for name, minimum, maximum in (("year", 1970, 2200), ("month", 1, 12)):
            raw = one(name)
            if raw:
                try:
                    value = int(raw)
                except ValueError:
                    raise RequestError(400, f"{name} must be an integer.") from None
                if value < minimum or value > maximum:
                    raise RequestError(400, f"{name} is out of range.")
                filters[name] = value
        day = one("day")
        if day:
            try:
                _dt.date.fromisoformat(day)
            except ValueError:
                raise RequestError(400, "day must be YYYY-MM-DD.") from None
            filters["day"] = day
        return filters

    def _gallery_timeline(self) -> None:
        filters = self._gallery_filters()
        for key in ("sort", "cursor", "limit", "day"):
            filters.pop(key, None)
        payload = self.app.gallery.timeline(filters)
        self.send_json(200, {"ok": True, **payload})

    def _gallery_heatmap(self) -> None:
        query = self._query()
        year_raw = (query.get("year", [""])[0] or "").strip()
        year = None
        if year_raw:
            try:
                year = int(year_raw)
            except ValueError:
                raise RequestError(400, "year must be an integer.") from None
            if year < 1970 or year > 2200:
                raise RequestError(400, "year is out of range.")
        self.send_json(200, {"ok": True, **self.app.gallery.heatmap(year)})

    def _gallery_assets(self) -> None:
        filters = self._gallery_filters()
        try:
            items, total, next_cursor = self.app.gallery.list_assets(filters)
        except ValueError as exc:
            raise RequestError(400, str(exc)) from None
        self.send_json(
            200,
            {
                "ok": True,
                "items": items,
                "assets": items,
                "total": total,
                "limit": filters.get("limit", 80),
                "next_cursor": next_cursor,
            },
        )

    def _gallery_asset_route(self, path: str) -> None:
        suffix = path[len("/api/gallery/assets/") :].strip("/")
        parts = suffix.split("/")
        if not parts or not parts[0].isdigit():
            raise RequestError(404, "Asset not found.")
        asset_id = int(parts[0])
        if len(parts) == 1:
            self._gallery_asset_detail(asset_id)
        elif len(parts) == 2:
            action = parts[1]
            if action == "thumb":
                self._gallery_thumb(asset_id)
            elif action == "preview":
                self._gallery_preview(asset_id)
            elif action == "original":
                self._gallery_original(asset_id)
            elif action == "motion":
                self._gallery_motion(asset_id)
            else:
                raise RequestError(404, "Not found.")
        else:
            raise RequestError(404, "Not found.")

    def _gallery_asset_detail(self, asset_id: int) -> None:
        asset = self.app.gallery.get_asset(asset_id)
        if not asset:
            raise RequestError(404, "Asset not found.")
        restores = [
            _safe_restore_row(row)
            for row in self.app.tracker.get_restores_for_upload(asset_id)
        ]
        self._merge_media_state(asset, asset_id)
        self.send_json(
            200,
            {"ok": True, "item": asset, "asset": asset, "restores": restores},
        )

    def _merge_media_state(
        self,
        asset: Dict[str, Any],
        asset_id: int,
    ) -> Dict[str, Any]:
        """Attach fetchable flags + live fetcher state to an asset dict."""
        row = self.app.tracker.get_upload(asset_id)
        fetchable = bool(row and row.get("telegram_message_id"))
        fetcher = self.app.media_fetcher()
        asset["telegram_fetchable"] = bool(fetchable and fetcher is not None)
        state = fetcher.state(asset_id) if (fetcher is not None and row) else None
        if not state:
            asset["media_state"] = {
                "asset_id": asset_id,
                "state": "idle",
                "stage": None,
                "percent": None,
                "bytes_transferred": 0,
                "total_bytes": 0,
                "size_bytes": asset.get("size_bytes"),
                "retry_after": None,
                "error": None,
            }
            return asset
        safe_state = {
            "asset_id": state.get("asset_id"),
            "state": state.get("state"),
            "stage": state.get("stage"),
            "percent": state.get("percent"),
            "bytes_transferred": state.get("bytes_transferred"),
            "total_bytes": state.get("total_bytes"),
            "size_bytes": state.get("size_bytes"),
            "retry_after": state.get("retry_after"),
            "error": state.get("error"),
        }
        asset["media_state"] = safe_state
        return asset

    def _ensure_fetch(
        self, asset_id: int, row: Optional[Dict[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        """Start the on-demand fetch for an asset and return its state."""
        fetcher = self.app.media_fetcher()
        if fetcher is None:
            return None
        if row is None:
            row = self.app.tracker.get_upload(asset_id)
        if not row or not row.get("telegram_message_id"):
            return None
        if fetcher.is_cached(asset_id, row):
            state = fetcher.state(asset_id)
            return state or {
                "asset_id": asset_id,
                "state": "success",
                "stage": "done",
                "percent": 100.0,
                "size_bytes": 0,
                "retry_after": None,
                "error": None,
            }
        try:
            return fetcher.start(asset_id)
        except FetchError:
            return None

    def _send_fetching(self, state: Dict[str, Any]) -> None:
        self.send_response(202)
        self.send_header("Content-Type", "application/json")
        self.send_header("Retry-After", "2")
        body = json.dumps({"ok": True, "status": "fetching", **state}).encode("utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._apply_security_headers()
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _gallery_fetch(self, path: str) -> None:
        raw_id = path[len("/api/gallery/assets/") : -len("/fetch")].strip("/")
        if not raw_id or "/" in raw_id:
            raise RequestError(404, "Asset not found.")
        try:
            asset_id = int(raw_id)
        except ValueError:
            raise RequestError(404, "Asset not found.") from None
        fetcher = self.app.media_fetcher()
        if fetcher is None:
            raise RequestError(
                503, "On-demand Telegram fetching is not available in this mode."
            )
        row = self.app.tracker.get_upload(asset_id)
        state = self._ensure_fetch(asset_id, row)
        if state is None:
            raise RequestError(404, "Asset not found or has no Telegram media.")
        if state.get("state") == "success":
            state["path"] = None  # never leak local paths to the browser
            self.send_json(200, {"ok": True, "status": "ready", "item": {"id": asset_id, "media_state": state}})
            return
        state.pop("path", None)
        self._send_fetching(state)

    def _gallery_thumb(self, asset_id: int) -> None:
        row = self.app.thumb_store().get(asset_id)
        if not row:
            raise RequestError(404, "Thumbnail not generated yet.")
        etag = f'"{row.get("etag") or asset_id}"'
        cache_control = "private, max-age=31536000, immutable"
        if (self.headers.get("If-None-Match") or "").strip() == etag:
            self.send_not_modified(etag, cache_control)
            return
        self.send_binary(
            200,
            row["data"],
            row.get("mime") or "image/webp",
            cache_control=cache_control,
            extra_headers={"ETag": etag},
        )

    def _media_path(self, asset_id: int) -> Tuple[Optional[Dict[str, Any]], Optional[Path]]:
        row = self.app.tracker.get_upload(asset_id)
        if not row:
            raise RequestError(404, "Asset not found.")
        exported = row.get("exported_path")
        if not exported or exported in ("icloud_stream_transient", "gphotos_stream_transient", "usb_stream_transient"):
            return row, None
        path = Path(str(exported)).expanduser()
        if not path.is_absolute() or not path.exists():
            return row, None
        resolved = path.resolve()
        if self.app.demo:
            demo_dir = self.app.demo_dir
            if demo_dir is None:
                return row, None
            demo_root = demo_dir.resolve()
            if demo_root != resolved and demo_root not in resolved.parents:
                return row, None
        return row, resolved

    def _gallery_preview(self, asset_id: int) -> None:
        row, source = self._media_path(asset_id)
        kind = (row.get("media_type") or "").lower()
        if kind == "video":
            thumb = self.app.thumb_store().get(asset_id)
            if not thumb:
                raise RequestError(404, "Video poster not generated yet.")
            self.send_binary(
                200,
                thumb["data"],
                thumb.get("mime") or "image/webp",
                cache_control="private, max-age=86400",
            )
            return
        if source is None:
            fetcher = self.app.media_fetcher()
            if fetcher is not None and row.get("telegram_message_id"):
                state = self._ensure_fetch(asset_id, row)
                if fetcher.is_cached(asset_id, row):
                    source = fetcher.path_for(asset_id, row)
                elif state is not None and state.get("state") != "success":
                    self._send_fetching(state)
                    return
            if source is None:
                raise RequestError(503, "Preview is not available locally yet.")
        cache = self.app.preview_cache()
        preview = cache.ensure(asset_id, source)
        if preview is None:
            raise RequestError(415, "Preview could not be generated for this format.")
        self._serve_local_file(
            preview,
            "image/jpeg",
            cache_control="private, max-age=86400",
            filename=f"preview-{asset_id}.jpg",
        )

    @staticmethod
    def _content_type_for(path: Path) -> str:
        suffix = path.suffix.lower()
        return {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".webp": "image/webp",
            ".gif": "image/gif",
            ".heic": "image/heic",
            ".heif": "image/heif",
            ".tif": "image/tiff",
            ".tiff": "image/tiff",
            ".mov": "video/quicktime",
            ".mp4": "video/mp4",
            ".m4v": "video/x-m4v",
            ".avi": "video/x-msvideo",
            ".mkv": "video/x-matroska",
        }.get(suffix, "application/octet-stream")

    def _gallery_original(self, asset_id: int) -> None:
        row, source = self._media_path(asset_id)
        fetched = False
        if source is None:
            fetcher = self.app.media_fetcher()
            if fetcher is not None and row.get("telegram_message_id"):
                state = self._ensure_fetch(asset_id, row)
                if fetcher.is_cached(asset_id, row):
                    source = fetcher.path_for(asset_id, row)
                    fetched = True
                elif state is not None and state.get("state") != "success":
                    self._send_fetching(state)
                    return
        if source is None:
            raise RequestError(503, "Original is not available locally.")
        query = self._query()
        download = (query.get("download", [""])[0] or "").lower() in (
            "1",
            "true",
            "yes",
        )
        filename = sanitize_filename(row.get("original_filename") or source.name)
        self._serve_local_file(
            source,
            self._content_type_for(source),
            cache_control="private, max-age=3600",
            filename=filename,
            download=download,
        )

    def _gallery_motion(self, asset_id: int) -> None:
        row = self.app.tracker.get_upload(asset_id)
        if not row:
            raise RequestError(404, "Asset not found.")
        fetcher = self.app.media_fetcher()
        if fetcher is not None and row.get("is_live_photo"):
            companion = fetcher.companion_path_for(asset_id, row)
            if companion.exists() and companion.stat().st_size > 0:
                self._serve_local_file(
                    companion,
                    self._content_type_for(companion),
                    cache_control="private, max-age=3600",
                    filename=sanitize_filename(
                        row.get("companion_filename") or companion.name
                    ),
                )
                return
            if row.get("companion_telegram_message_id"):
                state = self._ensure_fetch(asset_id, row)
                if state is not None and state.get("state") != "success":
                    self._send_fetching(state)
                    return
        raise RequestError(503, "Motion video is not available locally.")

    def _gallery_places(self) -> None:
        filters = self._gallery_filters()
        limit = self._int_param(self._query(), "limit", 300, 1, 1000)
        base = {k: v for k, v in filters.items() if k in ("year", "month")}
        self.send_json(200, {"ok": True, "places": self.app.gallery.places(limit)})

    def _gallery_suggest(self) -> None:
        query = self._query()
        text = (query.get("q", [""])[0] or "").strip()[:120]
        limit = self._int_param(query, "limit", 16, 1, 16)
        self.send_json(200, {"ok": True, **self.app.gallery.suggest(text, limit)})

    def _gallery_stats(self) -> None:
        stats = self.app.tracker.gallery_metadata_stats()
        thumbs = self.app.thumb_store().stats()
        previews = self.app.preview_cache().stats()
        with self.app.tracker._lock:
            total = int(
                self.app.tracker.conn.execute("SELECT COUNT(*) FROM uploads").fetchone()[0]
            )
        fetcher = self.app.media_fetcher()
        fetch_stats = None
        if fetcher is not None:
            states = fetcher.all_states()
            fetch_stats = {
                "tracked": len(states),
                "active": sum(
                    1 for state in states.values() if state.get("state") in ("queued", "fetching")
                ),
                "success": sum(1 for state in states.values() if state.get("state") == "success"),
                "errors": sum(
                    1 for state in states.values() if state.get("state") in ("error", "flood")
                ),
            }
        runner = self.app.backfill_runner()
        backfill = runner.snapshot() if runner is not None else None
        if backfill is not None and not self.app.demo:
            backfill["pending"] = self.app.tracker.gallery_backfill_pending(
                redownload=bool(backfill.get("redownload"))
            )
        self.send_json(
            200,
            {
                "ok": True,
                "assets": total,
                "demo": bool(self.app.demo),
                **stats,
                "thumbs": thumbs,
                "previews": previews,
                "fetches": fetch_stats,
                "backfill": backfill,
            },
        )

    def _gallery_backfill_state(self) -> None:
        runner = self.app.backfill_runner()
        if runner is None:
            raise RequestError(503, "Backfill is not available in this mode.")
        snapshot = runner.snapshot()
        snapshot["pending"] = self.app.tracker.gallery_backfill_pending(
            redownload=bool(snapshot.get("redownload"))
        )
        self.send_json(200, {"ok": True, "backfill": snapshot})

    def _gallery_backfill_start(self) -> None:
        query = self._query()
        limit = self._int_param(query, "limit", 200, 1, 10_000)
        redownload = (query.get("redownload", [""])[0] or "").lower() in (
            "1",
            "true",
            "yes",
        )
        try:
            snapshot = self.app.start_backfill(limit=limit, redownload=redownload)
        except RequestError as exc:
            raise exc
        except BackfillBusyError as exc:
            raise RequestError(409, str(exc)) from exc
        self.send_json(202, {"ok": True, "backfill": snapshot})

    def _gallery_restore(self, path: str) -> None:
        app = self.app
        if app.restore is None:
            raise RequestError(503, "Restore is not available in this mode.")
        raw_id = path[len("/api/gallery/assets/") : -len("/restore")].strip("/")
        if not raw_id or "/" in raw_id:
            raise RequestError(404, "Asset not found.")
        try:
            asset_id = int(raw_id)
        except ValueError:
            raise RequestError(404, "Asset not found.") from None
        try:
            snapshot = app.run_coro(app.restore.start(asset_id), timeout=5.0)
        except RestoreNotFoundError as exc:
            raise RequestError(404, str(exc)) from exc
        except RestoreUnavailableError as exc:
            raise RequestError(409, str(exc)) from exc
        except RestoreBusyError as exc:
            raise RequestError(409, str(exc)) from exc
        except Exception as exc:
            if exc.__class__.__name__ == "TelegramAuthRequired":
                raise RequestError(
                    409,
                    "Telegram authentication is required. Run `dayvault auth`.",
                ) from exc
            raise
        self.send_json(202, {"ok": True, "restore": snapshot})

    # -- endpoint implementations -------------------------------------
    def _get_uploads(self) -> None:
        query = self._query()
        page = self._int_param(query, "page", 1, 1, 100_000)
        limit = self._int_param(query, "limit", 50, 1, 200)
        filter_name = (query.get("filter", ["all"])[0] or "all").lower()
        if filter_name == "photo":
            filter_name = "photos"
        elif filter_name == "video":
            filter_name = "videos"
        sort = (query.get("sort", ["newest"])[0] or "newest").lower()
        search = (query.get("search", [""])[0] or query.get("q", [""])[0] or "")[:200]
        if filter_name not in UPLOAD_FILTERS:
            raise RequestError(400, "Unknown upload filter.")
        if sort not in UPLOAD_SORTS:
            raise RequestError(400, "Unknown sort order.")

        items, total = self.app.tracker.list_uploads(
            page=page, limit=limit, filter_name=filter_name, search=search, sort=sort
        )
        pages = max(1, (total + limit - 1) // limit)
        safe_items = [_safe_upload_row(row) for row in items]
        self.send_json(
            200,
            {
                "ok": True,
                "items": safe_items,
                "records": safe_items,
                "total": total,
                "page": page,
                "limit": limit,
                "pages": pages,
                "total_pages": pages,
            },
        )

    def _check_usb_setup(self, source: str) -> None:
        get_usb_manager = getattr(self.app.engine, "get_usb_manager", None)
        if source == "usb" and not self.app.demo and get_usb_manager is not None:
            if issue := get_usb_manager().setup_issue():
                raise RequestError(409, issue)

    def _update_auto_sync(self) -> None:
        body = self._read_json()
        mode = str(body.get("mode", "enabled")).lower()
        if mode == "enabled":
            self._check_usb_setup(self.app.settings.get()["media_source"])
            patch = {"auto_sync_enabled": True, "automation_paused": False}
        elif mode == "paused":
            patch = {"auto_sync_enabled": True, "automation_paused": True}
        else:
            patch = {"auto_sync_enabled": False, "automation_paused": False}
        updated = self.app.settings.update(patch)
        if self.app.scheduler is not None:
            try:
                self.app.scheduler.prompt_wake()
            except Exception:
                pass
        self.app.events.publish("settings_updated", {"keys": sorted(patch)})
        self.send_json(200, {"ok": True, "mode": mode, "settings": updated})

    def _get_upload_detail(self, path: str) -> None:
        raw_id = path.rsplit("/", 1)[-1]
        try:
            row_id = int(raw_id)
        except ValueError:
            raise RequestError(404, "Upload not found.") from None
        row = self.app.tracker.get_upload(row_id)
        if not row:
            raise RequestError(404, "Upload not found.")
        self.send_json(
            200,
            {
                "ok": True,
                "item": _safe_upload_row(row),
                "restores": [
                    _safe_restore_row(item)
                    for item in self.app.tracker.get_restores_for_upload(row_id)
                ],
            },
        )

    def _get_restores(self) -> None:
        query = self._query()
        page = self._int_param(query, "page", 1, 1, 100_000)
        limit = self._int_param(query, "limit", 50, 1, 200)
        items, total = self.app.tracker.list_restores(page=page, limit=limit)
        pages = max(1, (total + limit - 1) // limit)
        self.send_json(
            200,
            {
                "ok": True,
                "items": [_safe_restore_row(row) for row in items],
                "total": total,
                "page": page,
                "limit": limit,
                "pages": pages,
            },
        )

    def _get_restore_detail(self, path: str) -> None:
        restore_id = path.rsplit("/", 1)[-1]
        row = self.app.tracker.get_restore(restore_id)
        if not row:
            raise RequestError(404, "Restore not found.")
        self.send_json(200, {"ok": True, "restore": _safe_restore_row(row)})

    def _start_restore(self, path: str) -> None:
        app = self.app
        if app.restore is None:
            raise RequestError(503, "Restore is not available.")
        raw_id = path[len("/api/uploads/") : -len("/restore")].strip("/")
        if not raw_id or "/" in raw_id:
            raise RequestError(404, "Upload not found.")
        try:
            row_id = int(raw_id)
        except ValueError:
            raise RequestError(404, "Upload not found.") from None
        try:
            snapshot = app.run_coro(app.restore.start(row_id), timeout=5.0)
        except RestoreNotFoundError as exc:
            raise RequestError(404, str(exc)) from exc
        except RestoreUnavailableError as exc:
            raise RequestError(409, str(exc)) from exc
        except RestoreBusyError as exc:
            raise RequestError(409, str(exc)) from exc
        except Exception as exc:
            if exc.__class__.__name__ == "TelegramAuthRequired":
                raise RequestError(
                    409,
                    "Telegram authentication is required. Run `dayvault auth`.",
                ) from exc
            raise
        self.send_json(202, {"ok": True, "restore": snapshot})

    def _start_sync(self, retry_only: bool, trigger: str) -> None:
        app = self.app
        try:
            snapshot = app.run_coro(
                app.coordinator.request_start(trigger=trigger, retry_only=retry_only)
            )
        except Exception as exc:
            if exc.__class__.__name__ == "SyncBusyError":
                raise RequestError(409, "A synchronization session is already running.") from exc
            raise
        self.send_json(202, {"ok": True, "state": "syncing", "sync": snapshot})

    def _simple_action(self, action: Callable[[], bool], message: str) -> None:
        changed = bool(action())
        if not changed:
            raise RequestError(409, message)
        snapshot = self.app.coordinator.snapshot()
        self.send_json(200, {"ok": True, "state": snapshot.get("state", "idle"), "sync": snapshot})

    def _update_settings(self) -> None:
        app = self.app
        patch = dict(self._read_json())
        try:
            current = app.settings.get()
            if (
                len(patch) == 1
                and patch.get("onboarding_completed") is True
                and not current["onboarding_completed"]
                and not current["media_source_chosen"]
                and not current["auto_sync_enabled"]
            ):
                sources = self._sources_status_payload()
                if sources["icloud_authenticated"]:
                    app.settings.record_photo_connection(
                        "icloud", other_connected=sources["gphotos_authenticated"]
                    )
                elif sources["gphotos_authenticated"]:
                    app.settings.record_photo_connection("gphotos", other_connected=False)
                current = app.settings.get()
            target_source = patch.get("media_source", current["media_source"])
            if patch.get("auto_sync_enabled") is True:
                self._check_usb_setup(target_source)
            include_older = patch.get(
                "gphotos_include_older", current.get("gphotos_include_older", False)
            )
            if (
                target_source in ("gphotos", "both")
                and not include_older
                and "gphotos_sync_after" not in patch
                and not current.get("gphotos_sync_after")
            ):
                patch["gphotos_sync_after"] = _dt.datetime.now(_dt.timezone.utc).isoformat(
                    timespec="seconds"
                )
            updated = app.settings.update(patch)
        except SettingsValidationError as exc:
            raise RequestError(400, f"{exc}" + (f" ({exc.field})" if exc.field else "")) from exc
        except SettingsError as exc:
            raise RequestError(400, sanitize_error(exc, 200)) from exc
        if app.scheduler is not None:
            try:
                app.scheduler.prompt_wake()
            except Exception:
                pass
        app.events.publish(
            "settings_updated", {"keys": sorted(str(key) for key in patch.keys())}
        )
        self.send_json(
            200,
            {
                "ok": True,
                "settings": updated,
                "options": app.settings.public()["options"],
            },
        )

    def _gphotos_health_summary(self, engine: Dict[str, Any]) -> Dict[str, Any]:
        if engine.get("gphotos_authenticated"):
            return {"authenticated": True, "detail": "Browser session active"}
        try:
            from dayvault.sources.gphotos_source import GooglePhotosManager

            mgr = GooglePhotosManager()
            has_profile = mgr._profile_has_cookies()
            mgr.close()
        except Exception:
            has_profile = False
        return {
            "authenticated": bool(has_profile),
            "detail": "Saved browser profile ready" if has_profile else "Sign-in required",
        }

    def _sources_status_payload(self) -> Dict[str, Any]:
        app = self.app
        status = _status_payload(app)
        engine = status.get("sync", {}).get("engine", {})
        settings = status.get("settings", {})
        gphotos = self._gphotos_health_summary(engine)
        auth_in_progress, last_result, last_message = app.gphotos_auth_status()

        tg_ready: Dict[str, Any] = {}
        ic_ready: Dict[str, Any] = {}
        is_real_engine = app.engine is not None and app.engine.__class__.__name__ == "DayVaultEngine"
        if not app.demo and is_real_engine:
            tg_ready = telegram_readiness()
            ic_ready = icloud_readiness()

        usb = app.usb_status() if not app.demo and is_real_engine and settings.get("media_source") == "usb" else {}

        tg_auth_snap = app.telegram_auth.snapshot() if is_real_engine else {}
        ic_auth_snap = app.icloud_auth.snapshot() if is_real_engine else {}
        telegram_connected = bool(engine.get("telegram_connected", False)) or (
            bool(tg_ready.get("has_keys")) and bool(tg_ready.get("has_session"))
        ) or (tg_auth_snap.get("state") == "completed")
        icloud_authenticated = bool(engine.get("icloud_authenticated", False)) or (
            bool(ic_ready.get("has_session"))
        ) or (ic_auth_snap.get("state") == "completed")
        connected = {
            "telegram": telegram_connected,
            "icloud": icloud_authenticated,
            "gphotos": bool(gphotos.get("authenticated", False)),
        }
        # A backup can discover an expired login even when its local session or
        # browser profile still exists. A successful reconnect supersedes it.
        sync = status["sync"]
        provider = sync.get("auth_required")
        if provider in connected and sync.get("started_at"):
            started = _dt.datetime.fromisoformat(sync["started_at"]).timestamp()
            if app.provider_connected_at.get(provider, 0) < started:
                connected[provider] = False

        daemon_info: Dict[str, Any] = {}
        if not app.demo and is_real_engine:
            try:
                from dayvault.daemon import agent_status

                daemon_info = agent_status()
            except Exception:
                daemon_info = {}

        return {
            "ok": True,
            "demo": app.demo,
            "display_name": settings.get("display_name", ""),
            "onboarding_completed": settings.get("onboarding_completed", False),
            "media_source": settings.get("media_source", "icloud"),
            "media_source_chosen": bool(settings.get("media_source_chosen", False)),
            "gphotos_append_only": bool(settings.get("gphotos_append_only", True)),
            "gphotos_include_older": bool(settings.get("gphotos_include_older", False)),
            "gphotos_sync_after": settings.get("gphotos_sync_after") or "",
            "gphotos_auth_in_progress": auth_in_progress,
            "gphotos_auth_last_result": last_result,
            "gphotos_auth_last_message": last_message,
            "telegram_connected": connected["telegram"],
            "telegram_has_keys": bool(tg_ready.get("has_keys", False)),
            "telegram_using_default_keys": bool(tg_ready.get("using_default_keys", False)),
            "telegram_account": engine.get("telegram_account") or tg_auth_snap.get("account"),
            "icloud_authenticated": connected["icloud"],
            "icloud_has_credentials": bool(ic_ready.get("has_credentials", False)),
            "gphotos_authenticated": connected["gphotos"],
            "gphotos_detail": gphotos.get("detail"),
            **usb,
            "daemon_installed": bool(daemon_info.get("installed", False)),
            "daemon_running": bool(daemon_info.get("running", False)),
        }

    def _require_loop(self) -> asyncio.AbstractEventLoop:
        loop = self.app.loop
        if loop is None or not loop.is_running():
            raise RequestError(503, "The application event loop is not running.")
        return loop

    def _warm_engine_telegram(self, _account: str = "") -> None:
        app = self.app
        app.provider_connected_at["telegram"] = time.time()
        engine = getattr(app, "engine", None)
        loop = getattr(app, "loop", None)
        if engine is not None and hasattr(engine, "ensure_telegram") and loop is not None and loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(engine.ensure_telegram(), loop)
            except Exception:
                pass

    def _record_photo_connection(self, source: str) -> None:
        app = self.app
        other_connected = False
        try:
            engine = app.coordinator.snapshot().get("engine", {})
            if source == "icloud":
                other_connected = bool(engine.get("gphotos_authenticated"))
                if not other_connected and not app.gphotos_auth_in_progress():
                    last_result, _ = app.gphotos_auth_last_result()
                    if last_result != "failed":
                        other_connected = self._gphotos_health_summary(engine)["authenticated"]
            else:
                other_connected = bool(engine.get("icloud_authenticated"))
                if not other_connected:
                    icloud = app.icloud_auth.snapshot()
                    other_connected = icloud["state"] == "completed" or (
                        icloud["state"] == "idle" and bool(icloud.get("has_session"))
                    )
        except Exception as exc:
            logger.warning("Could not check the other photo source: %s", type(exc).__name__)

        try:
            app.settings.record_photo_connection(source, other_connected=other_connected)
        except Exception as exc:
            # Settings failures must not turn a successful provider login into a failure.
            logger.warning("Could not save photo source settings: %s", type(exc).__name__)

    def _on_icloud_connected(self) -> None:
        app = self.app
        app.provider_connected_at["icloud"] = time.time()
        self._record_photo_connection("icloud")
        engine = getattr(app, "engine", None)
        loop = getattr(app, "loop", None)
        if engine is not None and hasattr(engine, "ensure_icloud") and loop is not None and loop.is_running():
            try:
                if hasattr(engine, "_icloud"):
                    engine._icloud = None
                asyncio.run_coroutine_threadsafe(engine.ensure_icloud(), loop)
            except Exception:
                pass

    def _save_telegram_keys(self) -> None:
        body = self._read_json()
        try:
            result = self.app.telegram_auth.save_api_keys(
                api_id=body.get("api_id"),
                api_hash=body.get("api_hash"),
                raw_text=body.get("raw_text"),
            )
        except ValueError as exc:
            raise RequestError(400, str(exc)) from exc
        except Exception as exc:
            raise RequestError(500, sanitize_error(exc, 200)) from exc
        self.app.events.publish(
            "telegram_keys_saved",
            {"api_id_masked": result.get("api_id_masked")},
            level="success",
        )
        self.send_json(200, {"ok": True, **result, **self.app.telegram_auth.snapshot()})

    def _start_telegram_qr(self) -> None:
        loop = self._require_loop()
        body = self._read_json() if self.headers.get("Content-Length") else {}
        send_ping = bool(body.get("send_ping", True))
        try:
            snap = self.app.telegram_auth.start_qr(
                loop,
                self.app.events,
                on_success=self._warm_engine_telegram,
                send_ping=send_ping,
            )
        except ValueError as exc:
            raise RequestError(400, str(exc)) from exc
        except Exception as exc:
            raise RequestError(500, sanitize_error(exc, 200)) from exc
        self.send_json(202, {"ok": True, **snap})

    def _start_telegram_phone(self) -> None:
        loop = self._require_loop()
        body = self._read_json()
        phone = body.get("phone") or ""
        send_ping = bool(body.get("send_ping", True))
        try:
            snap = self.app.telegram_auth.start_phone(
                loop,
                self.app.events,
                phone,
                on_success=self._warm_engine_telegram,
                send_ping=send_ping,
            )
        except ValueError as exc:
            raise RequestError(400, str(exc)) from exc
        except Exception as exc:
            raise RequestError(500, sanitize_error(exc, 200)) from exc
        self.send_json(202, {"ok": True, **snap})

    def _submit_telegram_code(self) -> None:
        loop = self._require_loop()
        body = self._read_json()
        try:
            snap = self.app.telegram_auth.submit_code(
                loop,
                self.app.events,
                body.get("code") or "",
                on_success=self._warm_engine_telegram,
            )
        except (ValueError, RuntimeError) as exc:
            raise RequestError(400, str(exc)) from exc
        except Exception as exc:
            raise RequestError(500, sanitize_error(exc, 200)) from exc
        self.send_json(200, {"ok": True, **snap})

    def _submit_telegram_password(self) -> None:
        loop = self._require_loop()
        body = self._read_json()
        try:
            snap = self.app.telegram_auth.submit_password(
                loop,
                self.app.events,
                body.get("password") or "",
                on_success=self._warm_engine_telegram,
            )
        except (ValueError, RuntimeError) as exc:
            raise RequestError(400, str(exc)) from exc
        except Exception as exc:
            raise RequestError(500, sanitize_error(exc, 200)) from exc
        self.send_json(200, {"ok": True, **snap})

    def _cancel_telegram_auth(self) -> None:
        if self.headers.get("Content-Length") not in (None, "0"):
            self._read_json()
        snap = self.app.telegram_auth.cancel(self.app.loop)
        self.send_json(200, {"ok": True, **snap})

    def _start_icloud_auth(self) -> None:
        body = self._read_json()
        try:
            snap = self.app.icloud_auth.start(
                self.app.events,
                apple_id=body.get("apple_id"),
                password=body.get("password"),
                on_success=self._on_icloud_connected,
            )
        except ValueError as exc:
            raise RequestError(400, str(exc)) from exc
        except Exception as exc:
            raise RequestError(500, sanitize_error(exc, 200)) from exc
        self.send_json(202, {"ok": True, **snap})

    def _submit_icloud_2fa(self) -> None:
        body = self._read_json()
        try:
            snap = self.app.icloud_auth.submit_2fa(
                self.app.events,
                body.get("code") or "",
                on_success=self._on_icloud_connected,
            )
        except (ValueError, RuntimeError) as exc:
            raise RequestError(400, str(exc)) from exc
        except Exception as exc:
            raise RequestError(500, sanitize_error(exc, 200)) from exc
        self.send_json(200, {"ok": True, **snap})

    def _send_icloud_2sa(self) -> None:
        body = self._read_json()
        try:
            device_index = int(body.get("device_index", 0))
            snap = self.app.icloud_auth.send_2sa(device_index)
        except (ValueError, TypeError, RuntimeError) as exc:
            raise RequestError(400, str(exc)) from exc
        except Exception as exc:
            raise RequestError(500, sanitize_error(exc, 200)) from exc
        self.send_json(200, {"ok": True, **snap})

    def _submit_icloud_2sa(self) -> None:
        body = self._read_json()
        try:
            device_index = int(body.get("device_index", 0))
            snap = self.app.icloud_auth.submit_2sa(
                self.app.events,
                device_index,
                body.get("code") or "",
                on_success=self._on_icloud_connected,
            )
        except (ValueError, TypeError, RuntimeError) as exc:
            raise RequestError(400, str(exc)) from exc
        except Exception as exc:
            raise RequestError(500, sanitize_error(exc, 200)) from exc
        self.send_json(200, {"ok": True, **snap})

    def _get_daemon_status(self) -> None:
        if self.app.demo:
            self.send_json(200, {"ok": True, "installed": False, "loaded": False, "running": False, "executable_available": False})
            return
        try:
            from dayvault.daemon import agent_status, executable_available

            info = agent_status()
            info["executable_available"] = executable_available()
            self.send_json(200, {"ok": True, **info})
        except Exception as exc:
            raise RequestError(500, sanitize_error(exc, 200)) from exc

    def _install_daemon(self) -> None:
        try:
            from dayvault.daemon import DaemonError, agent_status, install_agent

            port = int(self.server.server_address[1] or 8080)
            result = install_agent(port=port, force=True)
            status = agent_status()
            self.app.events.publish("daemon_installed", {"port": port}, level="success")
            self.send_json(200, {"ok": True, "result": result, **status})
        except DaemonError as exc:
            raise RequestError(400, str(exc)) from exc
        except Exception as exc:
            raise RequestError(500, sanitize_error(exc, 200)) from exc

    def _uninstall_daemon(self) -> None:
        try:
            from dayvault.daemon import DaemonError, agent_status, uninstall_agent

            result = uninstall_agent()
            status = agent_status()
            self.app.events.publish("daemon_uninstalled", {}, level="info")
            self.send_json(200, {"ok": True, "result": result, **status})
        except DaemonError as exc:
            raise RequestError(400, str(exc)) from exc
        except Exception as exc:
            raise RequestError(500, sanitize_error(exc, 200)) from exc

    def _start_gphotos_connect(self) -> None:
        from dayvault.sources.gphotos_source import GooglePhotosAuthError, GooglePhotosManager

        app = self.app
        if not app.begin_gphotos_auth():
            self.send_json(
                202,
                {
                    "ok": True,
                    "status": "connecting",
                    "already_running": True,
                    "message": "Google Photos sign-in is already open in the local browser window.",
                },
            )
            return

        coordinator = getattr(app, "coordinator", None)
        try:
            if (
                coordinator is not None
                and hasattr(coordinator, "is_running")
                and coordinator.is_running()
            ):
                request_cancel = getattr(coordinator, "request_cancel", None)
                if callable(request_cancel):
                    request_cancel()
        except Exception:
            pass

        def _connect() -> None:
            mgr = None
            owns_manager = False
            success = False
            error_message = ""
            final_message = ""
            try:
                engine = getattr(app, "engine", None) or getattr(
                    app.coordinator, "engine", None
                )
                if engine is not None and hasattr(engine, "get_gphotos_manager"):
                    # Reuse the coordinator's manager so background sync and
                    # interactive sign-in never contend for the same profile.
                    mgr = engine.get_gphotos_manager()
                else:
                    mgr = GooglePhotosManager()
                    owns_manager = True
                app.events.publish(
                    "gphotos_auth_started",
                    {"message": "Opened local browser window for Google Photos sign-in."},
                )
                if not mgr.authenticate(interactive=True):
                    raise GooglePhotosAuthError("Google Photos sign-in did not complete.")
                app.provider_connected_at["gphotos"] = time.time()
                self._record_photo_connection("gphotos")
                success = True
                final_message = "Google Photos connected and ready for append-only sync."
            except Exception as exc:
                success = False
                error_message = (
                    sanitize_text(exc, 240)
                    if isinstance(exc, GooglePhotosAuthError)
                    else sanitize_error(exc, 240)
                )
                final_message = error_message or "Google Photos sign-in failed."
            finally:
                if owns_manager and mgr is not None:
                    try:
                        mgr.close()
                    except Exception:
                        pass
            app.end_gphotos_auth("completed" if success else "failed", final_message)
            if success:
                app.events.publish(
                    "gphotos_auth_completed",
                    {"message": final_message},
                    level="success",
                )
            else:
                app.events.publish(
                    "gphotos_auth_failed",
                    {"message": final_message},
                    level="error",
                )

        try:
            threading.Thread(target=_connect, name="dayvault-gphotos-auth", daemon=True).start()
        except Exception:
            app.end_gphotos_auth("failed", "Could not start Google Photos sign-in.")
            raise
        self.send_json(
            202,
            {
                "ok": True,
                "status": "connecting",
                "already_running": False,
                "message": "Opening a local browser window to sign in to Google Photos.",
            },
        )

    def _refresh_inventory(self) -> None:
        app = self.app
        if app.loop is None or not app.loop.is_running():
            raise RequestError(503, "The application event loop is not running.")
        asyncio.run_coroutine_threadsafe(app.refresh_inventory(), app.loop)
        self.send_json(
            202,
            {"ok": True, "message": "Inventory refresh started.", "inventory": app.inventory()},
        )

    def _test_notification(self) -> None:
        app = self.app
        if app.notifier is None:
            raise RequestError(503, "Notifications are unavailable.")
        try:
            result = app.run_coro(
                asyncio.to_thread(app.notifier.test), timeout=15.0
            )
        except RequestError:
            raise
        except Exception as exc:
            raise RequestError(500, sanitize_error(exc, 200)) from exc
        status = 200 if result.get("ok") else 502
        self.send_json(status, {"ok": bool(result.get("ok")), "result": result})

    def _cleanup_staging(self) -> None:
        app = self.app
        try:
            result = app.monitor.emergency_cleanup(app.staging_dir)
        except Exception as exc:
            raise RequestError(500, sanitize_error(exc, 200)) from exc
        app.events.publish(
            "staging_cleanup",
            {
                "removed": result.get("removed", 0),
                "failed": result.get("failed", 0),
                "freed_bytes": result.get("freed_bytes", 0),
                "verified": bool(result.get("verified")),
            },
            level="success" if result.get("verified") else "warning",
        )
        self.send_json(
            200,
            {
                "ok": bool(result.get("verified")),
                "removed": result.get("removed", 0),
                "failed": result.get("failed", 0),
                "freed_bytes": result.get("freed_bytes", 0),
                "verified": bool(result.get("verified")),
            },
        )

    def _serve_events(self) -> None:
        app = self.app
        if not app.acquire_sse_slot():
            raise RequestError(429, "Too many live connections.")
        last_event_id: Optional[int] = None
        header_value = self.headers.get("Last-Event-ID")
        if header_value:
            try:
                last_event_id = int(header_value)
            except ValueError:
                last_event_id = None
        if last_event_id is None:
            query_value = self._query().get("lastEventId", [None])[0]
            if query_value:
                try:
                    last_event_id = int(query_value)
                except ValueError:
                    last_event_id = None

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self._apply_security_headers()
        self.end_headers()

        subscription = app.events.subscribe(last_event_id)
        try:
            self.wfile.write(format_retry(3000).encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    event = subscription.get(timeout=SSE_HEARTBEAT_SECONDS)
                except queue.Empty:
                    self.wfile.write(format_heartbeat().encode("utf-8"))
                    self.wfile.flush()
                    continue
                if event is None:
                    break
                self.wfile.write(event.to_sse().encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        finally:
            subscription.close()
            app.release_sse_slot()
            self.close_connection = True


class DayVaultHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_class, app: WebApp):
        self.app = app
        super().__init__(server_address, handler_class)


class WebServer:
    """Owns the HTTP server thread and optional instance lock."""

    def __init__(
        self,
        app: WebApp,
        host: str = "127.0.0.1",
        port: int = 8080,
        lock_path: Optional[str | Path] = None,
        allow_port_fallback: bool = False,
    ):
        if not is_loopback_host(host):
            raise ValueError("DayVault web server may only bind to a loopback address.")
        self.app = app
        self.host = host
        self.port = int(port)
        self.lock = InstanceLock(lock_path) if lock_path else None
        self.allow_port_fallback = bool(allow_port_fallback)
        self._server: Optional[DayVaultHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def address(self) -> Tuple[str, int]:
        if self._server is None:
            return self.host, self.port
        host, port = self._server.server_address[:2]
        return str(host), int(port)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> Tuple[str, int]:
        if self.running:
            return self.address
        if self.lock is not None:
            self.lock.acquire()

        if self.allow_port_fallback and self.port != 0:
            candidate_ports = [
                p for p in range(self.port, min(self.port + 21, 65536))
            ] + [0]
        else:
            candidate_ports = [self.port]

        server: Optional[DayVaultHTTPServer] = None
        last_exc: Optional[Exception] = None
        try:
            for candidate_port in candidate_ports:
                try:
                    server = DayVaultHTTPServer(
                        (self.host, candidate_port), DayVaultRequestHandler, self.app
                    )
                    break
                except OSError as exc:
                    last_exc = exc
                    if (
                        self.allow_port_fallback
                        and exc.errno == errno.EADDRINUSE
                    ):
                        continue
                    raise
            if server is None:
                assert last_exc is not None
                raise last_exc
        except Exception:
            if self.lock is not None:
                self.lock.release()
            raise

        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="dayvault-web",
            daemon=True,
        )
        self._thread.start()
        actual_host, actual_port = self.address
        if self.allow_port_fallback and self.port != 0 and actual_port != self.port:
            logger.warning(
                "Port %s is already in use; DayVault web server listening on http://%s:%s instead.",
                self.port,
                actual_host,
                actual_port,
            )
        else:
            logger.info("DayVault web server listening on http://%s:%s", actual_host, actual_port)
        return actual_host, actual_port

    def stop(self) -> None:
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        if thread is not None:
            thread.join(timeout=5.0)
        if self.lock is not None:
            self.lock.release()
        logger.info("DayVault web server stopped.")
