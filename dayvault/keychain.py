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
