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
    {"value": "realtime", "label": "Near real time (about every minute)"},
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
MEDIA_SOURCES = ("icloud", "gphotos", "usb", "both")
_INFERRED_SOURCE_KEY = "_media_source_inferred"
_AUTO_BACKUP_REQUEST_KEY = "_auto_backup_requested_at"

DEFAULTS: Dict[str, Any] = {
    "settings_version": SETTINGS_VERSION,
    # Onboarding
    "display_name": "",
    "onboarding_completed": False,
    # Source
    "media_source": "icloud",
    "media_source_chosen": False,
    "gphotos_append_only": True,
    "gphotos_include_older": False,
    "gphotos_sync_after": "",
    # Automation
    "auto_sync_enabled": False,
    "automation_paused": False,
    "schedule": "realtime",
    "realtime_interval_seconds": 60,
    "continuous_interval_minutes": 15,
    "fsevents_enabled": True,
    "fsevents_debounce_seconds": 5,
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
    "gallery_cache_mb": 500,
    "verify_after_upload": False,
    # UI aliases & controls
    "sync_interval_minutes": 15,
    "batch_size": 0,
    "media_scope": "all",
    "max_concurrent_uploads": 5,
    "include_metadata_caption": False,
    "battery_protection_enabled": True,
    "min_battery_percent": 20,
    "telegram_session_summary": False,
    "strict_sha256_dedup": True,
    "verify_zero_buffer": True,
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


def parse_sync_after(value: Any) -> Optional[datetime]:
    """
    Parse ``gphotos_sync_after`` (``YYYY-MM-DD`` or ISO-8601 timestamp) into UTC.

    Returns ``None`` for empty values and raises ``SettingsValidationError``
    when non-empty input cannot be parsed.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise SettingsValidationError(
            "gphotos_sync_after must be an ISO-8601 date or timestamp",
            "gphotos_sync_after",
        )
    text = value.strip()
    if not text:
        return None
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            day = datetime.strptime(text, "%Y-%m-%d")
        except ValueError as exc:
            raise SettingsValidationError(
                "gphotos_sync_after must be a valid YYYY-MM-DD date or ISO-8601 timestamp",
                "gphotos_sync_after",
            ) from exc
        local_tz = datetime.now().astimezone().tzinfo or timezone.utc
        return day.replace(tzinfo=local_tz).astimezone(timezone.utc)
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise SettingsValidationError(
            "gphotos_sync_after must be a valid YYYY-MM-DD date or ISO-8601 timestamp",
            "gphotos_sync_after",
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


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
        elif key == "display_name":
            if not isinstance(value, str):
                raise SettingsValidationError("display_name must be a string", key)
            name = value.strip()
            if len(name) > 60:
                raise SettingsValidationError("display_name must be at most 60 characters", key)
            cleaned[key] = name
        elif key == "schedule":
            cleaned[key] = _require_choice(key, value, SCHEDULE_VALUES)
        elif key == "upload_mode":
            cleaned[key] = _require_choice(key, value, set(UPLOAD_MODES))
        elif key == "media_type":
            cleaned[key] = _require_choice(key, value, set(MEDIA_TYPES))
        elif key == "media_source":
            cleaned[key] = _require_choice(key, value, set(MEDIA_SOURCES))
            if "media_source_chosen" not in patch:
                cleaned["media_source_chosen"] = True
        elif key == "gphotos_sync_after":
            if value is None or (isinstance(value, str) and not value.strip()):
                cleaned[key] = ""
            else:
                parse_sync_after(value)
                cleaned[key] = value.strip()
        elif key == "realtime_interval_seconds":
            cleaned[key] = _require_int(key, value, 15, 3600)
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
        elif key == "gallery_cache_mb":
            cleaned[key] = _require_int(key, value, 10, 10_000)
        elif key in ("sync_interval_minutes", "batch_size", "min_battery_percent", "max_concurrent_uploads"):
            cleaned[key] = _require_int(key, value, 0, 100_000)
        elif key == "media_scope":
            val_str = str(value or "").strip().lower()
            if val_str in ("photos_only", "photo", "photos"):
                cleaned[key] = "photos"
            elif val_str in ("videos_only", "video", "videos"):
                cleaned[key] = "videos"
            else:
                cleaned[key] = _require_choice(key, value, set(MEDIA_TYPES))

    # Synchronize UI aliases with core settings
    if "sync_interval_minutes" in cleaned and "continuous_interval_minutes" not in cleaned:
        cleaned["continuous_interval_minutes"] = max(5, cleaned["sync_interval_minutes"])
    if "continuous_interval_minutes" in cleaned and "sync_interval_minutes" not in cleaned:
        cleaned["sync_interval_minutes"] = cleaned["continuous_interval_minutes"]

    if "batch_size" in cleaned and "max_items_per_session" not in cleaned:
        cleaned["max_items_per_session"] = cleaned["batch_size"]
    if "max_items_per_session" in cleaned and "batch_size" not in cleaned:
        cleaned["batch_size"] = cleaned["max_items_per_session"]

    if "media_scope" in cleaned and "media_type" not in cleaned:
        cleaned["media_type"] = cleaned["media_scope"]
    if "media_type" in cleaned and "media_scope" not in cleaned:
        cleaned["media_scope"] = cleaned["media_type"]

    if "battery_protection_enabled" in cleaned and "battery_pause_enabled" not in cleaned:
        cleaned["battery_pause_enabled"] = cleaned["battery_protection_enabled"]
    if "battery_pause_enabled" in cleaned and "battery_protection_enabled" not in cleaned:
        cleaned["battery_protection_enabled"] = cleaned["battery_pause_enabled"]

    if "min_battery_percent" in cleaned and "battery_threshold" not in cleaned:
        cleaned["battery_threshold"] = cleaned["min_battery_percent"]
    if "battery_threshold" in cleaned and "min_battery_percent" not in cleaned:
        cleaned["min_battery_percent"] = cleaned["battery_threshold"]

    if "telegram_session_summary" in cleaned and "notify_on_complete" not in cleaned:
        cleaned["notify_on_complete"] = cleaned["telegram_session_summary"]
    if "notify_on_complete" in cleaned and "telegram_session_summary" not in cleaned:
        cleaned["telegram_session_summary"] = cleaned["notify_on_complete"]

    if "verify_zero_buffer" in cleaned and "verify_after_upload" not in cleaned:
        cleaned["verify_after_upload"] = cleaned["verify_zero_buffer"]
    if "verify_after_upload" in cleaned and "verify_zero_buffer" not in cleaned:
        cleaned["verify_zero_buffer"] = cleaned["verify_after_upload"]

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
        "media_sources": [
            {"value": "icloud", "label": "Apple iCloud Photos"},
            {"value": "gphotos", "label": "Google Photos (append-only)"},
            {"value": "usb", "label": "USB Plug-In (iPhone / Camera)"},
            {"value": "both", "label": "Both iCloud & Google Photos"},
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
            return copy.deepcopy(
                {key: value for key, value in self._data.items() if not key.startswith("_")}
            )

    def get_auto_backup_settings(self) -> tuple[Dict[str, Any], Optional[str]]:
        with self._lock:
            return self.get(), self._data.get(_AUTO_BACKUP_REQUEST_KEY)

    def public(self) -> Dict[str, Any]:
        """Settings plus UI option metadata (never contains secrets)."""
        return {"settings": self.get(), "options": _options_metadata()}

    def update(self, patch: Mapping[str, Any]) -> Dict[str, Any]:
        cleaned = validate_patch(patch)
        if "media_source_chosen" in cleaned:
            cleaned[_INFERRED_SOURCE_KEY] = False
        with self._lock:
            self._apply_patch_locked(cleaned)
            return self.get()

    def record_photo_connection(self, source: str, *, other_connected: bool) -> None:
        """Infer the initial source and keep Google's append-only cutoff."""
        _require_choice("source", source, ("icloud", "gphotos"))
        with self._lock:
            current = self._data
            inferred = current.get(_INFERRED_SOURCE_KEY, False)
            patch: Dict[str, Any] = {}
            if (
                (inferred or not current["media_source_chosen"])
                and not current["onboarding_completed"]
                and not current["auto_sync_enabled"]
            ):
                # Keep sources already inferred so simultaneous completions can
                # add both even before either provider reports a ready session.
                selected = source
                if other_connected or (inferred and current["media_source"] != source):
                    selected = "both"
                if not inferred or selected != current["media_source"]:
                    patch.update(
                        media_source=selected,
                        media_source_chosen=True,
                    )
                    patch[_INFERRED_SOURCE_KEY] = True

            if (
                (source == "gphotos" or patch.get("media_source") == "both")
                and not current["gphotos_include_older"]
                and not current["gphotos_sync_after"]
            ):
                patch["gphotos_sync_after"] = datetime.now(timezone.utc).isoformat(
                    timespec="seconds"
                )
            if patch:
                self._apply_patch_locked(patch)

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
    def _apply_patch_locked(self, patch: Mapping[str, Any]) -> None:
        previous = copy.deepcopy(self._data)
        self._data.update(patch)
        self._data["settings_version"] = SETTINGS_VERSION
        current = self._data
        if not current["auto_sync_enabled"] or current["schedule"] == "disabled":
            current.pop(_AUTO_BACKUP_REQUEST_KEY, None)
        elif not current["automation_paused"]:
            just_enabled = (
                not previous["auto_sync_enabled"] or previous["automation_paused"]
                or previous["schedule"] == "disabled"
            )
            switched_to_realtime = current["schedule"] == "realtime" and previous["schedule"] != "realtime"
            changed_scope = any(current[key] != previous[key] for key in ("media_source", "media_type"))
            if current["media_source"] in ("gphotos", "both"):
                changed_scope |= current["gphotos_include_older"] and not previous["gphotos_include_older"]
                changed_scope |= (
                    not current["gphotos_include_older"]
                    and bool(previous["gphotos_sync_after"])
                    and current["gphotos_sync_after"] != previous["gphotos_sync_after"]
                )
            if just_enabled or switched_to_realtime or changed_scope or (previous["dry_run"] and not current["dry_run"]):
                current[_AUTO_BACKUP_REQUEST_KEY] = self._clock()
        try:
            self._save_locked()
        except Exception:
            self._data = previous
            raise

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
                    if key == _INFERRED_SOURCE_KEY:
                        patch[key] = value is True
                        continue
                    if key == _AUTO_BACKUP_REQUEST_KEY:
                        if isinstance(value, str):
                            patch[key] = value
                        continue
                    if key not in DEFAULTS:
                        logger.warning("Ignoring unknown persisted setting: %s", key)
                        continue
                    try:
                        field_patch = {key: value}
                        chosen = loaded.get("media_source_chosen")
                        if key == "media_source" and type(chosen) is bool:
                            field_patch["media_source_chosen"] = chosen
                        patch.update(validate_patch(field_patch))
                    except SettingsValidationError as exc:
                        logger.warning("Ignoring invalid persisted setting %s: %s", key, exc)
                if "schedule" not in patch:
                    patch["schedule"] = "hourly"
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
