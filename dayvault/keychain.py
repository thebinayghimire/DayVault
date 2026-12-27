"""
dayvault.keychain
~~~~~~~~~~~~~~~~~
Secure credential management for DayVault using macOS Keychain via the
system keyring service.

Credentials stored:
- telegram_api_id: Telegram API ID (integer)
- telegram_api_hash: Telegram API Hash (hex string)
- telegram_phone: Optional phone number for non-interactive convenience
"""

import getpass
import logging
import os
import re
import sys
from typing import Optional, Tuple
import keyring

logger = logging.getLogger(__name__)

# Service name in macOS Keychain
KEYCHAIN_SERVICE = "DayVault"

ACCOUNT_API_ID = "telegram_api_id"
ACCOUNT_API_HASH = "telegram_api_hash"
ACCOUNT_PHONE = "telegram_phone"
ACCOUNT_APPLE_ID = "apple_id"
ACCOUNT_APPLE_PASSWORD = "apple_password"

# Bundled open-source DayVault Telegram client credentials for zero-setup QR login.
# Users can override these anytime with their own keys in macOS Keychain
# (or via DAYVAULT_DEFAULT_API_ID / DAYVAULT_DEFAULT_API_HASH).
DEFAULT_TELEGRAM_API_ID: Optional[int] = 37517146
DEFAULT_TELEGRAM_API_HASH: Optional[str] = "e0c9068e644c5aab1605912d06906ac1"


class KeychainError(Exception):
    """Raised when an operation with the macOS Keychain fails."""
    pass


def mask_secret(secret: Optional[str], show_last: int = 4) -> str:
    """Safely mask a secret for display or diagnostic output without leaking it."""
    if not secret:
        return "[NOT CONFIGURED]"
    secret_str = str(secret).strip()
    if len(secret_str) <= show_last:
        return "*" * len(secret_str)
    return ("*" * (len(secret_str) - show_last)) + secret_str[-show_last:]


def get_stored_api_id() -> Optional[int]:
    """Retrieve the Telegram API ID from macOS Keychain."""
    try:
        val = keyring.get_password(KEYCHAIN_SERVICE, ACCOUNT_API_ID)
        if val is not None and str(val).strip().isdigit():
            return int(str(val).strip())
        return None
    except Exception as e:
        logger.debug("Failed to retrieve API ID from Keychain: %s", type(e).__name__)
        return None


def get_stored_api_hash() -> Optional[str]:
    """Retrieve the Telegram API Hash from macOS Keychain."""
    try:
        val = keyring.get_password(KEYCHAIN_SERVICE, ACCOUNT_API_HASH)
        if val is not None and str(val).strip():
            return str(val).strip()
        return None
    except Exception as e:
        logger.debug("Failed to retrieve API Hash from Keychain: %s", type(e).__name__)
        return None


def get_stored_phone() -> Optional[str]:
    """Retrieve the optional Telegram phone number from macOS Keychain."""
    try:
        val = keyring.get_password(KEYCHAIN_SERVICE, ACCOUNT_PHONE)
        if val is not None and str(val).strip():
            return str(val).strip()
        return None
    except Exception as e:
        logger.debug("Failed to retrieve phone from Keychain: %s", type(e).__name__)
        return None


def store_credentials(
    api_id: int | str,
    api_hash: str,
    phone: Optional[str] = None
) -> None:
    """
    Store Telegram API credentials securely into macOS Keychain.
    Credentials are never written to disk or source code.
    """
    api_id_str = str(api_id).strip()
    if not api_id_str.isdigit() or int(api_id_str) <= 0:
        raise ValueError("API ID must be a positive integer.")

    api_hash_clean = str(api_hash).strip()
    if len(api_hash_clean) < 16:
        raise ValueError("API Hash is unexpectedly short (expected 32-character hex string).")

    try:
        keyring.set_password(KEYCHAIN_SERVICE, ACCOUNT_API_ID, api_id_str)
        keyring.set_password(KEYCHAIN_SERVICE, ACCOUNT_API_HASH, api_hash_clean)
        if phone:
            phone_clean = str(phone).strip()
            keyring.set_password(KEYCHAIN_SERVICE, ACCOUNT_PHONE, phone_clean)
    except Exception as e:
        raise KeychainError(f"Failed to store credentials in macOS Keychain: {e}") from e


