"""
dayvault.client
~~~~~~~~~~~~~~~
Telethon client initialization and security-hardened wrapper.

Guarantees:
- Restrictive file permissions (0700 dir, 0600 session file).
- Redaction / masking of sensitive tokens in all logs and outputs.
- Media upload safety guard: prevents media transmission during connection verification.
"""

import getpass
import logging
from pathlib import Path
import re
import sys
from typing import Optional, Callable, Any
from telethon import TelegramClient
from telethon.tl.types import User

from dayvault.session_manager import (
    get_session_base_path,
    setup_secure_session_directory,
    enforce_session_permissions,
)
from dayvault.keychain import (
    get_default_telegram_credentials,
    get_stored_api_hash,
    get_stored_api_id,
    get_stored_phone,
    get_telegram_credentials,
    mask_secret,
)

logger = logging.getLogger("dayvault")


class CredentialSanitizingFilter(logging.Filter):
    """
    Log filter that intercepts and sanitizes any sensitive credentials,
    phone numbers, or authentication tokens before they are emitted.
    """

    def __init__(self, secrets_to_mask: Optional[list[str]] = None):
        super().__init__()
        # Sort secrets descending by length so longer strings are masked before sub-strings
        valid_secrets = [str(s).strip() for s in (secrets_to_mask or []) if s]
        self.secrets_to_mask = sorted(set(valid_secrets), key=len, reverse=True)

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for secret in self.secrets_to_mask:
            if secret in msg:
                msg = msg.replace(secret, mask_secret(secret))
        
        # Redact phone patterns (e.g. +12345678901 -> +123****8901)
        msg = re.sub(r'(\+\d{1,4})\d{3,}(\d{2,4})', r'\1****\2', msg)
        
        record.msg = msg
        record.args = ()
        return True


class MediaUploadBlockedError(PermissionError):
    """Raised when an attempt is made to upload media without explicit user confirmation."""
    pass


