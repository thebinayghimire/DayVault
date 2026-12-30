"""
Tests for dayvault.scheduler — pure schedule math plus tick behavior.
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from dayvault.events import EventBus
from dayvault.scheduler import (
    RETRY_SOON_SECONDS,
    Scheduler,
    compute_next_run,
)
from dayvault.settings import SettingsStore
from dayvault.system_monitor import PowerStatus
from dayvault.tracker import UploadTracker


BASE_SETTINGS = {
    "auto_sync_enabled": True,
    "automation_paused": False,
    "schedule": "hourly",
    "continuous_interval_minutes": 15,
    "battery_pause_enabled": True,
    "battery_threshold": 20,
    "low_power_mode_pause_enabled": False,
}


def test_compute_next_run_disabled_states():
    assert compute_next_run({**BASE_SETTINGS, "auto_sync_enabled": False}) is None
    assert compute_next_run({**BASE_SETTINGS, "automation_paused": True}) is None
    assert compute_next_run({**BASE_SETTINGS, "schedule": "disabled"}) is None


def test_compute_next_run_hourly():
    now = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
    assert compute_next_run(BASE_SETTINGS, now=now) == now

    recent = now - timedelta(minutes=20)
    assert compute_next_run(BASE_SETTINGS, now=now, last_started=recent) == recent + timedelta(hours=1)

    overdue = now - timedelta(hours=3)
    assert compute_next_run(BASE_SETTINGS, now=now, last_started=overdue) == now


def test_compute_next_run_intervals():
    now = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
    recent = now - timedelta(minutes=5)
    assert compute_next_run(
        {**BASE_SETTINGS, "schedule": "every_6h"}, now=now, last_started=recent
    ) == recent + timedelta(hours=6)
    assert compute_next_run(
        {**BASE_SETTINGS, "schedule": "every_12h"}, now=now, last_started=recent
    ) == recent + timedelta(hours=12)
    assert compute_next_run(
        {**BASE_SETTINGS, "schedule": "continuous", "continuous_interval_minutes": 20},
        now=now, last_started=recent,
    ) == recent + timedelta(minutes=20)
    # Realtime runs immediately on first start
    assert compute_next_run(
        {**BASE_SETTINGS, "schedule": "realtime", "realtime_interval_seconds": 45},
        now=now,
    ) == now
    # Realtime respects interval on subsequent runs
    recent = now - timedelta(seconds=10)
    assert compute_next_run(
        {**BASE_SETTINGS, "schedule": "realtime", "realtime_interval_seconds": 45},
        now=now,
        last_started=recent,
    ) == recent + timedelta(seconds=45)


def test_compute_next_run_daily_boundary_is_local_2am():
    now = datetime(2026, 11, 14, 1, 0).astimezone()
    result = compute_next_run({**BASE_SETTINGS, "schedule": "daily_02"}, now=now, last_started=now)
    assert result is not None
    assert result.astimezone().hour == 2
    assert result.astimezone().minute == 0


def test_compute_next_run_daily_catch_up_and_tomorrow():
    now = datetime(2026, 11, 14, 12, 0).astimezone()
    boundary = compute_next_run({**BASE_SETTINGS, "schedule": "daily_02"}, now=now)
    assert boundary == now

    # If a run happened shortly after today's boundary, wait until tomorrow.
    today_local = now.astimezone().replace(hour=2, minute=5, second=0, microsecond=0)
    last = today_local.astimezone(timezone.utc)
    tomorrow = compute_next_run(
        {**BASE_SETTINGS, "schedule": "daily_02"}, now=now, last_started=last
    )
    assert tomorrow is not None
    assert tomorrow > now
    assert tomorrow.astimezone().date() == today_local.date() + timedelta(days=1)


def test_compute_next_run_daily_missed_run_catches_up():
    # At local noon with a 02:00 schedule and no run today, run immediately.
    now = datetime(2026, 11, 14, 12, 0).astimezone()
    yesterday = now - timedelta(days=1)
    result = compute_next_run(
        {**BASE_SETTINGS, "schedule": "daily_02"},
        now=now,
        last_started=yesterday,
    )
    assert result == now


class FakeCoordinator:
    def __init__(self):
        self.running = False
        self.starts = []

    def is_running(self):
        return self.running

    async def request_start(self, trigger="manual"):
        self.starts.append(trigger)
        return {"trigger": trigger}


class FakeMonitor:
    def __init__(self):
        self.power = PowerStatus(
            source="AC", battery_percent=100, charging=True, low_power_mode=False, available=True
        )
        self.network = "online"

    def get_power_status(self):
        return self.power

    def get_network_status(self, force=False):
        return self.network


@pytest.fixture
def tracker(tmp_path):
    tracker = UploadTracker(db_path=tmp_path / "test.db")
    yield tracker
    tracker.close()


@pytest.fixture
def settings(tmp_path):
    return SettingsStore(path=tmp_path / "settings.json")


@pytest.fixture
def events():
    return EventBus(history_size=100)


def build_scheduler(tracker, settings, events, clock):
    coordinator = FakeCoordinator()
    monitor = FakeMonitor()
    scheduler = Scheduler(
        coordinator=coordinator,
        tracker=tracker,
        settings=settings,
        events=events,
        monitor=monitor,
        now=lambda: clock[0],
    )
    return scheduler, coordinator, monitor


def record_past_session(tracker, started_at, trigger="scheduled"):
    session_id = f"{trigger}-{started_at.isoformat()}"
    tracker.create_sync_session(session_id, trigger, "preview", "all", started_at=started_at.isoformat())
    tracker.finish_sync_session(session_id, "completed")


@pytest.mark.asyncio
async def test_tick_starts_first_backup_immediately_then_waits_for_schedule(tracker, settings, events):
    clock = [datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)]
    settings = SettingsStore(settings.path, clock=lambda: clock[0].isoformat())
    settings.update({"auto_sync_enabled": True, "schedule": "hourly"})
    scheduler, coordinator, _ = build_scheduler(tracker, settings, events, clock)

    assert await scheduler.tick() == "started"
    assert coordinator.starts == ["scheduled"]
    record_past_session(tracker, clock[0])
    assert await scheduler.tick() == "waiting"
    snapshot = scheduler.snapshot()
    assert snapshot["auto_sync_enabled"] is True
    assert snapshot["next_run_at"] is not None
    assert snapshot["next_run_in_seconds"] == 3600

    clock[0] += timedelta(minutes=55)
    assert await scheduler.tick() == "waiting"
    assert scheduler.snapshot()["next_run_at"] == snapshot["next_run_at"]
    assert scheduler.snapshot()["next_run_in_seconds"] == 300

    clock[0] += timedelta(minutes=5)
    assert await scheduler.tick() == "started"
    assert coordinator.starts == ["scheduled", "scheduled"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"gphotos_include_older": True}, {"schedule": "realtime"}])
async def test_applying_backup_changes_runs_after_restart(tracker, settings, events, change):
    clock = [datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)]
    settings = SettingsStore(settings.path, clock=lambda: clock[0].isoformat())
    initial_schedule = "hourly" if "schedule" in change else "realtime"
    settings.update({"auto_sync_enabled": True, "media_source": "gphotos", "schedule": initial_schedule})
    record_past_session(tracker, clock[0], trigger="manual")
    scheduler, _, _ = build_scheduler(tracker, settings, events, clock)
    assert await scheduler.tick() == "waiting"

    clock[0] += timedelta(seconds=10)
    settings.update(change)
    clock[0] += timedelta(seconds=1)
    record_past_session(tracker, clock[0], trigger="realtime")
    scheduler, coordinator, monitor = build_scheduler(tracker, SettingsStore(settings.path), events, clock)
    coordinator.running = True
    assert await scheduler.tick() == "busy"
    coordinator.running = False
    monitor.network = "offline"
    assert await scheduler.tick() == "environment_blocked"
    monitor.network = "online"
    assert await scheduler.tick() == "started"
    assert coordinator.starts == ["scheduled"]
    record_past_session(tracker, clock[0])
    assert await scheduler.tick() == "waiting"
    clock[0] += timedelta(seconds=60)
    assert await scheduler.tick() == "started"
    assert coordinator.starts == ["scheduled", "realtime"]


@pytest.mark.asyncio
async def test_tick_starts_due_session(tracker, settings, events):
    clock = [datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)]
    record_past_session(tracker, clock[0] - timedelta(hours=3))
    settings.update({"auto_sync_enabled": True, "schedule": "hourly"})
    scheduler, coordinator, _ = build_scheduler(tracker, settings, events, clock)

    action = await scheduler.tick()

    assert action == "started"
    assert coordinator.starts == ["scheduled"]
    assert scheduler.snapshot()["last_action"] == "started"


@pytest.mark.asyncio
async def test_tick_respects_disabled_and_paused(tracker, settings, events):
    clock = [datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)]
    scheduler, coordinator, _ = build_scheduler(tracker, settings, events, clock)

    assert await scheduler.tick() == "disabled"
    settings.update({"auto_sync_enabled": True, "automation_paused": True})
    assert await scheduler.tick() == "paused"
    settings.update({"automation_paused": False, "schedule": "disabled"})
    assert await scheduler.tick() == "disabled"
    assert coordinator.starts == []


@pytest.mark.asyncio
async def test_tick_skips_when_coordinator_busy(tracker, settings, events):
    clock = [datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)]
    settings.update({"auto_sync_enabled": True})
    scheduler, coordinator, _ = build_scheduler(tracker, settings, events, clock)
    coordinator.running = True

    assert await scheduler.tick() == "busy"
    assert coordinator.starts == []


@pytest.mark.asyncio
async def test_tick_defers_on_low_battery_and_offline(tracker, settings, events):
    clock = [datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)]
    settings.update({"auto_sync_enabled": True, "battery_threshold": 20})
    scheduler, coordinator, monitor = build_scheduler(tracker, settings, events, clock)
    monitor.power = PowerStatus(
        source="Battery", battery_percent=10, charging=False, low_power_mode=False, available=True
    )

    assert await scheduler.tick() == "environment_blocked"
    snapshot = scheduler.snapshot()
    assert "Battery" in snapshot["last_skip_reason"]
    assert snapshot["next_run_in_seconds"] == RETRY_SOON_SECONDS
    assert coordinator.starts == []

    monitor.power = PowerStatus(
        source="AC", battery_percent=100, charging=True, low_power_mode=False, available=True
    )
    monitor.network = "offline"
    assert await scheduler.tick() == "environment_blocked"
    assert "network" in scheduler.snapshot()["last_skip_reason"].lower()


@pytest.mark.asyncio
async def test_scheduler_lifecycle_start_stop(tracker, settings, events):
    clock = [datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)]
    scheduler, _, _ = build_scheduler(tracker, settings, events, clock)

    await scheduler.start()
    assert scheduler.running is True
    await asyncio.sleep(0)
    await scheduler.stop()
    assert scheduler.running is False
    assert scheduler.snapshot()["running"] is False


@pytest.mark.asyncio
async def test_wake_recalculates_schedule(tracker, settings, events):
    clock = [datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)]
    settings = SettingsStore(settings.path, clock=lambda: clock[0].isoformat())
    settings.update({"auto_sync_enabled": True, "schedule": "hourly"})
    record_past_session(tracker, clock[0])
    scheduler, _, _ = build_scheduler(tracker, settings, events, clock)

    await scheduler.wake()
    first = scheduler.snapshot()["next_run_at"]
    assert first is not None

    settings.update({"schedule": "every_6h"})
    clock[0] = clock[0] + timedelta(minutes=1)
    await scheduler.wake()
    second = scheduler.snapshot()["next_run_at"]
    assert second is not None
    assert second != first
