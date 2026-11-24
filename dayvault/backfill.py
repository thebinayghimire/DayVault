"""
dayvault.backfill
~~~~~~~~~~~~~~~~~

Resumable, idempotent metadata backfill for the gallery.

The gallery is SQLite-first, so older uploads that predate the gallery can be
indexed in bulk: for every ledger row without an ``asset_meta`` row (or with a
stale ``meta_version`` when ``redownload`` is enabled), the same extraction
pipeline used at ingest time is re-run and a thumbnail is (re)generated.

Safety properties:

- Never runs concurrently with a live sync: callers pass a busy-check.
- Stops early when the machine is on battery below a threshold or offline.
- Honours cancellation between assets.
- Idempotent and resumable: candidates are re-derived from the ledger each run.
- ``limit`` bounds the number of assets processed per invocation.
- Progress (and completion) is published over the dashboard SSE stream when an
  ``EventBus`` is supplied.
- Extraction failures never block the run; problem assets are skipped and
  simply retried on the next run (meta rows are only written on success).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from dayvault.metadata import META_VERSION, extract_and_store, get_thumb_store
from dayvault.security import sanitize_error, sanitize_text
from dayvault.tracker import SUCCESS_STATUSES, UploadTracker

logger = logging.getLogger("dayvault.backfill")

LOW_BATTERY_THRESHOLD = 20  # percent
BACKFILL_LIMIT = 200


class BackfillError(Exception):
    """Raised for fatal backfill problems (guards, missing tracker, ...)."""


class BackfillBusyError(BackfillError):
    """Raised when a backfill is already running."""


class BackfillCancelledError(BackfillError):
    """Raised when the backfill is cancelled by the user."""


def _utc_now() -> str:
    import datetime as _dt

    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


class BackfillRunner:
    """Run metadata + thumbnail backfill over the uploads ledger."""

    def __init__(
        self,
        tracker: UploadTracker,
        *,
        monitor=None,
        events=None,
        limit: int = BACKFILL_LIMIT,
        redownload: bool = False,
        is_busy: Optional[Callable[[], bool]] = None,
        progress: Optional[Callable[[Dict[str, Any]], None]] = None,
        clock=time.monotonic,
    ):
        self.tracker = tracker
        self.monitor = monitor
        self.events = events
        self.limit = max(1, min(int(limit), 10_000))
        self.redownload = bool(redownload)
        self._is_busy = is_busy
        self._progress = progress
        self._clock = clock
        self._cancel = threading.Event()
        self._lock = threading.RLock()
        self._state: Dict[str, Any] = {
            "active": False,
            "state": "idle",
            "done": 0,
            "total": 0,
            "current_asset_id": None,
            "current_filename": None,
            "skipped": 0,
            "failed": 0,
            "started_at": None,
            "completed_at": None,
            "last_error": None,
            "limit": self.limit,
            "redownload": self.redownload,
        }

    # ------------------------------------------------------------------
    # State / cancellation
    # ------------------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def request_cancel(self) -> None:
        self._cancel.set()

    def _update(self, **changes: Any) -> None:
        with self._lock:
            self._state.update(changes)

    def _publish(self, event_type: str, extra: Optional[Dict[str, Any]] = None) -> None:
        if self.events is None:
            return
        try:
            self.events.publish(
                event_type,
                {"done": self._state["done"], "total": self._state["total"], **(extra or {})},
            )
        except Exception:  # pragma: no cover - defensive
            pass

    # ------------------------------------------------------------------
    # Guards
    # ------------------------------------------------------------------
    def _check_guards(self) -> Optional[str]:
        """Return a human-readable reason when the run must stop, else None."""
        if self._cancel.is_set():
            return "cancelled"
        if self._is_busy is not None:
            try:
                if self._is_busy():
                    return "another sync is running"
            except Exception:  # pragma: no cover - defensive
                pass
        if self.monitor is not None:
            try:
                power = self.monitor.get_power_snapshot() or {}
                if power.get("available") is False:
                    return "power state unavailable"
                source = (power.get("source") or "").upper()
                battery = power.get("battery_percent")
                if source != "AC" and battery is not None and battery < LOW_BATTERY_THRESHOLD:
                    return f"battery at {battery}% (below {LOW_BATTERY_THRESHOLD}%)"
            except Exception:  # pragma: no cover - defensive
                pass
            try:
                network = self.monitor.get_network_status()
                if network in ("offline", "disconnected"):
                    return "network is offline"
            except Exception:  # pragma: no cover - defensive
                pass
        return None

    # ------------------------------------------------------------------
    # Candidate scan
    # ------------------------------------------------------------------
    def candidates(self) -> List[int]:
        """Ledger rows missing metadata (or stale when redownload)."""
        params: List[Any] = list(SUCCESS_STATUSES)
        stale_clause = ""
        if self.redownload:
            stale_clause = "OR (m.asset_id IS NOT NULL AND m.meta_version < ?)"
            params.append(META_VERSION)
        params.append(self.limit)
        with self.tracker._lock:
            rows = self.tracker.conn.execute(
                f"""
                SELECT u.id FROM uploads u
                LEFT JOIN asset_meta m ON m.asset_id = u.id
                WHERE u.status IN ({", ".join("?" for _ in SUCCESS_STATUSES)})
                  AND (m.asset_id IS NULL {stale_clause})
                ORDER BY u.id ASC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        return [int(row["id"]) for row in rows]

    # ------------------------------------------------------------------
    # Per-asset work
    # ------------------------------------------------------------------
    def _local_path(self, row: Dict[str, Any]) -> Optional[str]:
        exported = row.get("exported_path")
        if not exported or exported == "icloud_stream_transient":
            return None
        from pathlib import Path

        path = Path(str(exported)).expanduser()
        if not path.is_absolute() or not path.exists():
            return None
        return str(path)

    def _process(self, asset_id: int) -> Tuple[str, str]:
        """Extract + thumbnail one asset. Returns (status, detail)."""
        row = self.tracker.get_upload(asset_id)
        if not row:
            return "skipped", "ledger row missing"
        self._update(
            current_asset_id=asset_id,
            current_filename=sanitize_text(row.get("original_filename"), 200),
        )
        path = self._local_path(row)
        if path is None:
            return "skipped", "source file not available locally"
        result = extract_and_store(self.tracker, asset_id, path)
        if result is None:
            return "failed", "extraction produced no metadata"
        return "done", ""

    # ------------------------------------------------------------------
    # Run
    # ------------------------------------------------------------------
    def run(self) -> Dict[str, Any]:
        """Run one bounded backfill pass synchronously."""
        if self._state["active"]:
            raise BackfillBusyError("A backfill is already running.")
        reason = self._check_guards()
        if reason:
            self._update(state="idle", last_error=reason)
            return self.snapshot()

        candidates = self.candidates()
        total = len(candidates)
        self._update(
            active=True,
            state="running",
            done=0,
            total=total,
            skipped=0,
            failed=0,
            current_asset_id=None,
            current_filename=None,
            started_at=_utc_now(),
            completed_at=None,
            last_error=None,
        )
        self._publish("backfill_started", {"total": total})

        done = skipped = failed = 0
        try:
            for asset_id in candidates:
                reason = self._check_guards()
                if reason:
                    self._update(last_error=reason)
                    if reason == "cancelled":
                        self._publish("backfill_cancelled", {})
                    break
                status, detail = self._process(asset_id)
                if status == "done":
                    done += 1
                elif status == "skipped":
                    skipped += 1
                else:
                    failed += 1
                    logger.debug(
                        "Backfill skipped asset %s: %s",
                        asset_id,
                        sanitize_text(detail, 160),
                    )
                self._update(done=done, skipped=skipped, failed=failed)
                self._publish(
                    "backfill_progress",
                    {
                        "asset_id": asset_id,
                        "status": status,
                        "detail": sanitize_text(detail, 160),
                    },
                )
                if self._progress is not None:
                    try:
                        self._progress(self.snapshot())
                    except Exception:  # pragma: no cover - defensive
                        pass
        finally:
            self._update(active=False, state="idle", completed_at=_utc_now())
        self._publish("backfill_completed", {"done": done, "skipped": skipped, "failed": failed})
        return self.snapshot()
