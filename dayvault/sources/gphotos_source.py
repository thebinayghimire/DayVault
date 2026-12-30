"""
dayvault.sources.gphotos_source
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Append-only Google Photos source provider using a persistent local Playwright
browser session.

Design guarantees:
- Secrets/passwords are never stored in DayVault; users sign in once through
  a local Chrome/Chromium window whose profile lives under
  ``~/.dayvault/sessions/gphotos/profile`` (mode 0700).
- Strictly append-only: newly added Google Photos items are streamed one at a
  time into DayVault's transient staging buffer and backed up to Telegram.
  Items removed or deleted from Google Photos are never deleted from Telegram
  or the DayVault SQLite ledger.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote

import requests

from dayvault.photos import compute_sha256
from dayvault.security import sanitize_error, sanitize_filename
from dayvault.sources.base import (
    CancelCheck,
    MediaItem,
    ProgressCallback,
    SourceAuthError,
    SourceCancelled,
    SourceError,
)

logger = logging.getLogger("dayvault.gphotos")

DEFAULT_GPHOTOS_SESSION_DIR = Path.home() / ".dayvault" / "sessions" / "gphotos"
GOOGLE_PHOTOS_URL = "https://photos.google.com/"
BRAVE_EXECUTABLE = Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser")
_PHOTO_HREF_RE = re.compile(r"/photo/([A-Za-z0-9_-]+)")
_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
_EXT_VIDEO = "76647426"
_RPC_ITEM_EXT_KEYS = (
    _EXT_VIDEO,
    "146008172",
    "163238866",
    "225032867",
    "318563170",
    "396644657",
    "72930366",
)
_RPC_CONFIG_TTL_SECONDS = 1800.0


class _DirectDownloadUnavailable(Exception):
    """Internal signal that the fast HTTP path cannot be used for an item."""


class _HttpDownloadError(Exception):
    """Internal wrapper carrying an HTTP status for download retries."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code

GPHOTOS_AUTH_MESSAGE = (
    "Google Photos authentication required. Run 'dayvault gphotos-auth' in "
    "Terminal or click Connect Google Photos in the dashboard."
)

_interactive_auth_guard = threading.Lock()
_interactive_auth_active = False
_interactive_auth_done = threading.Event()
_interactive_auth_done.set()


def begin_interactive_gphotos_auth() -> bool:
    """Mark an interactive sign-in as active so background sync yields."""
    global _interactive_auth_active
    with _interactive_auth_guard:
        if _interactive_auth_active:
            return False
        _interactive_auth_active = True
        _interactive_auth_done.clear()
        return True


def end_interactive_gphotos_auth() -> None:
    global _interactive_auth_active
    with _interactive_auth_guard:
        _interactive_auth_active = False
        _interactive_auth_done.set()


def gphotos_interactive_auth_active() -> bool:
    with _interactive_auth_guard:
        return _interactive_auth_active


def wait_for_gphotos_interactive_auth(timeout: float = 310.0) -> bool:
    return _interactive_auth_done.wait(timeout)


class GooglePhotosError(SourceError):
    """Base exception for Google Photos operations."""


class GooglePhotosAuthError(SourceAuthError, GooglePhotosError):
    """Raised when the Google Photos browser session is missing or expired."""


class GooglePhotosCancelled(SourceCancelled, GooglePhotosError):
    """Raised when a cooperative cancellation aborts a Google Photos transfer."""


def _emit_progress(
    callback: Optional[ProgressCallback],
    stage: str,
    **extra: Any,
) -> None:
    if callback is None:
        return
    payload = {"stage": stage, **extra}
    try:
        callback(payload)
    except Exception:  # pragma: no cover - defensive
        pass


def _check_cancel(should_cancel: Optional[CancelCheck]) -> None:
    if should_cancel is not None and should_cancel():
        raise GooglePhotosCancelled("Cancelled by user.")


def _rpc_field(arr: Any, index: int, default: Any = None) -> Any:
    """Read a batchexecute record field, tolerating Google's sparse folded tails."""
    if not isinstance(arr, list) or index < 0:
        return default
    size = len(arr)
    tail = arr[-1] if size and isinstance(arr[-1], dict) else None
    if index < size and not (tail is not None and index == size - 1):
        value = arr[index]
        return default if value is None else value
    if tail is not None:
        value = tail.get(str(index + 1))
        return default if value is None else value
    return default


def _rpc_extensions(item: Any) -> Dict[str, Any]:
    if not isinstance(item, list):
        return {}
    for value in reversed(item):
        if isinstance(value, dict) and any(key in value for key in _RPC_ITEM_EXT_KEYS):
            return value
    return {}


