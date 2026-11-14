"""
dayvault.notifications
~~~~~~~~~~~~~~~~~~~~~~
Native macOS notifications via a safe, argument-based ``osascript`` call.

The AppleScript source is static. User-controlled values are passed as
positional arguments, never interpolated into the script. Notification text is
sanitised and never includes credentials, hashes, or session contents.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from typing import Any, Dict, Optional

from dayvault.security import sanitize_text

logger = logging.getLogger("dayvault.notifications")

_TITLE_MAX = 64
_MESSAGE_MAX = 220

_APPLESCRIPT = [
    "on run argv",
    "display notification (item 2 of argv) with title (item 1 of argv)",
    "end run",
]


class Notifier:
    """Best-effort native notification sender."""

    def __init__(
        self,
        runner=subprocess.run,
        platform: Optional[str] = None,
        timeout: float = 10.0,
    ):
        self._runner = runner
        self.platform = platform if platform is not None else sys.platform
        self.timeout = timeout

    @property
    def supported(self) -> bool:
        return self.platform == "darwin"

    def send(self, title: str, message: str) -> Dict[str, Any]:
        safe_title = sanitize_text(title or "DayVault", _TITLE_MAX) or "DayVault"
        safe_message = sanitize_text(message or "", _MESSAGE_MAX)
        if not safe_message:
            safe_message = "DayVault notification"

        if not self.supported:
            return {"ok": False, "error": "Native notifications are only available on macOS."}

        command = ["osascript"]
        for line in _APPLESCRIPT:
            command.extend(["-e", line])
        command.extend([safe_title, safe_message])

        try:
            result = self._runner(
                command,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
            if getattr(result, "returncode", 1) != 0:
                stderr = sanitize_text(getattr(result, "stderr", "") or "", 160)
                logger.warning("Notification failed: %s", stderr or "osascript error")
                return {"ok": False, "error": "Notification could not be delivered."}
            return {"ok": True, "error": None}
        except FileNotFoundError:
            logger.warning("Notification failed: osascript not found")
            return {"ok": False, "error": "osascript is not available."}
        except subprocess.TimeoutExpired:
            logger.warning("Notification failed: osascript timed out")
            return {"ok": False, "error": "Notification timed out."}
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Notification failed: %s", type(exc).__name__)
            return {"ok": False, "error": "Notification could not be delivered."}

    def test(self) -> Dict[str, Any]:
        return self.send("DayVault", "Notifications are working.")
