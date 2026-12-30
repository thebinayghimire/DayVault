"""
dayvault.web_auth
~~~~~~~~~~~~~~~~~
Non-blocking, loopback-only authentication managers for the DayVault web
dashboard (Telegram QR / Phone+OTP+2FA and Apple iCloud Photos + 2FA/2SA).

All credentials are persisted exclusively to macOS Keychain via
``dayvault.keychain`` and session files are hardened to ``0700`` / ``0600``.
Secrets and raw hashes are never returned in public status snapshots.
"""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import logging
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
)

from dayvault.client import DayVaultTelegramClient
from dayvault.icloud import DEFAULT_ICLOUD_SESSION_DIR, ICloudAuthError, ICloudPhotosManager
from dayvault.keychain import (
    clear_apple_credentials,
    get_default_telegram_credentials,
    get_stored_api_hash,
    get_stored_api_id,
    get_stored_apple_id,
    get_stored_apple_password,
    mask_secret,
    parse_telegram_credentials_blob,
    store_apple_credentials,
    store_credentials,
)
from dayvault.security import sanitize_error, sanitize_text
from dayvault.session_manager import audit_session_permissions, enforce_session_permissions, get_actual_session_file

logger = logging.getLogger("dayvault.web_auth")

MAX_QR_REFRESHES = 6
QR_STEP_SECONDS = 30.0
ICLOUD_RETRY_SECONDS = 120


def _telegram_auth_error(exc: Exception, fallback: str) -> str:
    if isinstance(exc, FloodWaitError):
        return f"Too many attempts. Please wait {exc.seconds} seconds and try again."
    return sanitize_error(exc, 200) or fallback


def _is_icloud_throttle(exc: BaseException) -> bool:
    current: Optional[BaseException] = exc
    while current is not None:
        if str(getattr(current, "code", "")) in {"503", "-900007"}:
            return True
        if getattr(getattr(current, "response", None), "status_code", None) == 503:
            return True
        if re.search(r"(?<!\d)(?:503|-900007)(?!\d)", str(current)):
            return True
        current = current.__cause__
    return False


def render_qr_data_uri(url: str) -> str:
    """Render a QR code URL into a base64 PNG data URI (CSP-compatible)."""
    import qrcode

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0b1220", back_color="#ffffff")
    buf = BytesIO()
    img.save(buf, format="PNG")
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def telegram_readiness() -> Dict[str, Any]:
    """Return non-secret Telegram configuration readiness on this Mac."""
    stored_id = get_stored_api_id()
    stored_hash = get_stored_api_hash()
    has_stored = stored_id is not None and bool(stored_hash)
    defaults = get_default_telegram_credentials()
    has_keys = has_stored or (defaults is not None)
    session_file = get_actual_session_file()
    has_session = session_file.exists() and session_file.stat().st_size > 0
    return {
        "has_keys": has_keys,
        "has_stored_keys": has_stored,
        "using_default_keys": (not has_stored) and (defaults is not None),
        "has_session": has_session,
        "api_id_masked": mask_secret(str(stored_id)) if stored_id else None,
    }


def icloud_readiness() -> Dict[str, Any]:
    """Return non-secret Apple iCloud configuration readiness on this Mac."""
    apple_id = get_stored_apple_id()
    apple_pw = get_stored_apple_password()
    has_creds = bool(apple_id and apple_pw)
    has_cookies = False
    try:
        if DEFAULT_ICLOUD_SESSION_DIR.exists():
            has_cookies = any(
                p.is_file() and p.stat().st_size > 0
                for p in DEFAULT_ICLOUD_SESSION_DIR.iterdir()
            )
    except OSError:
        has_cookies = False
    return {
        "has_credentials": has_creds,
        "has_session": has_creds and has_cookies,
        "apple_id_masked": mask_secret(apple_id, show_last=6) if apple_id else None,
    }


