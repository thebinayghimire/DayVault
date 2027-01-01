"""
dayvault.scheduler
~~~~~~~~~~~~~~~~~~
Autonomous scheduling for DayVault backups.

The scheduler never uploads anything itself. When a session is due it asks the
single :class:`dayvault.coordinator.SyncCoordinator` to start one, so scheduled
and manual runs can never overlap.

Schedules are persisted in the normal settings store. Next-run times are
derived from the last recorded sync session, which allows catch-up after the
Mac sleeps or the app restarts.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import logging
import threading
from typing import Any, Callable, Dict, Optional

from dayvault.coordinator import USB_PLUG_IN_TRIGGER, SyncBusyError, SyncCoordinator
from dayvault.events import EventBus
from dayvault.settings import SettingsStore
from dayvault.system_monitor import SystemMonitor, evaluate_power_policy

logger = logging.getLogger("dayvault.scheduler")

INTERVAL_OPTIONS = {
    "realtime": None,  # uses realtime_interval_seconds
    "hourly": _dt.timedelta(hours=1),
    "every_6h": _dt.timedelta(hours=6),
    "every_12h": _dt.timedelta(hours=12),
    "continuous": None,  # uses continuous_interval_minutes
}
DAILY_TIMES = {"daily_02": (2, 0), "daily_08": (8, 0)}
RETRY_SOON_SECONDS = 300
MAX_IDLE_SECONDS = 300
BUSY_RECHECK_SECONDS = 5
USB_POLL_SECONDS = 1.0
USB_RETRY_SECONDS = 20


def _now_utc() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _parse_iso(value: Optional[str]) -> Optional[_dt.datetime]:
    if not value:
        return None
    try:
        parsed = _dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.astimezone(_dt.timezone.utc)


def _local_boundary(now: _dt.datetime, hour: int, minute: int) -> _dt.datetime:
    local_now = now.astimezone()
    boundary = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return boundary


def compute_next_run(
    settings: Dict[str, Any],
    now: Optional[_dt.datetime] = None,
    last_started: Optional[_dt.datetime] = None,
) -> Optional[_dt.datetime]:
    """
    Return the next UTC run time, or None when automation is disabled.

    Overdue schedules return ``now`` so the next tick performs one catch-up run.
    """
    if not settings.get("auto_sync_enabled"):
        return None
    if settings.get("automation_paused"):
        return None

    schedule = settings.get("schedule", "hourly")
    if schedule == "disabled":
        return None

    now = (now or _now_utc()).astimezone(_dt.timezone.utc)
    last_started = (
        last_started.astimezone(_dt.timezone.utc) if last_started else None
    )
    if last_started is None:
        return now

    if schedule in DAILY_TIMES:
        hour, minute = DAILY_TIMES[schedule]
        boundary = _local_boundary(now, hour, minute).astimezone(_dt.timezone.utc)
        if boundary > now:
            return boundary
        if last_started < boundary - _dt.timedelta(minutes=1):
            return now
        return _local_boundary(
            now + _dt.timedelta(days=1), hour, minute
        ).astimezone(_dt.timezone.utc)

    if schedule == "realtime":
        interval = _dt.timedelta(
            seconds=max(15, int(settings.get("realtime_interval_seconds", 60) or 60))
        )
    elif schedule == "continuous":
        interval = _dt.timedelta(
            minutes=max(5, int(settings.get("continuous_interval_minutes", 15) or 15))
        )
    else:
        interval = INTERVAL_OPTIONS.get(schedule, _dt.timedelta(hours=1))

    candidate = last_started + interval
    if candidate <= now:
        return now
    return candidate


class Scheduler:
    """Background schedule loop with injectable clock for tests."""

    def __init__(
        self,
        coordinator: SyncCoordinator,
        tracker,
        settings: SettingsStore,
        events: EventBus,
        monitor: Optional[SystemMonitor] = None,
        *,
        now: Optional[Callable[[], _dt.datetime]] = None,
        usb_probe: Optional[Callable[[], Optional[int]]] = None,
    ):
        self.coordinator = coordinator
        self.tracker = tracker
        self.settings = settings
        self.events = events
        self.monitor = monitor or SystemMonitor()
        self._now = now or _now_utc
        self._usb_probe = usb_probe
        self._usb_monitoring = False
        self._usb_connection_id: Optional[int] = None
        self._usb_pending = False
        self._usb_attempted = False
        self._usb_retry_at: Optional[_dt.datetime] = None

        self._lock = threading.RLock()
        self._status: Dict[str, Any] = {
            "running": False,
            "next_run_at": None,
            "next_run_reason": None,
            "last_tick_at": None,
            "last_skip_reason": None,
            "last_action": None,
        }
        self._task: Optional[asyncio.Task] = None
        self._wake: Optional[asyncio.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stopping = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    @property
    def running(self) -> bool:
        task = self._task
        return task is not None and not task.done()

    async def start(self) -> None:
        if self.running:
            return
        self._stopping = False
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._task = asyncio.create_task(self._loop_run())
        self._set_status(running=True)
        self.events.publish("scheduler_started", {"schedule": self.settings.get().get("schedule")})

    async def stop(self) -> None:
        self._stopping = True
        self._signal_wake()
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._set_status(running=False, next_run_at=None)

    async def wake(self) -> None:
        """Recompute the schedule after a settings change."""
        self._signal_wake()
        self._refresh_next_run()
        self.events.publish("scheduler_wake", {"message": "Schedule recalculated."})

    def prompt_wake(self) -> None:
        """
        Thread-safe wake used by the HTTP server after a settings update.

        The scheduler's loop may live in the main thread while HTTP runs in a
        worker thread, so signalling must go through ``call_soon_threadsafe``.
        """
        self._signal_wake()

    def _signal_wake(self) -> None:
        loop = self._loop
        event = self._wake
        if event is None:
            return
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(event.set)
                return
            except RuntimeError:
                pass
        try:
            event.set()
        except RuntimeError:
            pass

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------
    def _set_status(self, **changes: Any) -> None:
        with self._lock:
            self._status.update(changes)

    def snapshot(self) -> Dict[str, Any]:
        settings = self.settings.get()
        with self._lock:
            status = dict(self._status)
        status["auto_sync_enabled"] = bool(settings.get("auto_sync_enabled"))
        status["automation_paused"] = bool(settings.get("automation_paused"))
        status["schedule"] = settings.get("schedule")
        next_run = _parse_iso(status.get("next_run_at"))
        if next_run is not None:
            status["next_run_in_seconds"] = max(
                0, int((next_run - self._now()).total_seconds())
            )
        else:
            status["next_run_in_seconds"] = None
        return status

    def _last_started(self, *, full_scan_only: bool = False) -> Optional[_dt.datetime]:
        try:
            session = self.tracker.get_last_sync_session(full_scan_only=full_scan_only)
        except Exception:
            return None
        if not session:
            return None
        return _parse_iso(session.get("started_at"))

    def _next_run(
        self,
        settings: Dict[str, Any],
        requested_at: Optional[str],
        now: _dt.datetime,
    ) -> tuple[Optional[_dt.datetime], str]:
        trigger = "realtime" if settings.get("schedule") == "realtime" else "scheduled"
        if (
            not settings.get("auto_sync_enabled")
            or settings.get("automation_paused")
            or settings.get("schedule") == "disabled"
        ):
            return None, trigger

        last_started = self._last_started()
        if last_started is None:
            return now, "scheduled"
        request = _parse_iso(requested_at)
        if request is not None:
            last_full_scan = self._last_started(full_scan_only=True)
            if last_full_scan is None or last_full_scan < request:
                return now, "scheduled"
        return compute_next_run(settings, now, last_started), trigger

    def _refresh_next_run(self, now: Optional[_dt.datetime] = None) -> Optional[_dt.datetime]:
        settings, requested_at = self.settings.get_auto_backup_settings()
        next_run, _ = self._next_run(settings, requested_at, now or self._now())
        self._set_status(next_run_at=next_run.isoformat() if next_run else None)
        return next_run

    # ------------------------------------------------------------------
    # Tick / loop
    # ------------------------------------------------------------------
    def _environment_block(self, settings: Dict[str, Any]):
        try:
            power = self.monitor.get_power_status()
            should_pause, reason = evaluate_power_policy(power, settings)
            if should_pause:
                return reason or "Power conditions require a pause."
        except Exception:
            pass
        try:
            if self.monitor.get_network_status() == "offline":
                return "No network connection."
        except Exception:
            pass
        return None

    def _set_usb_connection(self, connection_id: Optional[int]) -> None:
        if connection_id != self._usb_connection_id:
            self._usb_connection_id = connection_id
            self._usb_pending = connection_id is not None
            self._usb_attempted = False
            self._usb_retry_at = None

    def _retry_usb_after_delay(self, now: _dt.datetime) -> _dt.datetime:
        self._usb_retry_at = now + _dt.timedelta(seconds=USB_RETRY_SECONDS)
        return self._usb_retry_at

    async def tick(self) -> str:
        """Evaluate the next scheduled run and any USB attachment."""
        now = self._now()
        settings, requested_at = self.settings.get_auto_backup_settings()
        self._set_status(last_tick_at=now.isoformat())
        usb_probe = self._usb_probe if settings.get("media_source") == "usb" else None
        self._usb_monitoring = False
        if usb_probe is None:
            self._set_usb_connection(None)

        if not settings.get("auto_sync_enabled"):
            self._set_usb_connection(None)
            self._set_status(next_run_at=None, last_action="disabled", last_skip_reason=None)
            return "disabled"
        if settings.get("automation_paused"):
            self._set_status(next_run_at=None, last_action="paused", last_skip_reason="Automation paused.")
            return "paused"
        if settings.get("schedule") == "disabled":
            self._set_usb_connection(None)
            self._set_status(next_run_at=None, last_action="disabled", last_skip_reason="Schedule disabled.")
            return "disabled"

        if usb_probe is not None:
            self._usb_monitoring = True
            try:
                self._set_usb_connection(await asyncio.to_thread(usb_probe))
            except Exception:
                logger.debug("USB connection probe failed", exc_info=True)
                return "usb_probe_failed"
            if self._usb_connection_id is None:
                self._set_status(
                    next_run_at=None, last_action="usb_disconnected",
                    last_skip_reason="Waiting for a USB iPhone or camera.",
                )
                return "usb_disconnected"
            if self.settings.get() != settings:
                return "settings_changed"

        next_run, trigger = self._next_run(settings, requested_at, now)
        if self.coordinator.is_running():
            self._set_status(
                next_run_at=next_run.isoformat() if next_run else None,
                last_action="busy",
                last_skip_reason="A sync session is already running.",
            )
            return "busy"

        if self._usb_attempted:
            self._usb_attempted = False
            outcome = self.coordinator.snapshot()
            if outcome.get("trigger") == USB_PLUG_IN_TRIGGER and (
                outcome.get("auth_required") == "usb" or outcome.get("last_status") == "skipped"
            ):
                self._usb_pending = True
                self._retry_usb_after_delay(now)

        if usb_probe is not None:
            if self._usb_retry_at is not None and self._usb_retry_at > now:
                self._set_status(next_run_at=self._usb_retry_at.isoformat(), last_action="usb_retry_wait")
                return "usb_retry_wait"
            if self._usb_pending:
                next_run, trigger = now, USB_PLUG_IN_TRIGGER
            elif next_run is None or next_run > now:
                self._set_status(
                    next_run_at=next_run.isoformat() if next_run else None,
                    last_action="waiting", last_skip_reason=None,
                )
                return "waiting"

        block = self._environment_block(settings)
        if block:
            retry_at = (
                self._retry_usb_after_delay(now) if usb_probe is not None
                else now + _dt.timedelta(seconds=RETRY_SOON_SECONDS)
            )
            self._set_status(
                next_run_at=retry_at.isoformat(),
                last_action="environment_blocked",
                last_skip_reason=block,
            )
            self.events.publish(
                "scheduler_blocked", {"reason": block}, level="warning"
            )
            return "environment_blocked"

        self._set_status(next_run_at=next_run.isoformat() if next_run else None)
        if next_run is None or next_run > now:
            self._set_status(last_action="waiting", last_skip_reason=None)
            return "waiting"

        try:
            await self.coordinator.request_start(trigger=trigger)
        except SyncBusyError:
            self._set_status(last_action="busy", last_skip_reason="A sync session is already running.")
            return "busy"

        if trigger == USB_PLUG_IN_TRIGGER:
            self._usb_pending = False
            self._usb_attempted = True
        self._usb_retry_at = None
        self._refresh_next_run()
        self._set_status(last_action="started", last_skip_reason=None)
        self.events.publish(
            "scheduler_started_sync",
            {"trigger": trigger, "next_run_at": self.snapshot().get("next_run_at")},
        )
        return "started"

    def _idle_delay(self) -> float:
        if self._usb_monitoring:
            return USB_POLL_SECONDS
        with self._lock:
            next_run_at = self._status.get("next_run_at")
            busy = self._status.get("last_action") == "busy"
        next_run = _parse_iso(next_run_at)
        if next_run is None:
            return MAX_IDLE_SECONDS
        remaining = (next_run - self._now()).total_seconds()
        minimum = BUSY_RECHECK_SECONDS if busy else 1.0
        return min(MAX_IDLE_SECONDS, max(minimum, remaining))

    async def _loop_run(self) -> None:
        logger.info("Scheduler loop started.")
        try:
            while not self._stopping:
                event = self._wake
                if event is None:
                    return
                event.clear()
                try:
                    await self.tick()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Scheduler tick failed")

                try:
                    await asyncio.wait_for(event.wait(), timeout=self._idle_delay())
                except asyncio.TimeoutError:
                    pass
                except asyncio.CancelledError:
                    raise
        finally:
            self._set_status(running=False)
            logger.info("Scheduler loop stopped.")
