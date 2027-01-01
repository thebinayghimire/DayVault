"""
dayvault.system_monitor
~~~~~~~~~~~~~~~~~~~~~~~
macOS power, battery, network, disk and staging-directory monitoring.

All system commands are executed with argument lists (never ``shell=True``)
and short timeouts. Failures are reported as ``Unknown`` rather than guessed.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from dayvault.security import sanitize_error, sanitize_text

logger = logging.getLogger("dayvault.system_monitor")

CommandRunner = Callable[..., subprocess.CompletedProcess]

_BATTERY_PERCENT_RE = re.compile(r"(\d+)%")
_LOW_POWER_RE = re.compile(r"^\s*lowpowermode\s+(\d+)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class PowerStatus:
    source: str  # "AC", "Battery", "Unknown"
    battery_percent: Optional[int]
    charging: Optional[bool]
    low_power_mode: Optional[bool]
    available: bool
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "power_source": self.source,
            "battery_percent": self.battery_percent,
            "charging": self.charging,
            "low_power_mode": self.low_power_mode,
            "available": self.available,
            "error": self.error,
        }


UNKNOWN_POWER = PowerStatus(
    source="Unknown",
    battery_percent=None,
    charging=None,
    low_power_mode=None,
    available=False,
    error=None,
)


def parse_pmset_battery(output: str) -> PowerStatus:
    """Parse the output of ``pmset -g batt``."""
    text = output or ""
    if "AC Power" in text:
        source = "AC"
    elif "Battery Power" in text:
        source = "Battery"
    else:
        source = "Unknown"

    battery_percent: Optional[int] = None
    charging: Optional[bool] = None

    for line in text.splitlines():
        if "%" not in line:
            continue
        match = _BATTERY_PERCENT_RE.search(line)
        if not match:
            continue
        try:
            percent = int(match.group(1))
        except ValueError:
            continue
        if 0 <= percent <= 100:
            battery_percent = percent
        lowered = line.lower()
        if "discharging" in lowered:
            charging = False
        elif "charging" in lowered or "charged" in lowered or "ac attached" in lowered:
            charging = True
        break

    available = source != "Unknown" or battery_percent is not None
    return PowerStatus(
        source=source,
        battery_percent=battery_percent,
        charging=charging,
        low_power_mode=None,
        available=available,
    )


def parse_low_power_mode(output: str) -> Optional[bool]:
    """Parse ``pmset -g`` output for the Low Power Mode flag."""
    if not output:
        return None
    match = _LOW_POWER_RE.search(output)
    if not match:
        return None
    try:
        return bool(int(match.group(1)))
    except ValueError:
        return None


def evaluate_power_policy(
    status: PowerStatus,
    settings: Dict[str, Any],
) -> Tuple[bool, Optional[str]]:
    """
    Return ``(should_pause, reason)`` for the configured power policy.

    Unknown power information never pauses a session.
    """
    if not status.available:
        return False, None

    if settings.get("low_power_mode_pause_enabled", False) and status.low_power_mode is True:
        return True, "Low Power Mode is enabled."

    if settings.get("battery_pause_enabled", True):
        threshold = int(settings.get("battery_threshold", 20) or 0)
        if (
            status.source == "Battery"
            and status.battery_percent is not None
            and status.battery_percent <= threshold
        ):
            return True, (
                f"Battery is at {status.battery_percent}% on battery power "
                f"(threshold {threshold}%)."
            )

    return False, None


def _is_owned_transient(path: Path) -> bool:
    name = path.name
    if name.startswith("transient_"):
        return True
    # Verification downloads live under staging/verification/verify_*.
    if path.parent.name == "verification" and name.startswith("verify_"):
        return True
    if path.parent.name.startswith("dayvault_usb_"):
        return True
    return False


def _iter_owned_transient_files(staging_dir: Path) -> Iterable[Path]:
    if not staging_dir.exists():
        return []
    found: List[Path] = []
    try:
        for entry in os.scandir(staging_dir):
            path = Path(entry.path)
            if entry.is_symlink():
                continue
            if entry.is_file(follow_symlinks=False) and entry.name.startswith("transient_"):
                found.append(path)
            elif entry.is_dir(follow_symlinks=False) and (
                entry.name == "verification" or entry.name.startswith("dayvault_usb_")
            ):
                try:
                    for sub in os.scandir(entry.path):
                        subpath = Path(sub.path)
                        if (
                            not sub.is_symlink()
                            and sub.is_file(follow_symlinks=False)
                            and _is_owned_transient(subpath)
                        ):
                            found.append(subpath)
                except OSError:
                    continue
    except OSError:
        return []
    return found


class SystemMonitor:
    """macOS-native system monitor with injectable command runner."""

    def __init__(
        self,
        runner: Optional[CommandRunner] = None,
        timeout: float = 5.0,
        network_probe: Optional[Callable[[], bool]] = None,
        network_cache_seconds: float = 30.0,
        clock: Optional[Callable[[], float]] = None,
    ):
        self._runner = runner or subprocess.run
        self.timeout = timeout
        self._network_probe = network_probe or self._default_network_probe
        self.network_cache_seconds = network_cache_seconds
        self._clock = clock or time.monotonic
        self._network_lock = threading.Lock()
        self._network_cached_at: Optional[float] = None
        self._network_cached_value: str = "unknown"

    # ------------------------------------------------------------------
    # Power
    # ------------------------------------------------------------------
    def _run(self, args: List[str]) -> Tuple[bool, str, Optional[str]]:
        try:
            result = self._runner(
                args,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
            output = (result.stdout or "") + (result.stderr or "")
            if getattr(result, "returncode", 1) != 0:
                return False, output, f"command failed with exit code {result.returncode}"
            return True, output, None
        except FileNotFoundError:
            return False, "", "command not found"
        except subprocess.TimeoutExpired:
            return False, "", "command timed out"
        except Exception as exc:  # pragma: no cover - defensive
            return False, "", sanitize_error(exc)

    def get_power_status(self) -> PowerStatus:
        ok, output, error = self._run(["pmset", "-g", "batt"])
        if not ok and not output.strip():
            return PowerStatus(
                source="Unknown",
                battery_percent=None,
                charging=None,
                low_power_mode=None,
                available=False,
                error=sanitize_text(error or "power information unavailable", 160),
            )

        status = parse_pmset_battery(output)

        low_ok, low_output, _ = self._run(["pmset", "-g"])
        low_power = parse_low_power_mode(low_output) if low_ok else None

        return PowerStatus(
            source=status.source,
            battery_percent=status.battery_percent,
            charging=status.charging,
            low_power_mode=low_power,
            available=status.available,
            error=None if ok else sanitize_text(error, 160),
        )

    def get_power_snapshot(self) -> Dict[str, Any]:
        return self.get_power_status().to_dict()

    # ------------------------------------------------------------------
    # Network
    # ------------------------------------------------------------------
    def _default_network_probe(self) -> bool:
        for host, port in (("1.1.1.1", 53), ("apple.com", 443)):
            try:
                with socket.create_connection((host, port), timeout=2.0):
                    return True
            except OSError:
                continue
        return False

    def get_network_status(self, force: bool = False) -> str:
        now = self._clock()
        with self._network_lock:
            if (
                not force
                and self._network_cached_at is not None
                and now - self._network_cached_at <= self.network_cache_seconds
            ):
                return self._network_cached_value
            try:
                reachable = bool(self._network_probe())
                value = "online" if reachable else "offline"
            except Exception:
                value = "unknown"
            self._network_cached_at = now
            self._network_cached_value = value
            return value

    # ------------------------------------------------------------------
    # Disk
    # ------------------------------------------------------------------
    def get_disk_status(self, path: str | Path) -> Dict[str, Any]:
        target = Path(path).expanduser()
        probe = target if target.exists() else target.parent
        try:
            usage = shutil.disk_usage(str(probe))
            percent = round((usage.used / usage.total) * 100, 1) if usage.total else None
            return {
                "total_bytes": usage.total,
                "used_bytes": usage.used,
                "free_bytes": usage.free,
                "used_percent": percent,
                "available": True,
                "error": None,
            }
        except OSError as exc:
            return {
                "total_bytes": None,
                "used_bytes": None,
                "free_bytes": None,
                "used_percent": None,
                "available": False,
                "error": sanitize_error(exc, 160),
            }

    def has_space_for(self, path: str | Path, required_bytes: int, margin_mb: int = 0) -> Tuple[bool, Dict[str, Any]]:
        disk = self.get_disk_status(path)
        if not disk.get("available"):
            return False, disk
        required = max(0, int(required_bytes)) + max(0, int(margin_mb)) * 1024 * 1024
        return int(disk.get("free_bytes") or 0) >= required, disk

    # ------------------------------------------------------------------
    # Staging
    # ------------------------------------------------------------------
    def staging_status(self, staging_dir: str | Path) -> Dict[str, Any]:
        root = Path(staging_dir).expanduser()
        total_bytes = 0
        total_files = 0
        owned_files = 0
        owned_bytes = 0
        oldest_mtime: Optional[float] = None

        if root.exists():
            for dirpath, dirnames, filenames in os.walk(root):
                # Do not traverse symlinked directories.
                dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
                for filename in filenames:
                    path = Path(dirpath) / filename
                    try:
                        if path.is_symlink() or not path.is_file():
                            continue
                        stat = path.stat()
                    except OSError:
                        continue
                    total_files += 1
                    total_bytes += stat.st_size
                    if oldest_mtime is None or stat.st_mtime < oldest_mtime:
                        oldest_mtime = stat.st_mtime
                    if _is_owned_transient(path):
                        owned_files += 1
                        owned_bytes += stat.st_size

        if total_bytes == 0:
            state = "clean"
        elif owned_files > 0:
            state = "active"
        else:
            state = "retained"

        return {
            "path": None,  # never expose filesystem paths through the API
            "size_bytes": total_bytes,
            "file_count": total_files,
            "transient_files": owned_files,
            "transient_bytes": owned_bytes,
            "oldest_mtime": oldest_mtime,
            "state": state,
        }

    def cleanup_transient_files(
        self,
        staging_dir: str | Path,
        older_than_seconds: float = 3600,
        include_all: bool = False,
    ) -> Dict[str, Any]:
        """
        Delete only DayVault-owned transient files.

        Legacy test exports and user files are never touched. Files are
        matched by the app-owned naming convention (``transient_*`` and
        ``verification/verify_*``) and, unless *include_all* is true, by age.
        """
        root = Path(staging_dir).expanduser()
        now = time.time()
        removed = 0
        failed = 0
        freed_bytes = 0
        errors: List[str] = []

        for path in _iter_owned_transient_files(root):
            try:
                stat = path.stat()
            except OSError as exc:
                failed += 1
                errors.append(f"{path.name}: {sanitize_error(exc, 120)}")
                continue
            age = now - stat.st_mtime
            if not include_all and older_than_seconds > 0 and age < older_than_seconds:
                continue
            size = stat.st_size
            try:
                path.unlink()
                if path.exists():
                    failed += 1
                    errors.append(f"{path.name}: still present after deletion")
                else:
                    removed += 1
                    freed_bytes += size
            except OSError as exc:
                failed += 1
                errors.append(f"{path.name}: {sanitize_error(exc, 120)}")

        for directory in root.glob("dayvault_usb_*"):
            try:
                if not directory.is_dir() or directory.is_symlink():
                    continue
                if include_all or now - directory.stat().st_mtime >= older_than_seconds:
                    directory.rmdir()
            except OSError:
                # Active or nonempty staging directories have their own cleanup.
                continue

        return {
            "removed": removed,
            "failed": failed,
            "freed_bytes": freed_bytes,
            "errors": errors[:20],
            "verified": failed == 0,
            "remaining": self.staging_status(root),
        }

    def emergency_cleanup(self, staging_dir: str | Path) -> Dict[str, Any]:
        """Remove every app-owned transient file, regardless of age."""
        return self.cleanup_transient_files(staging_dir, older_than_seconds=0, include_all=True)

    def snapshot(self, staging_dir: str | Path) -> Dict[str, Any]:
        power = self.get_power_status()
        return {
            "power": power.to_dict(),
            "network": self.get_network_status(),
            "disk": self.get_disk_status(staging_dir),
            "staging": self.staging_status(staging_dir),
        }
