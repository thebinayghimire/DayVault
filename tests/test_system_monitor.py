"""
Tests for dayvault.system_monitor — pmset parsing, policy, cleanup safety.
"""

import os
import time
from pathlib import Path

import pytest

from dayvault.system_monitor import (
    PowerStatus,
    SystemMonitor,
    evaluate_power_policy,
    parse_low_power_mode,
    parse_pmset_battery,
)

AC_OUTPUT = """Now drawing from 'AC Power'
 -InternalBattery-0 (id=4653155)\t73%; charging; (no estimate) present: true
"""

BATTERY_OUTPUT = """Now drawing from 'Battery Power'
 -InternalBattery-0 (id=4653155)\t18%; discharging; 0:42 remaining present: true
"""


class FakeRunner:
    """Replays command output by joining the argument list."""

    def __init__(self, outputs, returncode=0, error=None):
        self.outputs = outputs
        self.returncode = returncode
        self.error = error
        self.calls = []

    def __call__(self, args, **kwargs):
        import subprocess

        self.calls.append(list(args))
        if self.error is not None:
            raise self.error
        key = " ".join(args)
        stdout = self.outputs.get(key, "")
        return subprocess.CompletedProcess(args, self.returncode, stdout, "")


def test_parse_pmset_battery_ac_charging():
    status = parse_pmset_battery(AC_OUTPUT)
    assert status.source == "AC"
    assert status.battery_percent == 73
    assert status.charging is True
    assert status.available is True


def test_parse_pmset_battery_discharging():
    status = parse_pmset_battery(BATTERY_OUTPUT)
    assert status.source == "Battery"
    assert status.battery_percent == 18
    assert status.charging is False


def test_parse_pmset_battery_unknown():
    status = parse_pmset_battery("")
    assert status.source == "Unknown"
    assert status.battery_percent is None
    assert status.available is False


def test_parse_pmset_battery_rejects_out_of_range_percent():
    status = parse_pmset_battery("Now drawing from 'AC Power'\n -InternalBattery-0\t150%; charging")
    assert status.battery_percent is None


def test_parse_low_power_mode():
    assert parse_low_power_mode(" lowpowermode         1\n") is True
    assert parse_low_power_mode(" lowpowermode         0\n") is False
    assert parse_low_power_mode("") is None
    assert parse_low_power_mode("something else") is None


def test_evaluate_power_policy_battery_threshold():
    status = PowerStatus(
        source="Battery", battery_percent=15, charging=False, low_power_mode=False, available=True
    )
    should_pause, reason = evaluate_power_policy(
        status, {"battery_pause_enabled": True, "battery_threshold": 20}
    )
    assert should_pause is True
    assert "15%" in reason

    should_pause, _ = evaluate_power_policy(
        status, {"battery_pause_enabled": True, "battery_threshold": 10}
    )
    assert should_pause is False


def test_evaluate_power_policy_ac_never_pauses_on_battery_rule():
    status = PowerStatus(
        source="AC", battery_percent=5, charging=True, low_power_mode=False, available=True
    )
    should_pause, reason = evaluate_power_policy(
        status, {"battery_pause_enabled": True, "battery_threshold": 50}
    )
    assert should_pause is False
    assert reason is None


def test_evaluate_power_policy_low_power_mode():
    status = PowerStatus(
        source="AC", battery_percent=100, charging=True, low_power_mode=True, available=True
    )
    should_pause, reason = evaluate_power_policy(
        status, {"low_power_mode_pause_enabled": True}
    )
    assert should_pause is True
    assert "Low Power Mode" in reason

    should_pause, _ = evaluate_power_policy(
        status, {"low_power_mode_pause_enabled": False}
    )
    assert should_pause is False


def test_evaluate_power_policy_unknown_never_pauses():
    should_pause, _ = evaluate_power_policy(
        PowerStatus(
            source="Unknown",
            battery_percent=None,
            charging=None,
            low_power_mode=None,
            available=False,
        ),
        {"battery_pause_enabled": True, "battery_threshold": 100},
    )
    assert should_pause is False


def test_get_power_status_reads_both_commands():
    runner = FakeRunner(
        {
            "pmset -g batt": AC_OUTPUT,
            "pmset -g": " lowpowermode         1\n",
        }
    )
    monitor = SystemMonitor(runner=runner)
    status = monitor.get_power_status()
    assert status.source == "AC"
    assert status.battery_percent == 73
    assert status.low_power_mode is True
    assert [call[1] for call in runner.calls] == ["-g", "-g"]


def test_get_power_status_command_failure_is_unknown():
    monitor = SystemMonitor(runner=FakeRunner({}, error=FileNotFoundError("pmset")))
    status = monitor.get_power_status()
    assert status.available is False
    assert status.source == "Unknown"
    assert "not found" in (status.error or "")


