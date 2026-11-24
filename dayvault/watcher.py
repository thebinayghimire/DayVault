"""
dayvault.watcher
~~~~~~~~~~~~~~~~
Kernel-level reactive file event listener for macOS Apple Photos SQLite WAL.

Uses macOS ``kqueue`` (KQ_FILTER_VNODE) to monitor:
- ``Photos.sqlite-wal`` for writes and size extensions.
- ``database/`` directory for file creations and checkpoint transitions.

When a write event occurs (e.g. new photo synced via iCloud in the background),
the watcher activates a sliding debounce window (default 5 seconds). Once events
settle, it notifies the SyncCoordinator to trigger an incremental backup run.

Guarantees:
- 0% CPU consumption while idle (kernel sleeps waiting for vnode event).
- Coalescing: bursts of 50 photos in 3 seconds result in exactly 1 sync pass.
- Resilient to SQLite WAL recreation across checkpoints.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from pathlib import Path
import select
import threading
import time
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger("dayvault.watcher")

DEFAULT_PHOTOS_DATABASE_DIR = (
    Path.home() / "Pictures" / "Photos Library.photoslibrary" / "database"
)
DEFAULT_WAL_PATH = DEFAULT_PHOTOS_DATABASE_DIR / "Photos.sqlite-wal"

_VNODE_FFLAGS = (
    getattr(select, "KQ_NOTE_WRITE", 0x00000002)
    | getattr(select, "KQ_NOTE_EXTEND", 0x00000004)
    | getattr(select, "KQ_NOTE_ATTRIB", 0x00000008)
    | getattr(select, "KQ_NOTE_LINK", 0x00000010)
    | getattr(select, "KQ_NOTE_RENAME", 0x00000020)
    | getattr(select, "KQ_NOTE_REVOKE", 0x00000040)
)


class PhotosWALWatcher:
    """
    Monitors Apple Photos SQLite WAL writes using macOS kqueue.
    """

    def __init__(
        self,
        callback: Callable[..., Any],
        wal_path: Optional[str | Path] = None,
        database_dir: Optional[str | Path] = None,
        debounce_seconds: float = 5.0,
        loop: Optional[asyncio.AbstractEventLoop] = None,
    ):
        self.callback = callback
        self.wal_path = Path(wal_path or DEFAULT_WAL_PATH).expanduser().resolve()
        self.database_dir = (
            Path(database_dir or (self.wal_path.parent if self.wal_path else DEFAULT_PHOTOS_DATABASE_DIR))
            .expanduser()
            .resolve()
        )
        self.debounce_seconds = max(0.01, float(debounce_seconds))
        self.loop = loop

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._debounce_timer: Optional[threading.Timer] = None
        self._lock = threading.Lock()
        self._last_event_time: Optional[float] = None
        self._trigger_count = 0

    def start(self) -> None:
        """Start the background watcher thread."""
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="dayvault-wal-watcher",
                daemon=True,
            )
            self._thread.start()
            logger.info(
                "Started macOS WAL reactive watcher on %s (debounce: %.1fs)",
                self.wal_path,
                self.debounce_seconds,
            )

    def stop(self) -> None:
        """Stop the background watcher and cancel any pending debounce timer."""
        with self._lock:
            self._stop_event.set()
            if self._debounce_timer:
                self._debounce_timer.cancel()
                self._debounce_timer = None

        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        logger.info("Stopped macOS WAL reactive watcher.")

    def is_running(self) -> bool:
        """Return True if the background watcher thread is alive."""
        return bool(self._thread and self._thread.is_alive() and not self._stop_event.is_set())

    def trigger_now(self) -> None:
        """Manually fire the debounce timer immediately (bypassing remaining wait)."""
        self._on_change_detected()

    def status(self) -> Dict[str, Any]:
        """Return the current telemetry and health of the watcher."""
        return {
            "running": self.is_running(),
            "wal_path": str(self.wal_path),
            "wal_exists": self.wal_path.exists(),
            "database_dir": str(self.database_dir),
            "database_dir_exists": self.database_dir.exists(),
            "debounce_seconds": self.debounce_seconds,
            "trigger_count": self._trigger_count,
            "last_event_at": (
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._last_event_time))
                if self._last_event_time
                else None
            ),
        }

    # ------------------------------------------------------------------
    # Internal Event & Debounce Loop
    # ------------------------------------------------------------------
    def _on_change_detected(self) -> None:
        """Handle a detected file change with sliding window debounce."""
        with self._lock:
            self._last_event_time = time.time()
            if self._debounce_timer:
                self._debounce_timer.cancel()

            self._debounce_timer = threading.Timer(
                self.debounce_seconds,
                self._fire_callback,
            )
            self._debounce_timer.daemon = True
            self._debounce_timer.start()

    def _fire_callback(self) -> None:
        """Invoke the configured callback after the debounce period settles."""
        with self._lock:
            self._debounce_timer = None
            self._trigger_count += 1

        logger.info("WAL watcher debounce settled; invoking sync callback.")
        try:
            res = self.callback("fsevents")
            if inspect.isawaitable(res):
                if self.loop and self.loop.is_running():
                    asyncio.run_coroutine_threadsafe(res, self.loop)
                else:
                    asyncio.run(res)
        except Exception as exc:
            logger.warning("Error invoking WAL watcher callback: %s", exc)

    def _run_loop(self) -> None:
        """Main kernel event loop using kqueue."""
        try:
            kq = select.kqueue()
        except (AttributeError, OSError) as e:
            logger.warning("kqueue not available (%s); fallback to polling mode", e)
            self._run_fallback_polling()
            return

        watched_fds: Dict[int, str] = {}

        def _open_and_register(path: Path) -> Optional[int]:
            if not path.exists():
                return None
            try:
                fd = os.open(str(path), os.O_RDONLY)
                event = select.kevent(
                    fd,
                    filter=select.KQ_FILTER_VNODE,
                    flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                    fflags=_VNODE_FFLAGS,
                )
                kq.control([event], 0, 0)
                watched_fds[fd] = str(path)
                return fd
            except OSError as exc:
                logger.debug("Could not register kqueue watcher on %s: %s", path, exc)
                return None

        try:
            # Register directory and WAL file if they exist
            _open_and_register(self.database_dir)
            _open_and_register(self.wal_path)

            while not self._stop_event.is_set():
                # Re-check if WAL file appeared or was replaced
                wal_fd = next((fd for fd, p in watched_fds.items() if p == str(self.wal_path)), None)
                if wal_fd is None and self.wal_path.exists():
                    _open_and_register(self.wal_path)

                try:
                    events = kq.control(None, 4, 1.0)
                except OSError:
                    if self._stop_event.is_set():
                        break
                    continue

                if events:
                    has_change = False
                    for ev in events:
                        # If a file was renamed/deleted, close its fd
                        if ev.fflags & (
                            getattr(select, "KQ_NOTE_REVOKE", 0)
                            | getattr(select, "KQ_NOTE_RENAME", 0)
                        ):
                            closed_fd = ev.ident
                            if closed_fd in watched_fds:
                                try:
                                    os.close(closed_fd)
                                except OSError:
                                    pass
                                del watched_fds[closed_fd]
                        has_change = True

                    if has_change:
                        self._on_change_detected()

        finally:
            for fd in list(watched_fds.keys()):
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                kq.close()
            except Exception:
                pass

    def _run_fallback_polling(self) -> None:
        """Lightweight stat polling fallback for non-kqueue environments."""
        last_mtime: Optional[float] = None
        poll_interval = min(0.5, max(0.05, self.debounce_seconds))
        while not self._stop_event.is_set():
            if self.wal_path.exists():
                try:
                    mtime = self.wal_path.stat().st_mtime
                    if last_mtime is not None and mtime > last_mtime:
                        self._on_change_detected()
                    last_mtime = mtime
                except OSError:
                    pass
            self._stop_event.wait(timeout=poll_interval)
