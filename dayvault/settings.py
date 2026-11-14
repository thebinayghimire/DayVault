"""
dayvault.settings
~~~~~~~~~~~~~~~~~
Validated, persistent user settings for the DayVault web dashboard and
scheduler.

Settings are stored as JSON at ``~/.dayvault/settings.json`` with mode 0600.
Writes are atomic. Corrupt settings are preserved under a ``.corrupt-*`` name
rather than silently destroying user configuration.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

from dayvault.security import chmod_private

logger = logging.getLogger("dayvault.settings")

DEFAULT_SETTINGS_PATH = Path.home() / ".dayvault" / "settings.json"
SETTINGS_VERSION = 1

SCHEDULE_OPTIONS = [
    {"value": "hourly", "label": "Every hour"},
    {"value": "every_6h", "label": "Every 6 hours"},
    {"value": "every_12h", "label": "Every 12 hours"},
    {"value": "daily_02", "label": "Daily at 02:00"},
    {"value": "daily_08", "label": "Daily at 08:00"},
    {"value": "continuous", "label": "Continuous polling"},
    {"value": "disabled", "label": "Disabled"},
]

SCHEDULE_VALUES = {option["value"] for option in SCHEDULE_OPTIONS}
UPLOAD_MODES = ("preview", "document")
MEDIA_TYPES = ("all", "photos", "videos")

DEFAULTS: Dict[str, Any] = {
    "settings_version": SETTINGS_VERSION,
    # Automation
    "auto_sync_enabled": False,
    "automation_paused": False,
    "schedule": "hourly",
    "continuous_interval_minutes": 15,
    # Upload
    "upload_mode": "preview",
    "media_type": "all",
    "max_items_per_session": 0,
    # Power
    "battery_pause_enabled": True,
    "battery_threshold": 20,
    "low_power_mode_pause_enabled": False,
    "resume_on_ac": True,
    # Notifications
    "notifications_enabled": True,
    "notify_on_complete": True,
    "notify_on_failure": True,
    # Safety
    "dry_run": False,
    "max_retries": 3,
    "retry_delay_seconds": 30,
    "storage_safety_margin_mb": 500,
    "verify_after_upload": False,
}


class SettingsError(Exception):
    """Base settings exception."""


class SettingsValidationError(SettingsError):
    """Raised when a settings patch contains invalid values."""

    def __init__(self, message: str, field: Optional[str] = None):
        super().__init__(message)
        self.field = field


def _require_bool(key: str, value: Any) -> bool:
    if type(value) is not bool:
        raise SettingsValidationError(f"{key} must be true or false", key)
    return value


def _require_int(key: str, value: Any, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SettingsValidationError(f"{key} must be an integer", key)
    if value < minimum or value > maximum:
        raise SettingsValidationError(
            f"{key} must be between {minimum} and {maximum}", key
        )
    return value


def _require_choice(key: str, value: Any, choices: Any) -> str:
    if not isinstance(value, str) or value not in choices:
        allowed = ", ".join(sorted(choices)) if not isinstance(choices, dict) else ", ".join(choices)
        raise SettingsValidationError(f"{key} must be one of: {allowed}", key)
    return value


def validate_patch(patch: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate a partial settings update and return the normalised patch."""
    if not isinstance(patch, Mapping):
        raise SettingsValidationError("settings payload must be an object")

    allowed = set(DEFAULTS)
    unknown = sorted(set(patch) - allowed)
    if unknown:
        raise SettingsValidationError(
            f"unknown setting(s): {', '.join(unknown)}", unknown[0]
        )

    cleaned: Dict[str, Any] = {}

    for key, value in patch.items():
        if key == "settings_version":
            # Internal; never accept a client-supplied version.
            continue
        if isinstance(DEFAULTS[key], bool):
            cleaned[key] = _require_bool(key, value)
        elif key == "schedule":
            cleaned[key] = _require_choice(key, value, SCHEDULE_VALUES)
        elif key == "upload_mode":
            cleaned[key] = _require_choice(key, value, set(UPLOAD_MODES))
        elif key == "media_type":
            cleaned[key] = _require_choice(key, value, set(MEDIA_TYPES))
        elif key == "continuous_interval_minutes":
            cleaned[key] = _require_int(key, value, 5, 1440)
        elif key == "max_items_per_session":
            cleaned[key] = _require_int(key, value, 0, 100_000)
        elif key == "battery_threshold":
            cleaned[key] = _require_int(key, value, 0, 100)
        elif key == "max_retries":
            cleaned[key] = _require_int(key, value, 0, 10)
        elif key == "retry_delay_seconds":
            cleaned[key] = _require_int(key, value, 5, 3600)
        elif key == "storage_safety_margin_mb":
            cleaned[key] = _require_int(key, value, 100, 10_000)

    # Enabling automation always clears a previous manual pause unless the
    # caller explicitly asks for a paused state in the same request.
    if cleaned.get("auto_sync_enabled") is True and "automation_paused" not in cleaned:
        cleaned["automation_paused"] = False

    return cleaned


