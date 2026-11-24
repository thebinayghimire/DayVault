"""
dayvault.fetch
~~~~~~~~~~~~~~

On-demand Telegram media retrieval for the gallery browser.

Browsing is SQLite-first: the timeline, metadata, tags and thumbnails never
touch the network. The ``MediaFetcher`` is the only path that contacts Telegram
from the gallery, and it does so lazily when a preview, a video (motion), or an
original download is requested for an asset whose file is not on disk.

Design:

- Downloads land in ``<preview-cache-root>/media/`` as mode ``0600`` files keyed
  by asset id, so the LRU cap and ``dayvault cache-clear`` cover them too.
- Live Photo motion twins are fetched together from their companion Telegram
  message.
- At most ``MAX_CONCURRENT`` byte downloads run at once.
- Telegram flood waits are honoured (a bounded sleep) and surfaced as a
  user-visible ``flood`` state with ``retry_after``.
- The engine's shared Telegram client is used directly; the coordinator lock is
  never taken, so there is no deadlock with the sync loop.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from telethon.errors import FloodWaitError

from dayvault.preview import cache_dir
from dayvault.security import sanitize_error
from dayvault.tracker import SUCCESS_STATUSES, UploadTracker

logger = logging.getLogger("dayvault.fetch")

MAX_CONCURRENT = 3
MEDIA_SUBDIR = "media"
MAX_FLOOD_WAIT_SECONDS = 30
FLOOD_RETRY_LIMIT = 2


class FetchError(Exception):
    """Base error for the on-demand media fetcher."""


class FetchUnavailableError(FetchError):
    """Raised when an asset cannot be fetched (no Telegram message, etc.)."""


class FetchNotFoundError(FetchUnavailableError):
    """Raised when the ledger row does not exist."""


def _safe_ext(name: str, fallback: str = "") -> str:
    suffix = Path(name or "").suffix
    if (
        suffix
        and len(suffix) <= 12
        and all(ch.isalnum() or ch in "._-" for ch in suffix)
    ):
        return suffix
    return fallback


class MediaFetcher:
    """Single worker pool that downloads Telegram media into the LRU cache."""

    def __init__(
        self,
        *,
        engine,
        tracker: UploadTracker,
        events=None,
        cache_root: Optional[str | Path] = None,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        max_concurrent: int = MAX_CONCURRENT,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.engine = engine
        self.tracker = tracker
        self.events = events
        self.loop = loop
        self._max_concurrent = max(1, int(max_concurrent))
        self._clock = clock

        self.root = Path(cache_root or cache_dir()).expanduser().resolve() / MEDIA_SUBDIR
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            os.chmod(self.root, 0o700)
        except OSError:  # pragma: no cover - defensive
            pass

        self._semaphore = asyncio.Semaphore(self._max_concurrent)
        self._lock = threading.RLock()
        self._tasks: Dict[int, asyncio.Task] = {}
        self._states: Dict[int, Dict[str, Any]] = {}
        self._closed = False

    # ------------------------------------------------------------------
    # Paths / cache status
    # ------------------------------------------------------------------
    def _row(self, asset_id: int) -> Optional[Dict[str, Any]]:
        try:
            return self.tracker.get_upload(asset_id)
        except Exception:  # pragma: no cover - defensive
            return None

    def path_for(self, asset_id: int, row: Optional[Dict[str, Any]] = None) -> Path:
        row = row or self._row(asset_id) or {}
        ext = _safe_ext(str(row.get("original_filename") or ""))
        return self.root / f"asset_{int(asset_id)}{ext}"

    def companion_path_for(
        self, asset_id: int, row: Optional[Dict[str, Any]] = None
    ) -> Path:
        row = row or self._row(asset_id) or {}
        ext = _safe_ext(str(row.get("companion_filename") or ""), ".mov")
        return self.root / f"asset_{int(asset_id)}.companion{ext}"

    def is_cached(self, asset_id: int, row: Optional[Dict[str, Any]] = None) -> bool:
        path = self.path_for(asset_id, row)
        return path.exists() and path.stat().st_size > 0

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------
    def _snapshot(self, asset_id: int, state: str) -> Dict[str, Any]:
        return {
            "asset_id": int(asset_id),
            "state": state,
            "stage": None,
            "percent": None,
            "bytes_transferred": 0,
            "total_bytes": 0,
            "size_bytes": None,
            "path": None,
            "retry_after": None,
            "error": None,
            "updated_at": self._utc_iso(),
        }

    @staticmethod
    def _utc_iso() -> str:
        import datetime as _dt

        return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")

    def _set(self, asset_id: int, **changes: Any) -> Dict[str, Any]:
        with self._lock:
            state = self._states.setdefault(
                int(asset_id), self._snapshot(int(asset_id), "queued")
            )
            state.update(changes)
            state["updated_at"] = self._utc_iso()
            return dict(state)

    def state(self, asset_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            state = self._states.get(int(asset_id))
            return dict(state) if state else None

    def all_states(self) -> Dict[int, Dict[str, Any]]:
        with self._lock:
            return {key: dict(state) for key, state in self._states.items()}

    # ------------------------------------------------------------------
    # Scheduling
    # ------------------------------------------------------------------
    def start(self, asset_id: int) -> Dict[str, Any]:
        """Schedule a fetch and return the current (public) state immediately."""
        asset_id = int(asset_id)
        if self._closed:
            raise FetchError("The media fetcher is closed.")
        loop = self.loop
        if loop is None or loop.is_closed():
            raise FetchError("The media fetcher event loop is not running.")

        with self._lock:
            existing = self._states.get(asset_id)
            if existing and existing["state"] in ("queued", "fetching"):
                return dict(existing)
            task = self._tasks.get(asset_id)
            if task is not None and not task.done():
                return dict(existing or self._snapshot(asset_id, "queued"))
            self._states[asset_id] = self._snapshot(asset_id, "queued")

        future = asyncio.run_coroutine_threadsafe(self._run(asset_id), loop)
        future.add_done_callback(lambda _future: self._task_done(asset_id, _future))
        return dict(self._states[asset_id])

    def _task_done(self, asset_id: int, future: "asyncio.Future[None]") -> None:
        with self._lock:
            self._tasks.pop(asset_id, None)
        try:
            future.result()
        except asyncio.CancelledError:
            self._set(asset_id, state="cancelled", error="Cancelled.")
        except Exception as exc:  # pragma: no cover - handled inside _run
            logger.debug("Media fetch task exited with: %s", type(exc).__name__)

    # ------------------------------------------------------------------
    # Worker
    # ------------------------------------------------------------------
    def _load_restorable(self, asset_id: int) -> Dict[str, Any]:
        row = self.tracker.get_upload(asset_id)
        if not row:
            raise FetchNotFoundError("Asset not found.")
        if row.get("status") not in SUCCESS_STATUSES:
            raise FetchUnavailableError("Only successfully uploaded assets can be fetched.")
        if not row.get("telegram_message_id"):
            raise FetchUnavailableError("This asset has no Telegram message to fetch.")
        return row

    async def _run(self, asset_id: int) -> None:
        async with self._semaphore:
            await self._fetch_asset(asset_id)

    async def _fetch_asset(self, asset_id: int) -> None:
        try:
            row = self._load_restorable(asset_id)
        except FetchError as exc:
            self._set(asset_id, state="error", error=str(exc))
            return

        self._set(asset_id, state="fetching", stage="locating", percent=0.0)
        for attempt in range(FLOOD_RETRY_LIMIT + 1):
            try:
                telegram = await self.engine.require_telegram()
                client = getattr(telegram, "client", None) or telegram
                message = await client.get_messages(
                    "me", ids=int(row["telegram_message_id"])
                )
                if isinstance(message, list):
                    message = message[0] if message else None
                if message is None or not getattr(message, "media", None):
                    raise FetchUnavailableError(
                        "The Telegram media for this asset is no longer available."
                    )

                target = self.path_for(asset_id, row)
                await self._download(
                    asset_id, client, message, target, row, stage="download"
                )

                # Live Photo motion twin
                comp_id = row.get("companion_telegram_message_id")
                if row.get("is_live_photo") and comp_id:
                    comp_message = await client.get_messages("me", ids=int(comp_id))
                    if isinstance(comp_message, list):
                        comp_message = comp_message[0] if comp_message else None
                    if comp_message and getattr(comp_message, "media", None):
                        companion = self.companion_path_for(asset_id, row)
                        await self._download(
                            asset_id,
                            client,
                            comp_message,
                            companion,
                            row,
                            stage="companion",
                        )

                self._set(
                    asset_id,
                    state="success",
                    stage="done",
                    percent=100.0,
                    path=str(target),
                    size_bytes=target.stat().st_size,
                    error=None,
                    retry_after=None,
                )
                self._publish("media_fetched", asset_id, {"path": str(target)})
                return
            except FloodWaitError as exc:
                retry_after = min(
                    max(int(getattr(exc, "seconds", 0) or 0), 1), MAX_FLOOD_WAIT_SECONDS
                )
                if attempt >= FLOOD_RETRY_LIMIT:
                    self._set(
                        asset_id,
                        state="flood",
                        stage=None,
                        percent=None,
                        retry_after=retry_after,
                        error=f"Telegram rate limit reached; try again in {retry_after}s.",
                    )
                    self._publish("media_flood", asset_id, {"retry_after": retry_after})
                    return
                self._set(
                    asset_id,
                    state="flood",
                    stage="waiting",
                    retry_after=retry_after,
                    error=f"Rate limited; retrying in {retry_after}s.",
                )
                self._publish("media_flood", asset_id, {"retry_after": retry_after})
                await asyncio.sleep(retry_after)
                self._set(asset_id, state="fetching", stage="locating", percent=0.0)
            except asyncio.CancelledError:
                self._set(asset_id, state="cancelled", error="Cancelled.")
                raise
            except Exception as exc:
                self._set(
                    asset_id,
                    state="error",
                    stage=None,
                    percent=None,
                    error=sanitize_error(exc, 300),
                )
                self._publish("media_fetch_failed", asset_id, {})
                return

    async def _download(
        self,
        asset_id: int,
        client,
        message,
        target: Path,
        row: Dict[str, Any],
        *,
        stage: str,
    ) -> None:
        expected_size = int(row.get("telegram_file_size") or 0)
        temp = target.with_name(f".{target.name}.part")
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass

        self._set(
            asset_id,
            state="fetching",
            stage=stage,
            percent=0.0,
            bytes_transferred=0,
            total_bytes=expected_size,
        )
        last = {"percent": -1.0, "at": 0.0}

        def progress(current: int, total: int) -> None:
            total_bytes = int(total or expected_size or 0)
            current_bytes = int(current or 0)
            percent = (
                round(current_bytes / total_bytes * 100, 1) if total_bytes else None
            )
            now = self._clock()
            if (
                percent is not None
                and last["percent"] >= 0
                and abs(percent - last["percent"]) < 0.5
                and now - last["at"] < 0.5
            ):
                return
            last["percent"] = -1.0 if percent is None else percent
            last["at"] = now
            self._set(
                asset_id,
                state="fetching",
                stage=stage,
                percent=percent,
                bytes_transferred=current_bytes,
                total_bytes=total_bytes,
            )
            self._publish(
                "media_fetch_progress",
                asset_id,
                {"percent": percent, "bytes_transferred": current_bytes},
            )

        downloaded = await client.download_media(
            message, file=str(temp), progress_callback=progress
        )
        if not temp.exists() or temp.stat().st_size <= 0:
            raise FetchUnavailableError("Telegram did not deliver the media.")
        os.chmod(temp, 0o600)
        os.replace(temp, target)
        os.chmod(target, 0o600)

    def _publish(self, event_type: str, asset_id: int, extra: Dict[str, Any]) -> None:
        if self.events is None:
            return
        try:
            self.events.publish(
                event_type, {"asset_id": int(asset_id), **extra}
            )
        except Exception:  # pragma: no cover - defensive
            pass

    # ------------------------------------------------------------------
    # Teardown
    # ------------------------------------------------------------------
    def close(self) -> None:
        self._closed = True
        with self._lock:
            tasks = list(self._tasks.values())
            self._tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