def clear_credentials(include_phone: bool = True) -> None:
    """Remove DayVault Telegram credentials from macOS Keychain."""
    for account in [ACCOUNT_API_ID, ACCOUNT_API_HASH]:
        try:
            keyring.delete_password(KEYCHAIN_SERVICE, account)
        except Exception:
            pass
    if include_phone:
        try:
            keyring.delete_password(KEYCHAIN_SERVICE, ACCOUNT_PHONE)
        except Exception:
            pass


def prompt_credentials_privately() -> Tuple[int, str]:
    """
    Prompt the user to enter Telegram API credentials securely without echoing.
    Using getpass ensures keystrokes are hidden and not logged to the terminal buffer.
    """
    print("\n--- DayVault Secure Telegram Credential Setup ---", file=sys.stderr)
    print("Credentials will be securely saved into macOS Keychain.", file=sys.stderr)
    print("Inputs are hidden (keystrokes will not be echoed).\n", file=sys.stderr)

    while True:
        try:
            raw_id = getpass.getpass("Enter Telegram API ID: ").strip()
            if not raw_id:
                print("API ID cannot be empty. Please try again.", file=sys.stderr)
                continue
            if not raw_id.isdigit() or int(raw_id) <= 0:
                print("Invalid API ID: must be a positive integer. Please try again.", file=sys.stderr)
                continue
            api_id = int(raw_id)
            break
        except (KeyboardInterrupt, EOFError):
            print("\nSetup aborted by user.", file=sys.stderr)
            raise SystemExit(1)

    while True:
        try:
            raw_hash = getpass.getpass("Enter Telegram API Hash: ").strip()
            if not raw_hash:
                print("API Hash cannot be empty. Please try again.", file=sys.stderr)
                continue
            if len(raw_hash) < 16:
                print("API Hash is too short (expected 32-character hex string). Please try again.", file=sys.stderr)
                continue
            api_hash = raw_hash
            break
        except (KeyboardInterrupt, EOFError):
            print("\nSetup aborted by user.", file=sys.stderr)
            raise SystemExit(1)

    # Save to macOS Keychain
    store_credentials(api_id, api_hash)
    print("Credentials successfully saved to macOS Keychain (Service: DayVault).\n", file=sys.stderr)

    return api_id, api_hash


def get_default_telegram_credentials() -> Optional[Tuple[int, str]]:
    """Return optional bundled or environment-configured Telegram app credentials."""
    raw_id = os.environ.get("DAYVAULT_DEFAULT_API_ID")
    raw_hash = os.environ.get("DAYVAULT_DEFAULT_API_HASH")
    if raw_id and raw_hash:
        id_clean = str(raw_id).strip()
        hash_clean = str(raw_hash).strip()
        if id_clean.isdigit() and int(id_clean) > 0 and len(hash_clean) >= 16:
            return int(id_clean), hash_clean
    if (
        DEFAULT_TELEGRAM_API_ID is not None
        and DEFAULT_TELEGRAM_API_HASH
        and int(DEFAULT_TELEGRAM_API_ID) > 0
        and len(str(DEFAULT_TELEGRAM_API_HASH).strip()) >= 16
    ):
        return int(DEFAULT_TELEGRAM_API_ID), str(DEFAULT_TELEGRAM_API_HASH).strip()
    return None


def parse_telegram_credentials_blob(raw_text: str) -> Tuple[Optional[int], Optional[str]]:
    """Extract Telegram (api_id, api_hash) from a pasted snippet from my.telegram.org."""
    text = str(raw_text or "").strip()
    if not text:
        return None, None

    api_hash: Optional[str] = None
    hash_match = re.search(r"\b([a-fA-F0-9]{32})\b", text)
    if hash_match:
        api_hash = hash_match.group(1).lower()

    api_id: Optional[int] = None
    # Prefer numbers labeled as api_id or standalone 5-12 digit integers not inside the hex hash.
    labeled_id = re.search(r"(?:api[_\s-]*id|app\s+api_id)\s*[:=]\s*(\d{5,12})\b", text, re.IGNORECASE)
    if labeled_id:
        api_id = int(labeled_id.group(1))
    else:
        stripped = re.sub(r"\b[a-fA-F0-9]{32}\b", " ", text)
        for token in re.findall(r"\b(\d{5,12})\b", stripped):
            val = int(token)
            if val > 0:
                api_id = val
                break

    return api_id, api_hash