class TelegramWebAuthManager:
    """Manages non-blocking Telegram login (QR code + Phone/OTP/2FA) for the dashboard."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state: str = "idle"
        self._mode: Optional[str] = None
        self._qr_data_uri: Optional[str] = None
        self._qr_expires_at: Optional[float] = None
        self._phone: Optional[str] = None
        self._phone_masked: Optional[str] = None
        self._code_length: Optional[int] = None
        self._account: Optional[str] = None
        self._message: str = ""
        self._error: Optional[str] = None
        self._client: Optional[DayVaultTelegramClient] = None
        self._task: Optional[asyncio.Future] = None
        self._send_ping: bool = True

    def snapshot(self) -> Dict[str, Any]:
        readiness = telegram_readiness()
        with self._lock:
            return {
                "state": self._state,
                "mode": self._mode,
                "qr_data_uri": self._qr_data_uri,
                "qr_expires_at": self._qr_expires_at,
                "phone_masked": self._phone_masked,
                "code_length": self._code_length if self._state == "needs_code" else None,
                "account": self._account,
                "message": self._message,
                "error": self._error,
                **readiness,
            }

    def save_api_keys(
        self,
        *,
        api_id: Optional[Any] = None,
        api_hash: Optional[str] = None,
        raw_text: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Validate and store Telegram API credentials into macOS Keychain."""
        parsed_id: Optional[int] = None
        parsed_hash: Optional[str] = None

        if raw_text:
            parsed_id, parsed_hash = parse_telegram_credentials_blob(raw_text)

        if api_id is not None and str(api_id).strip():
            raw_id = str(api_id).strip()
            if not raw_id.isdigit() or int(raw_id) <= 0:
                raise ValueError("API ID must be a positive integer.")
            parsed_id = int(raw_id)

        if api_hash is not None and str(api_hash).strip():
            parsed_hash = str(api_hash).strip()

        if parsed_id is None or not parsed_hash:
            raise ValueError(
                "Could not find both API ID and API Hash. Paste both values from my.telegram.org."
            )

        store_credentials(parsed_id, parsed_hash)
        return {
            "saved": True,
            "api_id_masked": mask_secret(str(parsed_id)),
            "api_hash_masked": mask_secret(parsed_hash),
        }

    def _resolve_api_keys(self) -> Tuple[int, str]:
        api_id = get_stored_api_id()
        api_hash = get_stored_api_hash()
        if api_id is not None and api_hash:
            return api_id, api_hash
        defaults = get_default_telegram_credentials()
        if defaults is not None:
            return defaults
        raise ValueError(
            "Telegram API keys are not configured yet. Paste your API ID and API Hash from my.telegram.org first."
        )

    @staticmethod
    def _new_auth_client(
        api_id: int,
        api_hash: str,
        factory: Optional[Callable[[int, str], DayVaultTelegramClient]],
    ) -> DayVaultTelegramClient:
        client = (
            factory(api_id, api_hash)
            if factory is not None
            else DayVaultTelegramClient(
                api_id=api_id,
                api_hash=api_hash,
                allow_media_upload=False,
                prompt_if_missing=False,
            )
        )
        # Surface rate limits immediately in the dashboard.
        client.client.flood_sleep_threshold = 0
        return client

    async def _cleanup_client(self, client: Optional[DayVaultTelegramClient] = None) -> None:
        with self._lock:
            target = client or self._client
            if target is self._client:
                self._client = None
        if target is not None:
            try:
                await target.disconnect()
            except Exception:
                pass

    def _cancel_task_locked(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()

    async def _finalize_authorized(
        self,
        client: DayVaultTelegramClient,
        events: Any,
        *,
        on_success: Optional[Callable[[str], None]] = None,
    ) -> None:
        enforce_session_permissions()
        audit_session_permissions()
        dest = await client.get_saved_messages_destination()
        username = dest.get("username")
        first_name = dest.get("first_name")
        label = f"@{username}" if username else (first_name or "Saved Messages")
        label = sanitize_text(label, 64)

        if self._send_ping:
            try:
                await client.send_verification_ping(
                    "DayVault connected from your local macOS dashboard."
                )
            except Exception:
                pass

        await self._cleanup_client(client)
        with self._lock:
            self._state = "completed"
            self._qr_data_uri = None
            self._qr_expires_at = None
            self._account = label
            self._error = None
            self._message = f"Connected to Telegram Saved Messages as {label}."

        if on_success is not None:
            try:
                on_success(label)
            except Exception:
                pass

        if events is not None:
            events.publish(
                "telegram_auth_completed",
                {"account": label, "message": f"Connected to Telegram as {label}."},
                level="success",
            )

    def start_qr(
        self,
        loop: asyncio.AbstractEventLoop,
        events: Any,
        *,
        client_factory: Optional[Callable[[int, str], DayVaultTelegramClient]] = None,
        on_success: Optional[Callable[[str], None]] = None,
        send_ping: bool = True,
    ) -> Dict[str, Any]:
        api_id, api_hash = self._resolve_api_keys()

        with self._lock:
            self._cancel_task_locked()
            old_client = self._client
            self._client = None
            self._state = "connecting"
            self._mode = "qr"
            self._qr_data_uri = None
            self._qr_expires_at = None
            self._phone = None
            self._phone_masked = None
            self._error = None
            self._send_ping = bool(send_ping)
            self._message = "Generating Telegram QR code..."

        if events is not None:
            events.publish("telegram_auth_started", {"mode": "qr", "message": "Starting Telegram QR sign-in."})

        async def _run_qr() -> None:
            if old_client is not None:
                await self._cleanup_client(old_client)
            client = None
            try:
                client = self._new_auth_client(api_id, api_hash, client_factory)
                with self._lock:
                    self._client = client
                authorized = await client.connect()
                if authorized:
                    await self._finalize_authorized(client, events, on_success=on_success)
                    return

                qr_login = await client.client.qr_login()
                refreshes = 0
                while True:
                    qr_uri = render_qr_data_uri(qr_login.url)
                    expires_at = time.time() + QR_STEP_SECONDS
                    with self._lock:
                        self._state = "qr_ready"
                        self._qr_data_uri = qr_uri
                        self._qr_expires_at = expires_at
                        self._error = None
                        self._message = "Scan this QR code in Telegram -> Settings -> Devices -> Link Desktop Device."
                    if events is not None:
                        events.publish(
                            "telegram_auth_qr",
                            {"expires_at": expires_at, "message": "QR code ready to scan."},
                        )

                    try:
                        await qr_login.wait(timeout=QR_STEP_SECONDS)
                        await self._finalize_authorized(client, events, on_success=on_success)
                        return
                    except asyncio.TimeoutError:
                        refreshes += 1
                        if refreshes >= MAX_QR_REFRESHES:
                            await self._cleanup_client(client)
                            with self._lock:
                                self._state = "failed"
                                self._qr_data_uri = None
                                self._qr_expires_at = None
                                self._error = "QR code timed out. Click Generate QR Code to try again."
                                self._message = self._error
                            if events is not None:
                                events.publish("telegram_auth_failed", {"message": self._error}, level="error")
                            return
                        await qr_login.recreate()
                    except SessionPasswordNeededError:
                        with self._lock:
                            self._state = "needs_password"
                            self._qr_data_uri = None
                            self._qr_expires_at = None
                            self._error = None
                            self._message = "Two-step verification enabled. Enter your Telegram cloud password."
                        if events is not None:
                            events.publish(
                                "telegram_auth_needs_password",
                                {"message": self._message},
                            )
                        return
            except asyncio.CancelledError:
                if client is not None:
                    await self._cleanup_client(client)
                raise
            except Exception as exc:
                msg = _telegram_auth_error(exc, "Telegram QR authentication failed.")
                if client is not None:
                    await self._cleanup_client(client)
                with self._lock:
                    self._state = "failed"
                    self._qr_data_uri = None
                    self._qr_expires_at = None
                    self._error = msg
                    self._message = msg
                if events is not None:
                    events.publish("telegram_auth_failed", {"message": msg}, level="error")

        future = asyncio.run_coroutine_threadsafe(_run_qr(), loop)
        with self._lock:
            self._task = future
        return self.snapshot()

    def start_phone(
        self,
        loop: asyncio.AbstractEventLoop,
        events: Any,
        phone: str,
        *,
        client_factory: Optional[Callable[[int, str], DayVaultTelegramClient]] = None,
        on_success: Optional[Callable[[str], None]] = None,
        send_ping: bool = True,
    ) -> Dict[str, Any]:
        api_id, api_hash = self._resolve_api_keys()
        clean_phone = "".join(str(phone or "").split())
        if not clean_phone.startswith("+") or len(clean_phone) < 8:
            raise ValueError("Enter your phone number in international format (for example, +14155550123).")

        masked = mask_secret(clean_phone, show_last=4)
        with self._lock:
            self._cancel_task_locked()
            old_client = self._client
            self._client = None
            self._state = "connecting"
            self._mode = "phone"
            self._qr_data_uri = None
            self._qr_expires_at = None
            self._phone = clean_phone
            self._phone_masked = masked
            self._code_length = None
            self._error = None
            self._send_ping = bool(send_ping)
            self._message = f"Sending login code to {masked}..."

        if events is not None:
            events.publish("telegram_auth_started", {"mode": "phone", "message": self._message})

        async def _run_phone() -> None:
            if old_client is not None:
                await self._cleanup_client(old_client)
            client = None
            try:
                client = self._new_auth_client(api_id, api_hash, client_factory)
                with self._lock:
                    self._client = client
                authorized = await client.connect()
                if authorized:
                    await self._finalize_authorized(client, events, on_success=on_success)
                    return

                sent_code = await client.client.send_code_request(clean_phone)
                length = getattr(getattr(sent_code, "type", None), "length", None)
                with self._lock:
                    self._code_length = length if type(length) is int and length > 0 else None
                    self._state = "needs_code"
                    self._error = None
                    self._message = "Enter the verification code sent to your Telegram app or SMS."
                if events is not None:
                    events.publish("telegram_auth_needs_code", {"message": self._message})
            except Exception as exc:
                msg = _telegram_auth_error(exc, "Could not send Telegram login code.")
                if client is not None:
                    await self._cleanup_client(client)
                with self._lock:
                    self._state = "failed"
                    self._error = msg
                    self._message = msg
                if events is not None:
                    events.publish("telegram_auth_failed", {"message": msg}, level="error")

        future = asyncio.run_coroutine_threadsafe(_run_phone(), loop)
        with self._lock:
            self._task = future
        return self.snapshot()

    def submit_code(
        self,
        loop: asyncio.AbstractEventLoop,
        events: Any,
        code: str,
        *,
        on_success: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        clean_code = str(code or "").strip().replace("-", "").replace(" ", "")
        if not clean_code:
            raise ValueError("Enter the verification code from Telegram.")

        with self._lock:
            client = self._client
            phone = self._phone
            if self._state != "needs_code" or client is None or not phone:
                raise RuntimeError("No Telegram phone sign-in is waiting for a code.")

        async def _verify_code() -> Dict[str, Any]:
            try:
                await client.client.sign_in(phone=phone, code=clean_code)
                await self._finalize_authorized(client, events, on_success=on_success)
            except SessionPasswordNeededError:
                with self._lock:
                    self._state = "needs_password"
                    self._error = None
                    self._message = "Two-step verification enabled. Enter your Telegram cloud password."
                if events is not None:
                    events.publish("telegram_auth_needs_password", {"message": self._message})
            except PhoneCodeInvalidError:
                with self._lock:
                    self._state = "needs_code"
                    self._error = "That code didn't match. Please check Telegram or your SMS and try again."
                    self._message = self._error
            except PhoneCodeExpiredError:
                await self._cleanup_client(client)
                with self._lock:
                    self._state = "failed"
                    self._error = "That code expired. Click 'Send Code' to get a fresh one."
                    self._message = self._error
            except Exception as exc:
                msg = _telegram_auth_error(exc, "Verification code check failed.")
                with self._lock:
                    self._state = "needs_code"
                    self._error = msg
                    self._message = msg
            return self.snapshot()

        future = asyncio.run_coroutine_threadsafe(_verify_code(), loop)
        return future.result(timeout=20.0)

    def submit_password(
        self,
        loop: asyncio.AbstractEventLoop,
        events: Any,
        password: str,
        *,
        on_success: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        clean_password = str(password or "")
        if not clean_password:
            raise ValueError("Enter your Telegram 2FA cloud password.")

        with self._lock:
            client = self._client
            if self._state != "needs_password" or client is None:
                raise RuntimeError("No Telegram sign-in is waiting for a password.")

        async def _verify_password() -> Dict[str, Any]:
            try:
                await client.client.sign_in(password=clean_password)
                await self._finalize_authorized(client, events, on_success=on_success)
            except PasswordHashInvalidError:
                with self._lock:
                    self._state = "needs_password"
                    self._error = "Incorrect Telegram 2FA password. Please try again."
                    self._message = self._error
            except Exception as exc:
                msg = _telegram_auth_error(exc, "2FA password verification failed.")
                with self._lock:
                    self._state = "needs_password"
                    self._error = msg
                    self._message = msg
            return self.snapshot()

        future = asyncio.run_coroutine_threadsafe(_verify_password(), loop)
        return future.result(timeout=20.0)

    def cancel(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> Dict[str, Any]:
        with self._lock:
            self._cancel_task_locked()
            client = self._client
            self._client = None
            self._state = "idle"
            self._mode = None
            self._qr_data_uri = None
            self._qr_expires_at = None
            self._phone = None
            self._error = None
            self._message = ""
        if client is not None and loop is not None and loop.is_running():
            asyncio.run_coroutine_threadsafe(self._cleanup_client(client), loop)
        return self.snapshot()


class ICloudWebAuthManager:
    """Manages non-blocking Apple iCloud login and 2FA/2SA verification for the dashboard."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state: str = "idle"
        self._apple_id_masked: Optional[str] = None
        self._devices: List[Dict[str, Any]] = []
        self._message: str = ""
        self._error: Optional[str] = None
        self._invalid_credentials = False
        self._retry_at: Optional[float] = None
        self._mgr: Optional[ICloudPhotosManager] = None

    def snapshot(self) -> Dict[str, Any]:
        readiness = icloud_readiness()
        with self._lock:
            return {
                "state": self._state,
                "apple_id_masked": self._apple_id_masked or readiness.get("apple_id_masked"),
                "devices": list(self._devices),
                "message": self._message,
                "error": self._error,
                "invalid_credentials": self._invalid_credentials,
                "retry_at": self._retry_at,
                **readiness,
            }

    def start(
        self,
        events: Any,
        *,
        apple_id: Optional[str] = None,
        password: Optional[str] = None,
        manager_factory: Optional[Callable[[Optional[str]], ICloudPhotosManager]] = None,
        on_success: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        clean_id = str(apple_id or "").strip() or get_stored_apple_id()
        clean_pw = str(password or "").strip() or get_stored_apple_password()
        if not clean_id or "@" not in clean_id:
            raise ValueError("Enter a valid Apple ID email address.")
        if not clean_pw:
            raise ValueError("Enter your Apple ID password.")

        masked = mask_secret(clean_id, show_last=6)
        with self._lock:
            if self._state == "connecting" or (self._retry_at and time.time() < self._retry_at):
                return self.snapshot()
            if self._mgr is not None:
                try:
                    self._mgr.close()
                except Exception:
                    pass
                self._mgr = None
            self._state = "connecting"
            self._apple_id_masked = masked
            self._devices = []
            self._error = None
            self._invalid_credentials = False
            self._retry_at = None
            self._message = f"Connecting to Apple iCloud for {masked}..."

        if events is not None:
            events.publish("icloud_auth_started", {"message": self._message})

        def _worker() -> None:
            mgr = (
                manager_factory(clean_id)
                if manager_factory is not None
                else ICloudPhotosManager(apple_id=clean_id)
            )
            try:
                result = mgr.begin_auth(password=clean_pw)
                store_apple_credentials(clean_id, clean_pw)
                step = result.get("state")
                if step == "needs_2fa":
                    with self._lock:
                        self._mgr = mgr
                        self._state = "needs_2fa"
                        self._error = None
                        self._message = "Enter the 6-digit verification code sent to your Apple devices."
                    if events is not None:
                        events.publish("icloud_auth_needs_2fa", {"message": self._message})
                    return

                if step == "needs_2sa":
                    devices = list(result.get("devices") or [])
                    with self._lock:
                        self._mgr = mgr
                        self._state = "needs_2sa"
                        self._devices = devices
                        self._error = None
                        self._message = "Choose a trusted Apple device to receive your 2SA code."
                    if events is not None:
                        events.publish(
                            "icloud_auth_needs_2sa",
                            {"devices": devices, "message": self._message},
                        )
                    return

                mgr.close()
                with self._lock:
                    self._mgr = None
                    self._state = "completed"
                    self._error = None
                    self._message = "Apple iCloud Photos connected and trusted."
                if on_success is not None:
                    on_success()
                if events is not None:
                    events.publish("icloud_auth_completed", {"message": self._message}, level="success")
            except ICloudAuthError as exc:
                mgr.close()
                raw_msg = str(exc).lower()
                throttled = _is_icloud_throttle(exc)
                invalid_credentials = not throttled and "invalid email/password" in raw_msg
                if throttled:
                    friendly = "Apple is temporarily limiting sign-in attempts."
                elif invalid_credentials:
                    clear_apple_credentials()
                    friendly = "Apple ID or password didn't match."
                else:
                    friendly = sanitize_error(exc, 220) or "Apple iCloud authentication failed."
                with self._lock:
                    self._mgr = None
                    self._state = "failed"
                    self._error = friendly
                    self._invalid_credentials = invalid_credentials
                    self._retry_at = time.time() + ICLOUD_RETRY_SECONDS if throttled else None
                    self._message = friendly
                if events is not None:
                    events.publish("icloud_auth_failed", {"message": friendly}, level="error")
            except Exception as exc:
                mgr.close()
                friendly = sanitize_error(exc, 220) or "Apple iCloud authentication failed."
                with self._lock:
                    self._mgr = None
                    self._state = "failed"
                    self._error = friendly
                    self._message = friendly
                if events is not None:
                    events.publish("icloud_auth_failed", {"message": friendly}, level="error")

        threading.Thread(target=_worker, name="dayvault-icloud-auth", daemon=True).start()
        return self.snapshot()

    def submit_2fa(
        self,
        events: Any,
        code: str,
        *,
        on_success: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        clean_code = "".join(str(code or "").split())
        if not clean_code:
            raise ValueError("Enter the 6-digit Apple verification code.")

        with self._lock:
            mgr = self._mgr
            if mgr is None or self._state != "needs_2fa":
                raise RuntimeError("No iCloud session is waiting for a 2FA code.")

        try:
            mgr.submit_2fa_code(clean_code)
            mgr.close()
            with self._lock:
                self._mgr = None
                self._state = "completed"
                self._error = None
                self._message = "Apple 2FA verified. iCloud Photos session is trusted."
            if on_success is not None:
                on_success()
            if events is not None:
                events.publish("icloud_auth_completed", {"message": self._message}, level="success")
        except ICloudAuthError as exc:
            friendly = sanitize_text(exc, 200) or "Apple 2FA code was rejected."
            with self._lock:
                self._error = friendly
                self._message = friendly
        return self.snapshot()

    def send_2sa(self, device_index: int) -> Dict[str, Any]:
        with self._lock:
            mgr = self._mgr
            if mgr is None or self._state != "needs_2sa":
                raise RuntimeError("No iCloud session is waiting for 2SA device selection.")
        mgr.send_2sa_code(int(device_index))
        with self._lock:
            self._error = None
            self._message = "Verification code sent. Enter the code below."
        return self.snapshot()

    def submit_2sa(
        self,
        events: Any,
        device_index: int,
        code: str,
        *,
        on_success: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        clean_code = "".join(str(code or "").split())
        if not clean_code:
            raise ValueError("Enter the Apple 2SA verification code.")

        with self._lock:
            mgr = self._mgr
            if mgr is None or self._state != "needs_2sa":
                raise RuntimeError("No iCloud session is waiting for a 2SA code.")

        try:
            mgr.submit_2sa_code(int(device_index), clean_code)
            mgr.close()
            with self._lock:
                self._mgr = None
                self._state = "completed"
                self._error = None
                self._message = "Apple 2SA verified. iCloud Photos session is trusted."
            if on_success is not None:
                on_success()
            if events is not None:
                events.publish("icloud_auth_completed", {"message": self._message}, level="success")
        except ICloudAuthError as exc:
            friendly = sanitize_text(exc, 200) or "Apple 2SA code was rejected."
            with self._lock:
                self._error = friendly
                self._message = friendly
        return self.snapshot()

    def cancel(self) -> Dict[str, Any]:
        with self._lock:
            mgr = self._mgr
            self._mgr = None
            self._state = "idle"
            self._devices = []
            self._error = None
            self._invalid_credentials = False
            self._message = ""
        if mgr is not None:
            try:
                mgr.close()
            except Exception:
                pass
        return self.snapshot()