def _ts_ms_to_utc(value: Any) -> Optional[datetime]:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return datetime.fromtimestamp(float(value) / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _normalize_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_rpc_item(raw: Any) -> Optional[Dict[str, Any]]:
    """Parse one record from an EzkLib / lcxiM library page."""
    media_key = _rpc_field(raw, 0)
    if not isinstance(media_key, str) or not media_key:
        return None
    extensions = _rpc_extensions(raw)
    is_video = extensions.get(_EXT_VIDEO) is not None
    taken_ts = _rpc_field(raw, 2)
    upload_ts = _rpc_field(raw, 5)
    created = _ts_ms_to_utc(taken_ts) or _ts_ms_to_utc(upload_ts)
    uploaded = _ts_ms_to_utc(upload_ts)
    thumbnail_url = _rpc_field(_rpc_field(raw, 1), 0)
    return {
        "id": media_key,
        "is_video": is_video,
        "created": created,
        "uploaded": uploaded,
        "thumbnail_url": thumbnail_url if isinstance(thumbnail_url, str) else None,
    }


def _fallback_filename(
    photo_id: str, is_video: bool, created: Optional[datetime]
) -> str:
    ext = ".mp4" if is_video else ".jpg"
    short_id = re.sub(r"[^A-Za-z0-9_-]", "", photo_id)[:12] or "item"
    stamp = created.strftime("%Y%m%d_%H%M%S") if created else "undated"
    return f"gphotos_{stamp}_{short_id}{ext}"


def _parse_content_disposition_filename(header: str) -> Optional[str]:
    if not header:
        return None
    # RFC 5987 filename*=UTF-8''... takes precedence when present.
    star = re.search(r"filename\*\s*=\s*([^;]+)", header, re.IGNORECASE)
    if star:
        raw = star.group(1).strip().strip('"')
        if "''" in raw:
            raw = raw.split("''", 1)[1]
        name = unquote(raw).strip()
        if name:
            return name
    plain = re.search(r'filename\s*=\s*"([^"]+)"', header, re.IGNORECASE)
    if not plain:
        plain = re.search(r"filename\s*=\s*([^;]+)", header, re.IGNORECASE)
    if plain:
        name = plain.group(1).strip().strip('"')
        if name:
            return name
    return None


def _parse_aria_label(label: str, photo_id: str) -> Tuple[bool, Optional[datetime], str]:
    """
    Extract media type, best-effort timestamp, and fallback filename from a
    Google Photos grid item's ``aria-label``.
    """
    text = (label or "").strip()
    lower = text.lower()
    is_video = lower.startswith("video") or " video " in lower or "duration" in lower

    created: Optional[datetime] = None
    # Match both US ("Dec 26, 2026, 4:15:02 PM") and international ("26 Dec 2026, 20:12:02") formats
    date_match = re.search(
        r"([A-Z][a-z]{2}\s+\d{1,2},\s+\d{4}(?:,\s+\d{1,2}:\d{2}(?::\d{2})?\s*(?:AM|PM))?"
        r"|\d{1,2}\s+[A-Z][a-z]{2}\s+\d{4}(?:,\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*(?:AM|PM))?)?)",
        text,
    )
    if date_match:
        raw_dt = date_match.group(1)
        local_tz = datetime.now().astimezone().tzinfo or timezone.utc
        for fmt in (
            "%b %d, %Y, %I:%M:%S %p",
            "%b %d, %Y, %I:%M %p",
            "%b %d, %Y",
            "%d %b %Y, %H:%M:%S",
            "%d %b %Y, %H:%M",
            "%d %b %Y, %I:%M:%S %p",
            "%d %b %Y, %I:%M %p",
            "%d %b %Y",
        ):
            try:
                created = (
                    datetime.strptime(raw_dt, fmt)
                    .replace(tzinfo=local_tz)
                    .astimezone(timezone.utc)
                )
                break
            except ValueError:
                continue

    ext = ".mp4" if is_video else ".jpg"
    short_id = re.sub(r"[^A-Za-z0-9_-]", "", photo_id)[:12] or "item"
    stamp = created.strftime("%Y%m%d_%H%M%S") if created else "undated"
    fallback_name = f"gphotos_{stamp}_{short_id}{ext}"
    return is_video, created, fallback_name


def _detect_chrome_channel() -> Optional[str]:
    """Use installed Google Chrome on macOS when available to avoid extra downloads."""
    chrome_app = Path("/Applications/Google Chrome.app")
    if chrome_app.exists():
        return "chrome"
    return None


def _browser_launch_options(preferred_browser: Optional[str] = None) -> Dict[str, Any]:
    """Resolve executable_path or channel for Brave, Chrome, or Chromium."""
    choice = (preferred_browser or os.environ.get("DAYVAULT_GPHOTOS_BROWSER") or "auto").strip().lower()
    if choice == "brave":
        if not BRAVE_EXECUTABLE.exists():
            raise GooglePhotosError(
                f"Brave Browser was not found at {BRAVE_EXECUTABLE}."
            )
        return {"executable_path": str(BRAVE_EXECUTABLE)}
    if choice == "chrome":
        return {"channel": "chrome"}
    if choice == "chromium":
        return {}
    # auto: prefer Brave if installed, otherwise Chrome, otherwise Playwright Chromium
    if BRAVE_EXECUTABLE.exists():
        return {"executable_path": str(BRAVE_EXECUTABLE)}
    channel = _detect_chrome_channel()
    return {"channel": channel} if channel else {}


class GooglePhotosManager:
    """
    Manages a persistent Playwright browser session for Google Photos.

    Playwright's sync API binds greenlets to a single OS thread, so all browser
    operations execute on a dedicated single-thread executor owned by this
    manager.
    """

    def __init__(
        self,
        session_dir: Optional[Path] = None,
        driver_factory: Optional[Callable[[], Any]] = None,
        browser: Optional[str] = None,
    ):
        self.session_dir = Path(session_dir or DEFAULT_GPHOTOS_SESSION_DIR).resolve()
        self.profile_dir = self.session_dir / "profile"
        self._browser_pref_file = self.session_dir / "browser.txt"
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._harden_permissions()

        if browser and browser != "auto":
            self.browser = browser.strip().lower()
            try:
                self._browser_pref_file.write_text(self.browser, encoding="utf-8")
                os.chmod(self._browser_pref_file, 0o600)
            except OSError:
                pass
        elif self._browser_pref_file.exists():
            try:
                self.browser = self._browser_pref_file.read_text(encoding="utf-8").strip().lower() or "auto"
            except OSError:
                self.browser = "auto"
        else:
            self.browser = "auto"

        self._driver_factory = driver_factory
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="dayvault-gphotos"
        )
        self._pw: Any = None
        self._context: Any = None
        self._authenticated = False
        self._user_agent: Optional[str] = None
        self._http_session: Optional[requests.Session] = None
        self._rpc_config: Optional[Dict[str, Any]] = None
        self._rpc_config_time: float = 0.0
        self._http_lock = threading.RLock()

    def _harden_permissions(self) -> None:
        for path in (self.session_dir, self.profile_dir):
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass

    def _profile_has_cookies(self) -> bool:
        # Chromium stores persistent state in Default/Cookies or Network/Cookies.
        # A freshly launched profile also creates the SQLite file with anonymous
        # cookies (NID/_ga), so require an actual Google account session cookie.
        auth_cookie_names = {
            "SID",
            "HSID",
            "SSID",
            "APISID",
            "SAPISID",
            "__Secure-1PSID",
            "__Secure-3PSID",
        }
        for candidate in (
            self.profile_dir / "Default" / "Cookies",
            self.profile_dir / "Default" / "Network" / "Cookies",
            self.profile_dir / "Cookies",
        ):
            if not candidate.exists():
                continue
            try:
                uri = f"{candidate.resolve().as_uri()}?mode=ro"
                conn = sqlite3.connect(uri, uri=True, timeout=1.0)
                try:
                    rows = conn.execute(
                        "SELECT name FROM cookies WHERE host_key LIKE '%google.com'"
                    ).fetchall()
                finally:
                    conn.close()
                if any(row and row[0] in auth_cookie_names for row in rows):
                    return True
            except sqlite3.Error:
                # If the cookie database is locked (e.g. sign-in window open),
                # treat an existing profile as potentially authenticated.
                return True
        return False

    @property
    def is_authenticated(self) -> bool:
        return self._authenticated

    def _singleton_lock_pid(self) -> Optional[int]:
        lock_path = self.profile_dir / "SingletonLock"
        try:
            if not lock_path.is_symlink():
                return None
            target = os.readlink(lock_path)
        except OSError:
            return None
        match = re.search(r"-(\d+)$", target)
        return int(match.group(1)) if match else None

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True

    @staticmethod
    def _process_table() -> Dict[int, Tuple[int, str]]:
        try:
            result = subprocess.run(
                ["ps", "-axo", "pid=,ppid=,command="],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except Exception:
            return {}
        table: Dict[int, Tuple[int, str]] = {}
        for line in result.stdout.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) < 3:
                continue
            try:
                pid = int(parts[0])
                ppid = int(parts[1])
            except ValueError:
                continue
            table[pid] = (ppid, parts[2])
        return table

    def _list_profile_processes(
        self, table: Optional[Dict[int, Tuple[int, str]]] = None
    ) -> List[int]:
        processes = table if table is not None else self._process_table()
        profile = str(self.profile_dir.resolve())
        markers = (
            f"--user-data-dir={profile}",
            f'--user-data-dir="{profile}"',
        )
        own_pid = os.getpid()
        pids: List[int] = []
        for pid, (_ppid, command) in processes.items():
            if pid == own_pid:
                continue
            if any(marker in command for marker in markers):
                pids.append(pid)
        return pids

    def _lock_owned_by_orphan_or_self(
        self, lock_pid: int, table: Dict[int, Tuple[int, str]]
    ) -> bool:
        current = lock_pid
        seen: set[int] = set()
        own_pid = os.getpid()
        while current > 0 and current not in seen:
            seen.add(current)
            entry = table.get(current)
            if entry is None:
                return True
            ppid, command = entry
            if current == own_pid:
                return True
            lowered = command.lower()
            if current != lock_pid and "dayvault" in lowered and "python" in lowered:
                # Another live DayVault process owns this browser.
                return False
            if ppid <= 1:
                return True
            current = ppid
        return True

    def _terminate_pids(self, pids: List[int]) -> None:
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        deadline = time.monotonic() + 2.0
        remaining = list(pids)
        while remaining and time.monotonic() < deadline:
            remaining = [pid for pid in remaining if self._pid_alive(pid)]
            if remaining:
                time.sleep(0.05)
        for pid in remaining:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        if remaining:
            time.sleep(0.1)

    def _clear_singleton_files(self) -> None:
        for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            path = self.profile_dir / name
            try:
                if path.is_symlink() or path.exists():
                    path.unlink()
            except OSError:
                pass

    def _prepare_profile_dir(self) -> None:
        """
        Reclaim the dedicated profile from stale/orphaned DayVault browsers
        before launching a new persistent context.

        Chromium refuses to open a profile that is already in use. A previous
        daemon process that was killed can leave its Playwright browser process
        running with SingletonLock still pointing at it, which otherwise blocks
        every future sync and sign-in attempt.
        """
        table = self._process_table()
        profile_pids = self._list_profile_processes(table)
        lock_path = self.profile_dir / "SingletonLock"
        lock_present = lock_path.is_symlink() or lock_path.exists()
        lock_pid = self._singleton_lock_pid() if lock_present else None

        if not lock_present and not profile_pids:
            self._clear_singleton_files()
            return

        owner_pid: Optional[int] = lock_pid
        if owner_pid is None and profile_pids:
            pid_set = set(profile_pids)
            roots = [
                pid
                for pid in profile_pids
                if table.get(pid, (0, ""))[0] not in pid_set
            ]
            owner_pid = roots[0] if roots else profile_pids[0]

        reclaim = (
            owner_pid is None
            or not self._pid_alive(owner_pid)
            or self._lock_owned_by_orphan_or_self(owner_pid, table)
        )
        if reclaim:
            if profile_pids:
                self._terminate_pids(profile_pids)
            self._clear_singleton_files()
            return

        raise GooglePhotosError(
            "The Google Photos browser profile is currently in use by another "
            "DayVault process. Close the open sign-in window or wait for the "
            "current sync to finish, then try again."
        )

    def _run_on_browser_thread(self, fn: Callable[[], Any]) -> Any:
        future = self._executor.submit(fn)
        return future.result()

    def _capture_user_agent(self, page: Any) -> None:
        try:
            ua = page.evaluate("() => navigator.userAgent")
        except Exception:
            return
        if isinstance(ua, str) and ua:
            self._user_agent = ua

    def _browser_http_bootstrap_on_thread(
        self,
    ) -> Optional[Tuple[List[Dict[str, Any]], str]]:
        """Collect cookies (and browser UA) from the persistent browser context."""
        ctx = self._ensure_context_on_thread(headless=True)
        cookies_fn = getattr(ctx, "cookies", None)
        if not callable(cookies_fn):
            return None
        try:
            cookies = cookies_fn()
        except Exception:
            return None
        if not isinstance(cookies, list) or not cookies:
            return None
        ua = self._user_agent
        if not ua:
            page = None
            created_page = False
            pages = list(getattr(ctx, "pages", None) or [])
            if pages:
                page = pages[0]
            else:
                new_page = getattr(ctx, "new_page", None)
                if callable(new_page):
                    try:
                        page = new_page()
                        created_page = True
                    except Exception:
                        page = None
            if page is not None:
                self._capture_user_agent(page)
                if created_page:
                    try:
                        page.close()
                    except Exception:
                        pass
            ua = self._user_agent
        return cookies, ua or _DEFAULT_USER_AGENT

    def _prepare_http_session(
        self, force_refresh: bool = False
    ) -> Optional[requests.Session]:
        """
        Build a requests.Session from the authenticated browser profile cookies.
        Returns None when no browser cookies are available (e.g. test doubles),
        allowing callers to fall back to browser UI actions.
        """
        with self._http_lock:
            if self._http_session is not None and not force_refresh:
                return self._http_session
        bootstrap = self._run_on_browser_thread(self._browser_http_bootstrap_on_thread)
        if bootstrap is None:
            return None
        cookies, user_agent = bootstrap
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": user_agent,
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        for cookie in cookies:
            name = cookie.get("name")
            value = cookie.get("value")
            if not name:
                continue
            try:
                session.cookies.set(
                    name,
                    value or "",
                    domain=cookie.get("domain"),
                    path=cookie.get("path") or "/",
                )
            except Exception:
                continue
        with self._http_lock:
            old = self._http_session
            self._http_session = session
            self._rpc_config = None
            self._rpc_config_time = 0.0
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        return session

    def _invalidate_rpc_config(self) -> None:
        with self._http_lock:
            self._rpc_config = None
            self._rpc_config_time = 0.0

    def _reset_http_session(self) -> None:
        """Drop cached cookies/RPC config so a fresh sign-in is picked up."""
        with self._http_lock:
            old = self._http_session
            self._http_session = None
            self._rpc_config = None
            self._rpc_config_time = 0.0
        if old is not None:
            try:
                old.close()
            except Exception:
                pass

    def _ensure_rpc_config(
        self, session: requests.Session, force: bool = False
    ) -> Dict[str, Any]:
        with self._http_lock:
            config = self._rpc_config
            fetched = self._rpc_config_time
        if (
            config is not None
            and not force
            and (time.time() - fetched) < _RPC_CONFIG_TTL_SECONDS
        ):
            return config

        response = session.get(
            GOOGLE_PHOTOS_URL,
            timeout=(10, 30),
            allow_redirects=True,
        )
        if "accounts.google.com" in (getattr(response, "url", "") or ""):
            self._authenticated = False
            raise GooglePhotosAuthError(GPHOTOS_AUTH_MESSAGE)
        if response.status_code >= 400:
            raise _HttpDownloadError(
                f"Google Photos config request failed ({response.status_code})",
                response.status_code,
            )
        text = getattr(response, "text", "") or ""
        marker = text.find("WIZ_global_data")
        if marker < 0:
            # A signed-out response may still be 200 HTML; treat as auth failure.
            self._authenticated = False
            raise GooglePhotosAuthError(GPHOTOS_AUTH_MESSAGE)
        equals = text.find("=", marker)
        brace = text.find("{", equals)
        if equals < 0 or brace < 0:
            raise _DirectDownloadUnavailable("Could not locate Google Photos RPC config")
        try:
            data, _end = json.JSONDecoder().raw_decode(text, brace)
        except ValueError as exc:
            raise _DirectDownloadUnavailable(
                "Could not parse Google Photos RPC config"
            ) from exc
        if not isinstance(data, dict):
            raise _DirectDownloadUnavailable("Unexpected Google Photos RPC config")
        config = {
            "FdrFJe": str(data.get("FdrFJe") or ""),
            "cfb2h": str(data.get("cfb2h") or ""),
            "SNlM0e": str(data.get("SNlM0e") or ""),
            "Im6cmf": str(data.get("Im6cmf") or "/_/PhotosUi"),
        }
        with self._http_lock:
            self._rpc_config = config
            self._rpc_config_time = time.time()
        return config

    def _rpc_once(
        self,
        session: requests.Session,
        rpcid: str,
        payload_data: List[Any],
    ) -> Any:
        config = self._ensure_rpc_config(session)
        payload = [
            rpcid,
            json.dumps(payload_data, separators=(",", ":")),
            None,
            "generic",
        ]
        body = "&".join(
            [
                "f.req=" + quote(json.dumps([[payload]], separators=(",", ":")), safe=""),
                "at=" + quote(config.get("SNlM0e") or "", safe=""),
            ]
        )
        base = "https://photos.google.com" + (config.get("Im6cmf") or "/_/PhotosUi")
        url = base + "/data/batchexecute"
        params = {
            "rpcids": rpcid,
            "source-path": "/",
            "f.sid": config.get("FdrFJe") or "",
            "bl": config.get("cfb2h") or "",
            "rt": "c",
        }
        headers = {
            "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
            "x-same-domain": "1",
            "referer": GOOGLE_PHOTOS_URL,
            "origin": "https://photos.google.com",
        }
        response = session.post(
            url,
            params=params,
            data=body,
            headers=headers,
            timeout=(10, 30),
            allow_redirects=True,
        )
        if "accounts.google.com" in (getattr(response, "url", "") or ""):
            self._authenticated = False
            raise GooglePhotosAuthError(GPHOTOS_AUTH_MESSAGE)
        if response.status_code in (401, 403):
            self._authenticated = False
            raise GooglePhotosAuthError(GPHOTOS_AUTH_MESSAGE)
        if response.status_code >= 400:
            raise _HttpDownloadError(
                f"Google Photos RPC {rpcid} failed ({response.status_code})",
                response.status_code,
            )
        text = getattr(response, "text", "") or ""
        if "accounts.google.com/ServiceLogin" in text and '"wrb.fr"' not in text:
            self._authenticated = False
            raise GooglePhotosAuthError(GPHOTOS_AUTH_MESSAGE)
        for line in text.splitlines():
            if not line.startswith("[") or '"wrb.fr"' not in line:
                continue
            try:
                chunk = json.loads(line)
            except ValueError:
                continue
            if not isinstance(chunk, list):
                continue
            for entry in chunk:
                if (
                    isinstance(entry, list)
                    and len(entry) >= 3
                    and entry[0] == "wrb.fr"
                    and entry[1] == rpcid
                ):
                    raw = entry[2]
                    if isinstance(raw, str) and raw:
                        try:
                            return json.loads(raw)
                        except ValueError:
                            return None
                    return raw
        return None

    def _rpc(self, rpcid: str, payload_data: List[Any]) -> Any:
        """Call a Google Photos batchexecute RPC with cookie/config refresh."""
        session = self._prepare_http_session()
        if session is None:
            raise _DirectDownloadUnavailable("No authenticated browser cookies available")
        last_error: Optional[Exception] = None
        for attempt in range(3):
            try:
                result = self._rpc_once(session, rpcid, payload_data)
                self._authenticated = True
                return result
            except GooglePhotosCancelled:
                raise
            except GooglePhotosAuthError:
                if attempt < 1:
                    try:
                        session = self._prepare_http_session(force_refresh=True) or session
                    except Exception:
                        pass
                    self._invalidate_rpc_config()
                    continue
                raise
            except Exception as exc:
                last_error = exc
                if attempt < 2:
                    self._invalidate_rpc_config()
                    try:
                        session = self._prepare_http_session(force_refresh=attempt > 0) or session
                    except Exception:
                        pass
                    time.sleep(0.15 * (attempt + 1))
                    continue
                raise
        if last_error is not None:
            raise last_error
        return None

    def _ensure_context_on_thread(self, *, headless: bool) -> Any:
        if self._context is not None:
            return self._context

        if self._driver_factory is not None:
            self._context = self._driver_factory()
            return self._context

        self._prepare_profile_dir()

        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise GooglePhotosError(
                "Playwright is not installed. Run 'pip install playwright' in your DayVault environment."
            ) from exc

        self._pw = sync_playwright().start()
        browser_opts = _browser_launch_options(self.browser)
        launch_kwargs: Dict[str, Any] = {
            "user_data_dir": str(self.profile_dir),
            "headless": headless,
            "accept_downloads": True,
            "viewport": {"width": 1280, "height": 900},
            "ignore_default_args": ["--enable-automation"],
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ],
            **browser_opts,
        }

        try:
            self._context = self._pw.chromium.launch_persistent_context(**launch_kwargs)
        except Exception as exc:
            if "channel" in launch_kwargs and self.browser == "auto":
                launch_kwargs.pop("channel", None)
                try:
                    self._context = self._pw.chromium.launch_persistent_context(**launch_kwargs)
                    return self._context
                except Exception as fallback_exc:
                    exc = fallback_exc
            self._close_on_thread()
            msg = str(exc)
            if "Executable doesn't exist" in msg or "playwright install" in msg.lower():
                raise GooglePhotosError(
                    "No compatible browser found for Google Photos. Install Google Chrome or Brave, "
                    "or run: python -m playwright install chromium"
                ) from exc
            raise
        return self._context

    def _close_on_thread(self) -> None:
        ctx = self._context
        pw = self._pw
        self._context = None
        self._pw = None
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass

    def _is_logged_in_url(self, url: str) -> bool:
        lower = (url or "").lower()
        return (
            lower.startswith("https://photos.google.com")
            and "accounts.google.com" not in lower
            and "/about" not in lower
        )

    def _is_logged_in_page(self, page: Any) -> bool:
        if not self._is_logged_in_url(getattr(page, "url", "")):
            return False
        try:
            ready = page.evaluate(
                """() => {
                    if (document.querySelector('a[href*="ServiceLogin"], a[href*="accounts.google.com"]')) {
                        const text = (document.body && document.body.innerText) || '';
                        if (/\\bSign in\\b/i.test(text) && !document.querySelector('a[href*="/photo/"]')) {
                            return false;
                        }
                    }
                    return Boolean(
                        document.querySelector(
                            'a[href*="/photo/"], input[aria-label*="Search"], [aria-label*="Search your photos"], [aria-label*="Upload"]'
                        )
                    );
                }"""
            )
            if isinstance(ready, bool):
                return ready
        except Exception:
            return False
        return True

    def authenticate(self, interactive: bool = False, timeout_seconds: int = 300) -> bool:
        """
        Verify an existing Google Photos browser session or open a visible
        browser window for one-time interactive login.
        """
        def _auth() -> bool:
            if not interactive:
                if not self._profile_has_cookies() and self._driver_factory is None:
                    self._authenticated = False
                    raise GooglePhotosAuthError(GPHOTOS_AUTH_MESSAGE)
                ctx = self._ensure_context_on_thread(headless=True)
                page = ctx.new_page()
                try:
                    page.goto(GOOGLE_PHOTOS_URL, wait_until="domcontentloaded", timeout=30_000)
                    self._capture_user_agent(page)
                    deadline = time.monotonic() + 10.0
                    logged_in = False
                    while time.monotonic() < deadline:
                        if self._is_logged_in_page(page):
                            logged_in = True
                            break
                        page.wait_for_timeout(250)
                    if not logged_in:
                        self._authenticated = False
                        raise GooglePhotosAuthError(GPHOTOS_AUTH_MESSAGE)
                    self._authenticated = True
                    self._reset_http_session()
                    return True
                finally:
                    try:
                        page.close()
                    except Exception:
                        pass

            # Interactive sign-in: close any headless context first and open visible window
            self._close_on_thread()
            self._reset_http_session()
            try:
                ctx = self._ensure_context_on_thread(headless=False)
                page = ctx.pages[0] if getattr(ctx, "pages", None) else ctx.new_page()
                try:
                    page.bring_to_front()
                except Exception:
                    pass
                login_url = "https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Fphotos.google.com%2F"
                page.goto(login_url, wait_until="domcontentloaded", timeout=30_000)
                deadline = time.monotonic() + max(30, int(timeout_seconds))
                while time.monotonic() < deadline:
                    pages = [tab for tab in ctx.pages if not tab.is_closed()]
                    if not pages:
                        raise GooglePhotosAuthError(
                            "Google Photos sign-in window was closed before completing."
                        )
                    signed_in_page = next((p for p in pages if self._is_logged_in_page(p)), None)
                    # Keep Playwright processing page and context events while
                    # the user signs in and while the library finishes loading.
                    active_page = signed_in_page or pages[0]
                    try:
                        active_page.wait_for_timeout(500)
                    except Exception:
                        if active_page.is_closed():
                            continue
                        raise
                    if signed_in_page is not None and self._is_logged_in_page(signed_in_page):
                        self._capture_user_agent(signed_in_page)
                        self._authenticated = True
                        self._reset_http_session()
                        return True
                raise GooglePhotosAuthError("Timed out waiting for Google Photos sign-in.")
            except Exception:
                self._authenticated = False
                raise
            finally:
                try:
                    self._close_on_thread()
                except Exception:
                    pass
                self._harden_permissions()

        return bool(self._run_on_browser_thread(_auth))

    def _extract_grid_items(self, page: Any) -> List[Dict[str, str]]:
        """Collect visible photo/video anchors from the current Google Photos DOM."""
        return page.evaluate(
            """() => {
                const results = [];
                const seen = new Set();
                const links = document.querySelectorAll('a[href*="/photo/"]');
                for (const el of links) {
                    const href = el.getAttribute('href') || '';
                    const match = href.match(/\\/photo\\/([A-Za-z0-9_-]+)/);
                    if (!match) continue;
                    const id = match[1];
                    if (seen.has(id)) continue;
                    seen.add(id);
                    const label = el.getAttribute('aria-label') || '';
                    results.push({ id, href, label });
                }
                return results;
            }"""
        )

    def _discover_media_rpc(
        self,
        media_type: str,
        limit: Optional[int],
        known: set[str],
        stop_after_known_streak: int,
        after_date: Optional[datetime] = None,
    ) -> Optional[List[MediaItem]]:
        """Fast library scan using Google Photos' own batchexecute listing RPC."""
        try:
            session = self._prepare_http_session()
        except GooglePhotosAuthError:
            raise
        except Exception:
            return None
        if session is None:
            return None

        after_utc = _normalize_utc(after_date)
        max_pages = 25 if (after_utc is not None and limit is not None) else 200
        older_streak_limit = stop_after_known_streak if stop_after_known_streak > 0 else 15
        try:
            discovered: Dict[str, MediaItem] = {}
            consecutive_known = 0
            consecutive_older = 0
            seen: set[str] = set()
            page_token: Optional[str] = None
            for _ in range(max_pages):
                page = self._rpc(
                    "EzkLib",
                    ["", [[4, "ra", 0, 0]], page_token],
                )
                if page is None:
                    raise _DirectDownloadUnavailable("Empty library RPC response")
                if not isinstance(page, list) or not page:
                    break
                raw_items = page[0] if isinstance(page[0], list) else []
                next_token = page[1] if len(page) > 1 and isinstance(page[1], str) else None
                for raw in raw_items:
                    info = _parse_rpc_item(raw)
                    if info is None:
                        continue
                    photo_id = info["id"]
                    if photo_id in seen:
                        continue
                    seen.add(photo_id)
                    canonical_id = f"gphotos:{photo_id}"

                    if photo_id in known or canonical_id in known:
                        consecutive_known += 1
                        if (
                            known
                            and stop_after_known_streak > 0
                            and consecutive_known >= stop_after_known_streak
                        ):
                            self._authenticated = True
                            return list(discovered.values())
                        continue

                    created = _normalize_utc(info["created"])
                    uploaded = _normalize_utc(info.get("uploaded"))
                    if after_utc is not None:
                        if created is None or created < after_utc:
                            if uploaded is None or uploaded < after_utc:
                                consecutive_older += 1
                                if consecutive_older >= older_streak_limit:
                                    self._authenticated = True
                                    return list(discovered.values())
                            else:
                                consecutive_older = 0
                            continue
                        consecutive_older = 0

                    is_video = bool(info["is_video"])
                    if media_type == "photos" and is_video:
                        continue
                    if media_type == "videos" and not is_video:
                        continue

                    consecutive_known = 0
                    fallback_name = _fallback_filename(photo_id, is_video, created)
                    item = MediaItem(
                        id=canonical_id,
                        filename=fallback_name,
                        size=0,
                        created=created,
                        item_type="video" if is_video else "image",
                        is_video=is_video,
                        asset={
                            "photo_id": photo_id,
                            "href": f"./photo/{photo_id}",
                            "thumbnail_url": info.get("thumbnail_url"),
                            "upload_ts": uploaded,
                        },
                        source_provider="gphotos",
                        source_item_id=photo_id,
                    )
                    setattr(item, "_stream_fn", self.stream_item_to_file)
                    discovered[canonical_id] = item
                    if limit and len(discovered) >= limit:
                        self._authenticated = True
                        return list(discovered.values())

                if not next_token or next_token == page_token:
                    break
                page_token = next_token
            self._authenticated = True
            return list(discovered.values())
        except GooglePhotosAuthError:
            raise
        except Exception as exc:
            logger.warning(
                "Google Photos RPC discovery failed (%s); falling back to DOM scan",
                type(exc).__name__,
            )
            return None

    def _discover_media_dom(
        self,
        media_type: str,
        limit: Optional[int],
        known: set[str],
        stop_after_known_streak: int,
        after_date: Optional[datetime] = None,
    ) -> List[MediaItem]:
        """Legacy DOM-scrolling discovery used when RPC is unavailable."""
        after_utc = _normalize_utc(after_date)
        older_streak_limit = stop_after_known_streak if stop_after_known_streak > 0 else 15

        def _discover() -> List[MediaItem]:
            if not self._authenticated and self._driver_factory is None:
                # Re-verify headless session automatically
                if not self._profile_has_cookies():
                    raise GooglePhotosAuthError(GPHOTOS_AUTH_MESSAGE)
            ctx = self._ensure_context_on_thread(headless=True)
            page = ctx.new_page()
            discovered: Dict[str, MediaItem] = {}
            consecutive_known = 0
            consecutive_older = 0
            stagnant_scrolls = 0
            last_total_seen = 0
            seen_order: set[str] = set()

            try:
                page.goto(GOOGLE_PHOTOS_URL, wait_until="domcontentloaded", timeout=30_000)
                page.wait_for_timeout(2000)
                if not self._is_logged_in_url(page.url):
                    self._authenticated = False
                    raise GooglePhotosAuthError(GPHOTOS_AUTH_MESSAGE)
                self._authenticated = True

                for _ in range(200):
                    raw_items = self._extract_grid_items(page)
                    for entry in raw_items:
                        photo_id = entry.get("id") or ""
                        if not photo_id or photo_id in seen_order:
                            continue
                        seen_order.add(photo_id)
                        canonical_id = f"gphotos:{photo_id}"

                        if photo_id in known or canonical_id in known:
                            consecutive_known += 1
                            if (
                                known
                                and stop_after_known_streak > 0
                                and consecutive_known >= stop_after_known_streak
                            ):
                                return list(discovered.values())
                            continue

                        is_video, created, fallback_name = _parse_aria_label(
                            entry.get("label") or "", photo_id
                        )
                        created_utc = _normalize_utc(created)
                        if after_utc is not None:
                            if created_utc is None or created_utc < after_utc:
                                consecutive_older += 1
                                if consecutive_older >= older_streak_limit:
                                    return list(discovered.values())
                                continue
                            consecutive_older = 0

                        if media_type == "photos" and is_video:
                            continue
                        if media_type == "videos" and not is_video:
                            continue

                        consecutive_known = 0
                        item = MediaItem(
                            id=canonical_id,
                            filename=fallback_name,
                            size=0,
                            created=created_utc,
                            item_type="video" if is_video else "image",
                            is_video=is_video,
                            asset={"photo_id": photo_id, "href": entry.get("href") or ""},
                            source_provider="gphotos",
                            source_item_id=photo_id,
                        )
                        setattr(item, "_stream_fn", self.stream_item_to_file)
                        discovered[canonical_id] = item
                        if limit and len(discovered) >= limit:
                            return list(discovered.values())

                    if len(seen_order) == last_total_seen:
                        stagnant_scrolls += 1
                        if stagnant_scrolls >= 4:
                            break
                    else:
                        stagnant_scrolls = 0
                        last_total_seen = len(seen_order)

                    page.mouse.wheel(0, 2200)
                    page.wait_for_timeout(1200)

                return list(discovered.values())
            finally:
                try:
                    page.close()
                except Exception:
                    pass

        return self._run_on_browser_thread(_discover)

    def discover_media(
        self,
        media_type: str = "all",
        limit: Optional[int] = None,
        known_ids: Optional[set[str]] = None,
        stop_after_known_streak: int = 15,
        after_date: Optional[datetime] = None,
    ) -> List[MediaItem]:
        """
        Scan Google Photos newest-first and return undiscovered ``MediaItem``s.

        When ``after_date`` is set, items older than ``after_date`` are skipped
        and discovery stops once pagination moves past ``after_date``. Never
        deletes or removes anything from DayVault when items are absent.
        """
        known = known_ids or set()
        rpc_items = self._discover_media_rpc(
            media_type=media_type,
            limit=limit,
            known=known,
            stop_after_known_streak=stop_after_known_streak,
            after_date=after_date,
        )
        if rpc_items is not None:
            return rpc_items
        return self._discover_media_dom(
            media_type=media_type,
            limit=limit,
            known=known,
            stop_after_known_streak=stop_after_known_streak,
            after_date=after_date,
        )

    def discover_new_media(
        self,
        tracker: Any,
        media_type: str = "all",
        limit: Optional[int] = None,
        after_date: Optional[datetime] = None,
    ) -> List[MediaItem]:
        """Fast incremental scan that stops once previously backed-up items are reached."""
        known_ids = set(tracker.get_successful_uuids(source_provider="gphotos"))
        known_ids |= set(tracker.get_successful_uuids())
        return self.discover_media(
            media_type=media_type,
            limit=limit,
            known_ids=known_ids,
            stop_after_known_streak=15,
            after_date=after_date,
        )

    def _thumbnail_download_url(self, item: MediaItem) -> Optional[str]:
        asset = getattr(item, "asset", None)
        if not isinstance(asset, dict):
            return None
        thumb = asset.get("thumbnail_url")
        if not isinstance(thumb, str) or not thumb.startswith("https://"):
            return None
        base = re.sub(r"=[^/]*$", "", thumb)
        if getattr(item, "is_video", False):
            return base + "=dv"
        return base + "=s0-d-I"

    def _resolve_download_url_via_rpc(self, photo_id: str, item: MediaItem) -> str:
        data = self._rpc("VrseUb", [photo_id, None, None, None, None])
        if not isinstance(data, list):
            raise _DirectDownloadUnavailable("Empty Google Photos item info")
        inner = _rpc_field(data, 0)
        if not isinstance(inner, list):
            raise _DirectDownloadUnavailable("Unexpected Google Photos item info shape")
        extensions = _rpc_extensions(inner)
        is_video = bool(getattr(item, "is_video", False)) or (
            extensions.get(_EXT_VIDEO) is not None
        )
        url: Optional[str] = None
        if is_video:
            thumb = _rpc_field(data, 12)
            if not isinstance(thumb, str) or not thumb:
                thumb = _rpc_field(_rpc_field(inner, 1), 0)
            if isinstance(thumb, str) and thumb:
                url = re.sub(r"=[^/]*$", "", thumb) + "=dv"
        else:
            candidate = _rpc_field(data, 1) or _rpc_field(data, 7)
            if isinstance(candidate, str):
                url = candidate
        if not url or not url.startswith("https://"):
            raise _DirectDownloadUnavailable("No direct download URL available")
        if is_video and not getattr(item, "is_video", False):
            item.is_video = True
            item.item_type = "video"
        return url

    def _stream_http_url(
        self,
        session: requests.Session,
        url: str,
        item: MediaItem,
        dest_path: Path,
        chunk_size: int,
        progress_callback: Optional[ProgressCallback],
        should_cancel: Optional[CancelCheck],
    ) -> Tuple[str, int, str]:
        """Stream one direct Google Photos download URL to disk with hashing."""
        hasher = hashlib.sha256()
        written = 0
        total = int(item.size or 0) or None
        response: Any = None
        _check_cancel(should_cancel)
        try:
            try:
                response = session.get(
                    url,
                    headers={"Referer": GOOGLE_PHOTOS_URL},
                    stream=True,
                    timeout=(10, 30),
                    allow_redirects=True,
                )
            except TypeError:
                response = session.get(url, stream=True)
            final_url = getattr(response, "url", "") or ""
            if "accounts.google.com" in final_url:
                self._authenticated = False
                raise GooglePhotosAuthError(GPHOTOS_AUTH_MESSAGE)
            status = int(getattr(response, "status_code", 0) or 0)
            if status >= 400:
                raise _HttpDownloadError(
                    f"Google Photos download failed (HTTP {status})", status
                )
            headers = getattr(response, "headers", None) or {}
            try:
                header_total = int(headers.get("Content-Length") or 0) or None
            except (TypeError, ValueError):
                header_total = None
            if header_total:
                total = header_total
            content_type = str(headers.get("Content-Type") or "").lower()
            if content_type.startswith("text/html"):
                raise _HttpDownloadError(
                    "Google Photos returned an HTML page instead of media"
                )
            suggested = _parse_content_disposition_filename(
                str(headers.get("Content-Disposition") or "")
            )
            if suggested:
                suggested = sanitize_filename(suggested)
            display_name = suggested or item.filename
            with open(dest_path, "wb") as handle:
                for chunk in response.iter_content(chunk_size=chunk_size):
                    _check_cancel(should_cancel)
                    if not chunk:
                        continue
                    handle.write(chunk)
                    hasher.update(chunk)
                    written += len(chunk)
                    _emit_progress(
                        progress_callback,
                        "downloading",
                        filename=display_name,
                        bytes_transferred=written,
                        total_bytes=total,
                        percent=(
                            round(written / total * 100, 1) if total else None
                        ),
                    )
            if written <= 0:
                raise _HttpDownloadError("Google Photos returned an empty download")
            try:
                os.chmod(dest_path, 0o600)
            except OSError:
                pass
            self._authenticated = True
            return display_name, written, hasher.hexdigest()
        except Exception:
            if dest_path.exists():
                try:
                    dest_path.unlink()
                except OSError:
                    pass
            raise
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # pragma: no cover - defensive
                    pass

    def _try_stream_http(
        self,
        item: MediaItem,
        photo_id: str,
        dest_path: Path,
        chunk_size: int,
        progress_callback: Optional[ProgressCallback],
        should_cancel: Optional[CancelCheck],
    ) -> Optional[Tuple[str, int, str]]:
        try:
            session = self._prepare_http_session()
        except GooglePhotosAuthError:
            raise
        except Exception:
            session = None
        if session is None:
            return None

        last_error: Optional[Exception] = None
        for attempt in range(3):
            _check_cancel(should_cancel)
            if attempt == 0:
                thumb_url = self._thumbnail_download_url(item)
                if thumb_url:
                    try:
                        return self._stream_http_url(
                            session,
                            thumb_url,
                            item,
                            dest_path,
                            chunk_size,
                            progress_callback,
                            should_cancel,
                        )
                    except GooglePhotosCancelled:
                        raise
                    except GooglePhotosAuthError:
                        raise
                    except Exception as exc:
                        last_error = exc
                        logger.debug(
                            "Direct thumbnail download failed for %s (%s); resolving item URL",
                            photo_id,
                            type(exc).__name__,
                        )
            url: Optional[str] = None
            try:
                url = self._resolve_download_url_via_rpc(photo_id, item)
            except GooglePhotosCancelled:
                raise
            except GooglePhotosAuthError:
                raise
            except Exception as exc:
                last_error = exc
            if url:
                try:
                    return self._stream_http_url(
                        session,
                        url,
                        item,
                        dest_path,
                        chunk_size,
                        progress_callback,
                        should_cancel,
                    )
                except GooglePhotosCancelled:
                    raise
                except GooglePhotosAuthError:
                    raise
                except Exception as exc:
                    last_error = exc
            if attempt < 2:
                self._invalidate_rpc_config()
                try:
                    refreshed = self._prepare_http_session(force_refresh=True)
                    if refreshed is not None:
                        session = refreshed
                except Exception:
                    pass
                time.sleep(0.15 * (attempt + 1))

        if isinstance(last_error, _DirectDownloadUnavailable):
            return None
        if last_error is not None:
            raise last_error
        return None

    def _download_via_browser(
        self,
        item: MediaItem,
        photo_id: str,
        dest_path: Path,
        should_cancel: Optional[CancelCheck],
    ) -> Tuple[str, int, str]:
        """Fallback download through the Google Photos web UI."""
        ctx = self._ensure_context_on_thread(headless=True)
        page = ctx.new_page()
        try:
            target_url = f"{GOOGLE_PHOTOS_URL}photo/{photo_id}"
            page.goto(target_url, wait_until="domcontentloaded", timeout=30_000)
            if hasattr(page, "wait_for_selector"):
                try:
                    page.wait_for_selector(
                        '[aria-label="More options"], [aria-label="Info"], [aria-label*="Zoom"]',
                        timeout=15_000,
                    )
                except Exception:
                    pass
            page.wait_for_timeout(500)
            if not self._is_logged_in_url(page.url):
                self._authenticated = False
                raise GooglePhotosAuthError(GPHOTOS_AUTH_MESSAGE)
            _check_cancel(should_cancel)

            download = None
            if hasattr(page, "locator"):
                try:
                    with page.expect_download(timeout=30_000) as download_info:
                        more_btn = page.locator('[aria-label="More options"]').first
                        more_btn.click(timeout=10_000)
                        dl_item = page.locator(
                            '[role="menuitem"]:has-text("Download"), [aria-label="Download"]'
                        ).first
                        dl_item.click(timeout=10_000)
                    download = download_info.value
                except Exception as menu_exc:
                    _check_cancel(should_cancel)
                    logger.debug(
                        "More options download failed for %s (%s); trying Shift+D...",
                        photo_id,
                        type(menu_exc).__name__,
                    )

            if download is None:
                with page.expect_download(timeout=30_000) as download_info:
                    # Shift+D is Google Photos' built-in original download shortcut.
                    page.keyboard.press("Shift+D")
                download = download_info.value

            suggested = sanitize_filename(download.suggested_filename or item.filename)
            download.save_as(str(dest_path))
            _check_cancel(should_cancel)

            try:
                os.chmod(dest_path, 0o600)
            except OSError:
                pass

            actual_size = int(dest_path.stat().st_size)
            sha256_hex = compute_sha256(dest_path)
            return suggested, actual_size, sha256_hex
        except Exception:
            if dest_path.exists():
                try:
                    dest_path.unlink()
                except OSError:
                    pass
            raise
        finally:
            try:
                page.close()
            except Exception:
                pass

    def stream_item_to_file(
        self,
        item: MediaItem,
        dest_path: Path,
        chunk_size: int = 1024 * 1024,
        progress_callback: Optional[ProgressCallback] = None,
        should_cancel: Optional[CancelCheck] = None,
    ) -> str:
        """
        Download the original Google Photos asset into ``dest_path``, compute
        its SHA-256 hash, and update ``item.filename`` / ``item.size``.

        Uses direct authenticated HTTP streaming when possible (mirroring the
        iCloud pipeline), with the Playwright UI download as a fallback.
        """
        photo_id = getattr(item, "source_item_id", None) or item.id.removeprefix("gphotos:")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        _check_cancel(should_cancel)
        _emit_progress(
            progress_callback,
            "downloading",
            filename=item.filename,
            bytes_transferred=0,
            total_bytes=item.size or None,
            percent=0.0 if item.size else None,
        )

        result = self._try_stream_http(
            item,
            photo_id,
            dest_path,
            chunk_size,
            progress_callback,
            should_cancel,
        )
        if result is None:
            result = self._run_on_browser_thread(
                lambda: self._download_via_browser(
                    item, photo_id, dest_path, should_cancel
                )
            )
        suggested_name, actual_size, sha256_hex = result
        if suggested_name:
            item.filename = suggested_name
        item.size = actual_size
        _emit_progress(
            progress_callback,
            "download_complete",
            filename=item.filename,
            bytes_transferred=actual_size,
            total_bytes=actual_size,
            percent=100.0,
        )
        return sha256_hex

    def close_browser(self) -> None:
        """Close the Playwright browser context between syncs to free RAM."""
        try:
            self._run_on_browser_thread(self._close_on_thread)
        except Exception:
            pass

    def close(self) -> None:
        self.close_browser()
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass


class GooglePhotosSource:
    """``MediaSourceProvider`` implementation for Google Photos."""

    source_name = "gphotos"

    def __init__(self, manager: Optional[GooglePhotosManager] = None):
        self.manager = manager or GooglePhotosManager()

    @property
    def is_authenticated(self) -> bool:
        return self.manager.is_authenticated

    def authenticate(self, interactive: bool = False) -> bool:
        return self.manager.authenticate(interactive=interactive)

    def discover_media(
        self,
        media_type: str = "all",
        limit: Optional[int] = None,
        after_date: Optional[datetime] = None,
    ) -> List[MediaItem]:
        return self.manager.discover_media(
            media_type=media_type, limit=limit, after_date=after_date
        )

    def discover_new_media(
        self,
        tracker: Any,
        media_type: str = "all",
        limit: Optional[int] = None,
        after_date: Optional[datetime] = None,
    ) -> List[MediaItem]:
        return self.manager.discover_new_media(
            tracker=tracker, media_type=media_type, limit=limit, after_date=after_date
        )

    def stream_to_file(
        self,
        item: Any,
        dest_path: Path,
        chunk_size: int = 1024 * 1024,
        progress_callback: Optional[ProgressCallback] = None,
        should_cancel: Optional[CancelCheck] = None,
    ) -> str:
        return self.manager.stream_item_to_file(
            item,
            dest_path,
            chunk_size=chunk_size,
            progress_callback=progress_callback,
            should_cancel=should_cancel,
        )

    def close(self) -> None:
        self.manager.close()