def get_telegram_credentials(prompt_if_missing: bool = True) -> Tuple[int, str]:
    """
    Retrieve Telegram credentials from macOS Keychain.
    If not configured and prompt_if_missing is True, securely prompts the user.
    """
    api_id = get_stored_api_id()
    api_hash = get_stored_api_hash()

    if api_id is not None and api_hash is not None:
        return api_id, api_hash

    if not prompt_if_missing:
        raise KeychainError(
            "Telegram credentials not found in macOS Keychain. "
            "Please configure them first."
        )

    return prompt_credentials_privately()


def get_stored_apple_id() -> Optional[str]:
    """Retrieve the Apple ID (email) from macOS Keychain."""
    try:
        val = keyring.get_password(KEYCHAIN_SERVICE, ACCOUNT_APPLE_ID)
        if val is not None and str(val).strip():
            return str(val).strip()
        return None
    except Exception as e:
        logger.debug("Failed to retrieve Apple ID from Keychain: %s", type(e).__name__)
        return None


def get_stored_apple_password() -> Optional[str]:
    """Retrieve the Apple ID password from macOS Keychain."""
    try:
        val = keyring.get_password(KEYCHAIN_SERVICE, ACCOUNT_APPLE_PASSWORD)
        if val is not None and str(val).strip():
            return str(val).strip()
        return None
    except Exception as e:
        logger.debug("Failed to retrieve Apple password from Keychain: %s", type(e).__name__)
        return None


def store_apple_credentials(apple_id: str, password: str) -> None:
    """Store Apple ID credentials in macOS Keychain under service 'DayVault'."""
    apple_id_clean = str(apple_id).strip()
    pwd_clean = str(password).strip()

    if not apple_id_clean:
        raise ValueError("apple_id cannot be empty.")
    if not pwd_clean:
        raise ValueError("password cannot be empty.")

    try:
        keyring.set_password(KEYCHAIN_SERVICE, ACCOUNT_APPLE_ID, apple_id_clean)
        keyring.set_password(KEYCHAIN_SERVICE, ACCOUNT_APPLE_PASSWORD, pwd_clean)
    except Exception as e:
        raise KeychainError(f"Failed to store Apple credentials in macOS Keychain: {e}") from e


def clear_apple_credentials() -> None:
    """Clear Apple ID credentials from macOS Keychain."""
    for account in (ACCOUNT_APPLE_ID, ACCOUNT_APPLE_PASSWORD):
        try:
            keyring.delete_password(KEYCHAIN_SERVICE, account)
        except Exception:
            pass


def prompt_apple_credentials_privately(default_apple_id: Optional[str] = None) -> Tuple[str, str]:
    """
    Prompt user interactively for Apple ID and password without echoing secrets.
    """
    print("\n--- DayVault: Apple ID Credentials Setup ---", file=sys.stderr)
    print("Credentials will be securely stored in macOS Keychain under service 'DayVault'.\n", file=sys.stderr)

    while True:
        try:
            prompt_str = f"Enter Apple ID (email) [{default_apple_id}]: " if default_apple_id else "Enter Apple ID (email): "
            raw_id = input(prompt_str).strip()
            if not raw_id and default_apple_id:
                raw_id = default_apple_id
            if not raw_id or "@" not in raw_id:
                print("Valid email address required. Please try again.", file=sys.stderr)
                continue
            apple_id = raw_id
            break
        except (KeyboardInterrupt, EOFError):
            print("\nSetup aborted by user.", file=sys.stderr)
            raise SystemExit(1)

    while True:
        try:
            raw_pwd = getpass.getpass("Enter Apple ID Password: ").strip()
            if not raw_pwd:
                print("Password cannot be empty. Please try again.", file=sys.stderr)
                continue
            password = raw_pwd
            break
        except (KeyboardInterrupt, EOFError):
            print("\nSetup aborted by user.", file=sys.stderr)
            raise SystemExit(1)

    store_apple_credentials(apple_id, password)
    print("Apple ID credentials successfully saved to macOS Keychain (Service: DayVault).\n", file=sys.stderr)
    return apple_id, password


def get_apple_credentials(prompt_if_missing: bool = True, default_apple_id: Optional[str] = None) -> Tuple[str, str]:
    """
    Retrieve Apple ID credentials from macOS Keychain.
    If missing and prompt_if_missing is True, securely prompts user.
    """
    apple_id = get_stored_apple_id()
    password = get_stored_apple_password()

    if apple_id and password:
        return apple_id, password

    if not prompt_if_missing:
        raise KeychainError("Apple ID credentials not found in macOS Keychain.")

    return prompt_apple_credentials_privately(default_apple_id=default_apple_id)

