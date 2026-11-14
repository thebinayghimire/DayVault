"""
Tests for dayvault.settings — validation, persistence, corruption handling.
"""

import json
import os
import stat

import pytest
from dayvault.settings import (
    DEFAULTS,
    SettingsStore,
    SettingsValidationError,
    validate_patch,
)


def store(tmp_path):
    return SettingsStore(path=tmp_path / "settings.json")


def test_defaults_are_safe(tmp_path):
    data = store(tmp_path).get()
    assert data["auto_sync_enabled"] is False
    assert data["automation_paused"] is False
    assert data["schedule"] == "hourly"
    assert data["upload_mode"] == "preview"
    assert data["dry_run"] is False
    assert data["max_retries"] == 3
    assert data["settings_version"] == 1


def test_update_persists_and_roundtrips(tmp_path):
    first = store(tmp_path)
    updated = first.update(
        {"auto_sync_enabled": True, "schedule": "every_6h", "battery_threshold": 33}
    )
    assert updated["schedule"] == "every_6h"

    second = store(tmp_path)
    reloaded = second.get()
    assert reloaded["auto_sync_enabled"] is True
    assert reloaded["schedule"] == "every_6h"
    assert reloaded["battery_threshold"] == 33


def test_settings_file_is_private_and_atomic(tmp_path):
    settings = store(tmp_path)
    settings.update({"max_retries": 4})
    path = tmp_path / "settings.json"
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    leftovers = [name for name in os.listdir(tmp_path) if name.startswith(".settings-")]
    assert leftovers == []


def test_unknown_keys_rejected():
    with pytest.raises(SettingsValidationError) as excinfo:
        validate_patch({"unknown_option": True})
    assert excinfo.value.field == "unknown_option"
    assert "unknown" in str(excinfo.value).lower()


def test_booleans_must_be_real_booleans():
    for value in ("true", 1, 0, None):
        with pytest.raises(SettingsValidationError):
            validate_patch({"auto_sync_enabled": value})


def test_integer_ranges_enforced():
    cases = [
        ({"battery_threshold": 101}, "battery_threshold"),
        ({"battery_threshold": -1}, "battery_threshold"),
        ({"max_retries": 11}, "max_retries"),
        ({"retry_delay_seconds": 4}, "retry_delay_seconds"),
        ({"realtime_interval_seconds": 10}, "realtime_interval_seconds"),
        ({"realtime_interval_seconds": 4000}, "realtime_interval_seconds"),
        ({"continuous_interval_minutes": 1}, "continuous_interval_minutes"),
        ({"storage_safety_margin_mb": 50}, "storage_safety_margin_mb"),
    ]
    for patch, field in cases:
        with pytest.raises(SettingsValidationError) as excinfo:
            validate_patch(patch)
        assert excinfo.value.field == field


def test_integers_reject_bools_and_strings():
    for value in (True, "10", 3.5):
        with pytest.raises(SettingsValidationError):
            validate_patch({"max_items_per_session": value})


def test_enum_choices_enforced():
    with pytest.raises(SettingsValidationError) as excinfo:
        validate_patch({"schedule": "sometimes"})
    assert excinfo.value.field == "schedule"
    with pytest.raises(SettingsValidationError):
        validate_patch({"upload_mode": "raw"})
    with pytest.raises(SettingsValidationError):
        validate_patch({"media_type": "audio"})


def test_settings_version_is_never_client_controlled(tmp_path):
    assert validate_patch({"settings_version": 99}) == {}
    settings = store(tmp_path)
    assert settings.get()["settings_version"] == 1


def test_enabling_automation_clears_pause(tmp_path):
    settings = store(tmp_path)
    settings.update({"automation_paused": True})
    updated = settings.update({"auto_sync_enabled": True})
    assert updated["automation_paused"] is False

    explicit = settings.update({"auto_sync_enabled": True, "automation_paused": True})
    assert explicit["automation_paused"] is True


def test_corrupt_file_is_quarantined(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{not valid json", encoding="utf-8")
    settings = store(tmp_path)
    assert settings.get()["schedule"] == DEFAULTS["schedule"]
    quarantined = list(tmp_path.glob("settings.json.corrupt-*"))
    assert len(quarantined) == 1
    assert not path.exists()


def test_invalid_persisted_values_are_ignored_individually(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {
                "schedule": "every_6h",
                "battery_threshold": 999,
                "unknown_key": "ignored",
            }
        ),
        encoding="utf-8",
    )
    settings = store(tmp_path)
    data = settings.get()
    assert data["schedule"] == "every_6h"
    assert data["battery_threshold"] == DEFAULTS["battery_threshold"]


def test_reset_restores_defaults(tmp_path):
    settings = store(tmp_path)
    settings.update({"auto_sync_enabled": True, "schedule": "continuous"})
    restored = settings.reset()
    assert restored["auto_sync_enabled"] is False
    assert restored["schedule"] == "hourly"
    assert store(tmp_path).get()["schedule"] == "hourly"


def test_replace_resets_unspecified_values(tmp_path):
    settings = store(tmp_path)
    settings.update({"auto_sync_enabled": True, "max_retries": 7})
    replaced = settings.replace({"schedule": "daily_08"})
    assert replaced["schedule"] == "daily_08"
    assert replaced["auto_sync_enabled"] is False
    assert replaced["max_retries"] == DEFAULTS["max_retries"]


def test_public_payload_contains_no_secret_material(tmp_path):
    payload = store(tmp_path).public()
    assert set(payload) == {"settings", "options"}
    assert {option["value"] for option in payload["options"]["schedules"]} >= {
        "hourly",
        "disabled",
    }
    assert {option["value"] for option in payload["options"]["upload_modes"]} == {
        "preview",
        "document",
    }
    serialized = json.dumps(payload).lower()
    for needle in ("api_hash", "password", "token", "secret"):
        assert needle not in serialized


def test_update_rolls_back_when_save_fails(tmp_path, monkeypatch):
    settings = store(tmp_path)
    before = settings.get()

    def boom():
        raise OSError("disk full")

    monkeypatch.setattr(settings, "_save_locked", boom)
    with pytest.raises(OSError):
        settings.update({"max_retries": 9})
    assert settings.get()["max_retries"] == before["max_retries"]