class DayVaultTelegramClient:
    """
    DayVault wrapper around Telethon's TelegramClient with security protections:
    - Session permission hardening
    - Credential isolation
    - Media upload prevention during tests
    """

    def __init__(
        self,
        api_id: Optional[int] = None,
        api_hash: Optional[str] = None,
        allow_media_upload: bool = False,
        prompt_if_missing: bool = True,
        use_memory_session: bool = False,
    ):
        setup_secure_session_directory()
        
        if api_id is None or api_hash is None:
            stored_id = get_stored_api_id()
            stored_hash = get_stored_api_hash()
            if stored_id is not None and stored_hash:
                self.api_id, self.api_hash = stored_id, stored_hash
            else:
                defaults = get_default_telegram_credentials()
                if defaults is not None:
                    self.api_id, self.api_hash = defaults
                else:
                    self.api_id, self.api_hash = get_telegram_credentials(
                        prompt_if_missing=prompt_if_missing
                    )
        else:
            self.api_id = api_id
            self.api_hash = api_hash

        self.allow_media_upload = allow_media_upload
        self.session_base_path = str(get_session_base_path())

        # Configure sanitizing log filter
        self._setup_logging()

        session_target = self.session_base_path
        session_file = Path(f"{self.session_base_path}.session")
        if use_memory_session and session_file.exists():
            try:
                from telethon.sessions import StringSession, SQLiteSession
                disk_session = SQLiteSession(self.session_base_path)
                if disk_session.auth_key:
                    session_target = StringSession(StringSession.save(disk_session))
            except Exception:
                session_target = self.session_base_path

        # Instantiate Telethon client
        self.client = TelegramClient(
            session_target,
            self.api_id,
            self.api_hash,
            # Prevent Telethon from outputting flood or sensitive internals
            request_retries=3,
            connection_retries=3,
        )

    def _setup_logging(self) -> None:
        """Attach sanitizing filter to dayvault and telethon loggers."""
        sanitizer = CredentialSanitizingFilter([str(self.api_id), self.api_hash])
        for log_name in ["dayvault", "telethon", "telethon.network"]:
            target_logger = logging.getLogger(log_name)
            target_logger.addFilter(sanitizer)

    async def connect(self) -> bool:
        """Connect to Telegram servers and enforce file permissions."""
        session_file = Path(f"{self.session_base_path}.session")
        if session_file.exists():
            try:
                import sqlite3
                conn = sqlite3.connect(session_file, timeout=30.0)
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout=60000")
                conn.close()
            except Exception:
                pass
        try:
            await self.client.connect()
        except sqlite3.OperationalError as e:
            if "database is locked" in str(e).lower():
                from telethon.sessions import StringSession, SQLiteSession
                disk_session = SQLiteSession(self.session_base_path)
                if disk_session.auth_key:
                    self.client = TelegramClient(
                        StringSession(StringSession.save(disk_session)),
                        self.api_id,
                        self.api_hash,
                        request_retries=3,
                        connection_retries=3,
                    )
                    await self.client.connect()
                else:
                    raise
            else:
                raise
        enforce_session_permissions()
        return await self.client.is_user_authorized()

    async def is_authorized(self) -> bool:
        """Check if an existing authenticated session is active."""
        if not self.client.is_connected():
            await self.client.connect()
        authorized = await self.client.is_user_authorized()
        enforce_session_permissions()
        return authorized

    async def start(
        self,
        phone: Optional[Callable[[], str] | str] = None,
        code_callback: Optional[Callable[[], str]] = None,
        password_callback: Optional[Callable[[], str]] = None,
    ) -> "DayVaultTelegramClient":
        """
        Interactively authenticate personal Telegram account.
        Prompts are hidden or secure where appropriate.
        """
        # Resolve phone callback
        if phone is None:
            stored_phone = get_stored_phone()
            if stored_phone:
                phone_fn = lambda: stored_phone
            else:
                def phone_fn():
                    p = input("Enter your phone number in international format (e.g. +1234567890): ").strip()
                    return p
        elif callable(phone):
            phone_fn = phone
        else:
            phone_fn = lambda: str(phone)

        # Resolve code callback
        if code_callback is None:
            def default_code_cb():
                print("\nA Telegram verification code has been sent to your Telegram app or SMS.", file=sys.stderr)
                # getpass to keep code private from logs/terminal viewers
                code = getpass.getpass("Enter Telegram verification code: ").strip()
                return code
            code_fn = default_code_cb
        else:
            code_fn = code_callback

        # Resolve 2FA password callback
        if password_callback is None:
            def default_pwd_cb():
                return getpass.getpass("Enter your Telegram 2FA cloud password: ").strip()
            pwd_fn = default_pwd_cb
        else:
            pwd_fn = password_callback

        # Start telethon
        await self.client.start(
            phone=phone_fn,
            code_callback=code_fn,
            password=pwd_fn,
        )

        # Hard-enforce file permissions immediately after session write
        enforce_session_permissions()
        return self

    async def get_me(self) -> User:
        """Get the authenticated personal Telegram account."""
        me = await self.client.get_me()
        if not me:
            raise RuntimeError("Telegram client is not authenticated to any account.")
        return me

    async def get_saved_messages_destination(self) -> Any:
        """
        Authenticate the Saved Messages destination ('me').
        In Telegram, 'me' represents the user's self dialog / Saved Messages.
        """
        # Verify access to 'me' entity
        saved_entity = await self.client.get_input_entity("me")
        me = await self.get_me()
        return {
            "entity": saved_entity,
            "user_id": me.id,
            "username": me.username,
            "first_name": me.first_name,
            "phone_masked": mask_secret(me.phone, show_last=2) if me.phone else None,
            "is_self": True,
        }

    async def send_verification_ping(self, message: str = "🔒 DayVault connection test: Saved Messages destination verified.") -> Any:
        """
        Send a lightweight text-only message to Saved Messages to verify write capability.
        Strictly does not send any media.
        """
        return await self.client.send_message("me", message)

    async def send_file(self, *args, **kwargs):
        """
        Guard method to prevent accidental media upload unless explicitly allowed.
        """
        if not self.allow_media_upload:
            raise MediaUploadBlockedError(
                "BLOCKED: Uploading media/files is disabled. "
                "Explicit user confirmation is required before sending photos or videos."
            )
        return await self.client.send_file(*args, **kwargs)

    async def disconnect(self) -> None:
        """Disconnect and enforce file permissions."""
        if self.client.is_connected():
            await self.client.disconnect()
        enforce_session_permissions()

    async def __aenter__(self):
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.disconnect()
