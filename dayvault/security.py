"""
dayvault.security
~~~~~~~~~~~~~~~~~
Small, dependency-free helpers for sanitising untrusted values before they are
written to logs, persisted in the ledger, or returned by the local HTTP API.

Nothing in this module ever needs access to credentials. It works purely by
redacting common secret-shaped strings and normalising control characters.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Optional

MAX_ERROR_LENGTH = 500
MAX_FILENAME_LENGTH = 255

# Key/value pairs that look like secrets (api_hash=..., password: ..., etc.)
_SECRET_KV_RE = re.compile(
    r"(?i)\b(api[_-]?id|api[_-]?hash|password|passwd|secret|token|session|cookie|"
    r"authorization|auth[_-]?key|private[_-]?key)\b"
    r"(\s*[:=]\s*)"
    r"([^\s,;]+)"
)

# International phone numbers.
_PHONE_RE = re.compile(r"\+(\d{1,4})\d{3,}(\d{2,4})")

# Very long opaque hex strings are usually credentials, but SHA-256 values are
# 64 hex characters and we must preserve those for the audit ledger. Only mask
# hex strings that appear next to a credential keyword (handled above).
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Location-shaped key/value pairs (GPS, addresses, place names). The gallery
# never logs these on purpose, but the filter below keeps them out of INFO+
# output even if an unexpected message slips through.
_LOCATION_KV_RE = re.compile(
    r"(?i)\b(lat(?:itude)?|lon(?:gitude)?|lng|gps|coordinates?|coords|place(?:name)?|"
    r"address|street|city|region|country|state|postal[_-]?code|zip)\b"
    r"(\s*[:=]\s*)"
    r"([^\s,;]+)"
)

# A bare signed-decimal coordinate pair that is *not* already covered by an
# explicit key above (e.g. "27.717245, 85.323961"). At least one side must
# carry a decimal point so plain integer pairs (sizes, counts, versions) are
# never mistaken for coordinates.
_COORD_PAIR_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?:"
    r"(-?\d{1,3}\.\d{1,10})\s*,\s*(-?\d{1,3}(?:\.\d{1,10})?)"
    r"|"
    r"(-?\d{1,3}(?:\.\d{1,10})?)\s*,\s*(-?\d{1,3}\.\d{1,10})"
    r")"
    r"(?![A-Za-z0-9_])"
)


def _home_prefix() -> str:
    try:
        return str(Path.home())
    except Exception:  # pragma: no cover - extremely unusual environments
        return ""


def redact_secrets(text: str) -> str:
    """Redact secret-shaped substrings from *text*."""
    if not text:
        return text

    home = _home_prefix()
    if home:
        text = text.replace(home, "~")

    text = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", text)
    text = _PHONE_RE.sub(lambda m: f"+{m.group(1)}****{m.group(2)}", text)
    return text


def sanitize_text(value: Any, max_length: int = MAX_ERROR_LENGTH) -> str:
    """
    Convert an arbitrary value into a single-line, printable string.

    - Replaces the user's home directory with ``~``.
    - Removes ASCII control characters.
    - Collapses whitespace.
    - Redacts secret-shaped values.
    - Truncates to *max_length* characters.
    """
    if value is None:
        return ""
    text = str(value)
    home = _home_prefix()
    if home:
        text = text.replace(home, "~")
    text = _CONTROL_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = redact_secrets(text)
    if max_length and len(text) > max_length:
        text = text[: max_length - 1].rstrip() + "…"
    return text


def sanitize_error(exc: BaseException, max_length: int = MAX_ERROR_LENGTH) -> str:
    """Return a safe, human-readable description of an exception."""
    name = type(exc).__name__
    message = sanitize_text(str(exc), max_length=max_length)
    if not message:
        return name
    return sanitize_text(f"{name}: {message}", max_length=max_length)


def redact_location(text: str) -> str:
    """
    Mask GPS coordinates, addresses, and place names inside *text*.

    Conservative by design: only explicit location keys and bare decimal
    coordinate pairs are redacted, so ordinary filenames and error text survive
    untouched.
    """
    if not text:
        return text
    text = _LOCATION_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", text)
    text = _COORD_PAIR_RE.sub("[REDACTED]", text)
    return text


class GalleryLogFilter(logging.Filter):
    """
    ``logging.Filter`` that scrubs location-shaped values from INFO+ records.

    Attach it to the ``dayvault`` logger (or any sublogger) to guarantee that
    GPS coordinates, addresses, and place names never reach INFO+ output, even
    if a future code path logs them by accident.
    """

    def __init__(self):
        super().__init__()

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.INFO:
            return True
        try:
            msg = record.getMessage()
        except Exception:  # pragma: no cover - defensive
            return True
        scrubbed = redact_location(msg)
        scrubbed = redact_secrets(scrubbed)
        if scrubbed != msg:
            record.msg = scrubbed
            record.args = ()
        return True


def install_gallery_log_filter(target_logger: Optional[logging.Logger] = None) -> None:
    """Attach the location/secret scrubber to a logger (default: ``dayvault``)."""
    logger = target_logger or logging.getLogger("dayvault")
    installed = False
    for existing in logger.filters:
        if isinstance(existing, GalleryLogFilter):
            installed = True
    if not installed:
        logger.addFilter(GalleryLogFilter())


def sanitize_filename(name: Any) -> str:
    """
    Return a safe basename for a media item.

    The result is used in staging filenames and API/UI output. It is *not* a
    guarantee of filesystem safety on its own; callers should still use
    ``Path.name`` and application-owned directories.
    """
    raw = str(name or "unknown")
    raw = raw.replace("\\", "/").split("/")[-1]
    raw = _CONTROL_RE.sub("", raw).strip()
    raw = raw.replace("..", "_")
    if not raw or raw in (".", ".."):
        raw = "unknown"
    if len(raw) > MAX_FILENAME_LENGTH:
        stem, dot, suffix = raw.rpartition(".")
        if dot and 0 < len(suffix) <= 16:
            keep = MAX_FILENAME_LENGTH - len(suffix) - 1
            raw = f"{stem[:keep]}.{suffix}"
        else:
            raw = raw[:MAX_FILENAME_LENGTH]
    return raw


def mask_account_id(value: Any) -> Optional[str]:
    """Mask a numeric account identifier, keeping only the final four digits."""
    if value is None:
        return None
    digits = re.sub(r"\D", "", str(value))
    if not digits:
        return None
    if len(digits) <= 4:
        return "*" * len(digits)
    return "*" * (len(digits) - 4) + digits[-4:]


def is_loopback_host(hostname: Optional[str]) -> bool:
    """Return True for the loopback hostnames DayVault accepts."""
    if not hostname:
        return False
    host = hostname.strip("[]").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def safe_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    """Parse an integer without accepting booleans or floats silently."""
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def chmod_private(path: str | os.PathLike, mode: int = 0o600) -> None:
    """Best-effort chmod used for app-owned files."""
    try:
        os.chmod(path, mode)
    except OSError:
        pass