def test_power_snapshot_shape():
    monitor = SystemMonitor(runner=FakeRunner({"pmset -g batt": AC_OUTPUT, "pmset -g": ""}))
    snapshot = monitor.get_power_snapshot()
    assert snapshot["power_source"] == "AC"
    assert snapshot["battery_percent"] == 73


def test_network_status_is_cached_and_forceable():
    clock = [1000.0]
    calls = []

    def probe():
        calls.append(1)
        return False

    monitor = SystemMonitor(network_probe=probe, clock=lambda: clock[0], network_cache_seconds=30)
    assert monitor.get_network_status() == "offline"
    clock[0] += 10
    assert monitor.get_network_status() == "offline"
    assert len(calls) == 1
    clock[0] += 25
    assert monitor.get_network_status() == "offline"
    assert len(calls) == 2
    assert monitor.get_network_status(force=True) == "offline"
    assert len(calls) == 3


def test_network_probe_exception_reports_unknown():
    def probe():
        raise OSError("no route")

    monitor = SystemMonitor(network_probe=probe)
    assert monitor.get_network_status() == "unknown"


def test_disk_status_and_space_check(tmp_path):
    monitor = SystemMonitor()
    disk = monitor.get_disk_status(tmp_path)
    assert disk["available"] is True
    assert disk["free_bytes"] > 0

    ok, _ = monitor.has_space_for(tmp_path, 1, margin_mb=0)
    assert ok is True
    ok, _ = monitor.has_space_for(tmp_path, disk["free_bytes"] * 2, margin_mb=0)
    assert ok is False
    ok, _ = monitor.has_space_for(tmp_path, 1, margin_mb=10_000_000)
    assert ok is False


def test_staging_status_classifies_files(tmp_path):
    (tmp_path / "transient_abc_IMG.HEIC").write_bytes(b"x" * 10)
    (tmp_path / "IMG_0001_preview.jpg").write_bytes(b"y" * 5)
    verification = tmp_path / "verification"
    verification.mkdir()
    (verification / "verify_123_IMG.HEIC").write_bytes(b"z" * 3)

    monitor = SystemMonitor()
    status = monitor.staging_status(tmp_path)
    assert status["file_count"] == 3
    assert status["transient_files"] == 2
    assert status["transient_bytes"] == 13
    assert status["state"] == "active"
    assert status["path"] is None


def test_staging_status_retained_legacy_only(tmp_path):
    (tmp_path / "IMG_0001_preview.jpg").write_bytes(b"legacy")
    status = SystemMonitor().staging_status(tmp_path)
    assert status["file_count"] == 1
    assert status["transient_files"] == 0
    assert status["state"] == "retained"


def test_staging_status_clean(tmp_path):
    status = SystemMonitor().staging_status(tmp_path)
    assert status["state"] == "clean"
    assert status["file_count"] == 0


def test_cleanup_only_removes_owned_transient_files(tmp_path):
    legacy = tmp_path / "IMG_0001_preview.jpg"
    legacy.write_bytes(b"legacy")
    export_dir = tmp_path / "export_test"
    export_dir.mkdir()
    exported = export_dir / "IMG_0002.HEIC"
    exported.write_bytes(b"export")
    transient = tmp_path / "transient_abc_IMG.HEIC"
    transient.write_bytes(b"t" * 100)
    verification = tmp_path / "verification"
    verification.mkdir()
    verify_file = verification / "verify_123_IMG.HEIC"
    verify_file.write_bytes(b"v" * 10)

    # Age owned files beyond the retention window.
    old = time.time() - 7200
    os.utime(transient, (old, old))
    os.utime(verify_file, (old, old))

    result = SystemMonitor().cleanup_transient_files(tmp_path, older_than_seconds=3600)
    assert result["removed"] == 2
    assert result["failed"] == 0
    assert result["freed_bytes"] == 110
    assert result["verified"] is True
    assert not transient.exists()
    assert not verify_file.exists()
    assert legacy.exists()
    assert exported.exists()


def test_cleanup_respects_age_window(tmp_path):
    fresh = tmp_path / "transient_fresh_IMG.HEIC"
    fresh.write_bytes(b"fresh")
    monitor = SystemMonitor()
    result = monitor.cleanup_transient_files(tmp_path, older_than_seconds=3600)
    assert result["removed"] == 0
    assert fresh.exists()

    removed = monitor.emergency_cleanup(tmp_path)
    assert removed["removed"] == 1
    assert not fresh.exists()


def test_cleanup_does_not_follow_symlinks(tmp_path):
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"important")
    staging = tmp_path / "staging"
    staging.mkdir()
    link = staging / "transient_link"
    link.symlink_to(outside)

    result = SystemMonitor().emergency_cleanup(staging)
    assert result["removed"] == 0
    assert outside.exists()
    assert link.is_symlink()