def settings_path() -> Path:
    override = os.environ.get("DAYVAULT_SETTINGS_PATH")
    if override:
        return Path(override).expanduser().resolve()
    return DEFAULT_SETTINGS_PATH


def _options_metadata() -> Dict[str, Any]:
    return {
        "schedules": SCHEDULE_OPTIONS,
        "upload_modes": [
            {"value": "preview", "label": "Preview Mode"},
            {"value": "document", "label": "Document Mode"},
        ],
        "media_types": [
            {"value": "all", "label": "Photos and videos"},
            {"value": "photos", "label": "Photos only"},
            {"value": "videos", "label": "Videos only"},
        ],
    }


class SettingsStore:
    """Thread-safe persistent settings store."""

    def __init__(
        self,
        path: Optional[str | Path] = None,
        defaults: Optional[Mapping[str, Any]] = None,
        clock: Optional[Callable[[], str]] = None,
    ):
        self.path = Path(path or settings_path()).expanduser().resolve()
        self._defaults = dict(DEFAULTS)
        if defaults:
            self._defaults.update(defaults)
        self._clock = clock or (lambda: datetime.now(timezone.utc).isoformat())
        self._lock = threading.RLock()
        self._data = copy.deepcopy(self._defaults)
        self._load()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def get(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

    def public(self) -> Dict[str, Any]:
        """Settings plus UI option metadata (never contains secrets)."""
        return {"settings": self.get(), "options": _options_metadata()}

    def update(self, patch: Mapping[str, Any]) -> Dict[str, Any]:
        cleaned = validate_patch(patch)
        with self._lock:
            previous = copy.deepcopy(self._data)
            self._data.update(cleaned)
            self._data["settings_version"] = SETTINGS_VERSION
            try:
                self._save_locked()
            except Exception:
                self._data = previous
                raise
            return copy.deepcopy(self._data)

    def replace(self, values: Mapping[str, Any]) -> Dict[str, Any]:
        """Replace every user-configurable value (used by tests/imports)."""
        patch = {key: value for key, value in values.items() if key in DEFAULTS}
        cleaned = validate_patch(patch)
        with self._lock:
            previous = copy.deepcopy(self._data)
            merged = copy.deepcopy(self._defaults)
            merged.update(cleaned)
            merged["settings_version"] = SETTINGS_VERSION
            self._data = merged
            try:
                self._save_locked()
            except Exception:
                self._data = previous
                raise
            return copy.deepcopy(self._data)

    def reset(self) -> Dict[str, Any]:
        with self._lock:
            previous = copy.deepcopy(self._data)
            self._data = copy.deepcopy(self._defaults)
            self._data["settings_version"] = SETTINGS_VERSION
            try:
                self._save_locked()
            except Exception:
                self._data = previous
                raise
            return copy.deepcopy(self._data)

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    def _load(self) -> None:
        with self._lock:
            if not self.path.exists():
                return
            try:
                raw = self.path.read_text(encoding="utf-8")
                loaded = json.loads(raw)
                if not isinstance(loaded, dict):
                    raise ValueError("settings root is not an object")
                # Only accept known keys, and validate each value individually.
                patch: Dict[str, Any] = {}
                for key, value in loaded.items():
                    if key == "settings_version":
                        continue
                    if key not in DEFAULTS:
                        logger.warning("Ignoring unknown persisted setting: %s", key)
                        continue
                    try:
                        patch.update(validate_patch({key: value}))
                    except SettingsValidationError as exc:
                        logger.warning("Ignoring invalid persisted setting %s: %s", key, exc)
                self._data.update(patch)
                self._data["settings_version"] = SETTINGS_VERSION
            except Exception as exc:
                logger.warning("Settings file is unreadable; using defaults: %s", type(exc).__name__)
                self._quarantine_corrupt_file()
                self._data = copy.deepcopy(self._defaults)

    def _quarantine_corrupt_file(self) -> None:
        try:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            target = self.path.with_name(f"{self.path.name}.corrupt-{stamp}")
            os.replace(self.path, target)
            chmod_private(target)
        except OSError:
            pass

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass

        payload = copy.deepcopy(self._data)
        payload["settings_version"] = SETTINGS_VERSION

        fd, temp_name = tempfile.mkstemp(
            prefix=".settings-", suffix=".tmp", dir=str(self.path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            chmod_private(temp_name, 0o600)
            os.replace(temp_name, self.path)
            chmod_private(self.path, 0o600)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    def __repr__(self) -> str:  # pragma: no cover - diagnostic only
        return f"SettingsStore(path={self.path!s})"
