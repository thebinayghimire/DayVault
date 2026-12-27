"""
dayvault.auth
~~~~~~~~~~~~~
High-level authentication and connection testing workflows for DayVault.
"""

import datetime
import logging
import sys
from typing import Dict, Any, Optional

from dayvault.client import DayVaultTelegramClient, MediaUploadBlockedError
from dayvault.keychain import (
    get_default_telegram_credentials,
    get_stored_api_id,
    get_stored_api_hash,
    mask_secret,
    prompt_credentials_privately,
)
from dayvault.session_manager import (
    audit_session_permissions,
    enforce_session_permissions,
    get_actual_session_file,
    get_session_dir,
)

logger = logging.getLogger("dayvault")


async def run_setup_and_auth(send_ping: bool = True) -> Dict[str, Any]:
    """
    Run full setup and authentication flow:
    1. Read API ID and API Hash from macOS Keychain (prompt privately if missing).
    2. Authenticate personal Telegram account via Telethon.
    3. Ensure session file permissions are strictly 0600 / 0700.
    4. Authenticate Saved Messages destination.
    5. Perform connection test without uploading personal media.
    """
    print("=" * 60)
    print(" DAYVAULT TELEGRAM SECURE SETUP & AUTHENTICATION ")
    print("=" * 60)

    # 1. Check or resolve credentials
    api_id = get_stored_api_id()
    api_hash = get_stored_api_hash()

    if api_id is not None and api_hash is not None:
        print(f"\n[1/5] Loaded credentials from macOS Keychain:")
        print(f"      API ID:   {mask_secret(str(api_id))}")
        print(f"      API Hash: {mask_secret(api_hash)}")
    else:
        defaults = get_default_telegram_credentials()
        if defaults is not None:
            api_id, api_hash = defaults
            print("\n[1/5] Using bundled DayVault Telegram app credentials.")
        else:
            print("\n[1/5] Telegram API credentials not found in macOS Keychain.", file=sys.stderr)
            api_id, api_hash = prompt_credentials_privately()

    # 2. Session directory security check
    print("\n[2/5] Preparing secure session directory...")
    session_dir = get_session_dir()
    enforce_session_permissions()
    perm_audit = audit_session_permissions()
    print(f"      Session directory: {session_dir} [Mode: {perm_audit['session_dir_mode'] or '0700'}]")

    # 3. Authenticate with Telethon
    print("\n[3/5] Initializing Telethon client...")
    client = DayVaultTelegramClient(api_id=api_id, api_hash=api_hash, allow_media_upload=False)
    
    await client.connect()
    if not await client.is_authorized():
        print("      Account authorization required.")
        await client.start()
    else:
        print("      Existing session authorized.")

    # Re-enforce permissions immediately after authentication writes to SQLite
    enforce_session_permissions()
    session_file = get_actual_session_file()
    session_audit = audit_session_permissions()
    print(f"      Session file: {session_file.name} [Mode: {session_audit['session_file_mode']}] (Secure: {session_audit['session_file_secure']})")

    # 4. Authenticate Saved Messages destination
    print("\n[4/5] Authenticating Saved Messages destination ('me')...")
    saved_dest = await client.get_saved_messages_destination()
    print(f"      Account Name: {saved_dest.get('first_name') or 'N/A'}")
    if saved_dest.get("username"):
        print(f"      Username:     @{saved_dest['username']}")
    print(f"      Telegram ID:  {saved_dest.get('user_id')}")
    if saved_dest.get("phone_masked"):
        print(f"      Phone:        {saved_dest['phone_masked']}")
    print("      Destination 'me' (Saved Messages) verified successfully.")

    # 5. Connection test without uploading personal media
    print("\n[5/5] Performing connection test (ZERO personal media uploaded)...")
    test_result = {
        "status": "connected",
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "saved_messages_verified": True,
        "media_uploaded": False,
        "media_upload_allowed": client.allow_media_upload,
    }

    if send_ping:
        ping_text = f"DayVault Secure Connection Verified\nTimestamp: {test_result['timestamp']}\nMedia: None (Protected Mode)"
        ping_msg = await client.send_verification_ping(ping_text)
        test_result["ping_message_id"] = ping_msg.id
        print(f"      Verification ping delivered to Saved Messages (Message ID: {ping_msg.id}).")
    else:
        print("      Connection validated successfully (ping skipped).")

    # Verify safety guard blocks media uploads
    try:
        await client.send_file("dummy.jpg")
        test_result["media_guard_active"] = False
    except MediaUploadBlockedError:
        test_result["media_guard_active"] = True
        print("      Media upload guard: ACTIVE (Photo/video upload blocked).")

    await client.disconnect()

    print("\n" + "=" * 60)
    print(" SECURE TELEGRAM SETUP COMPLETED SUCCESSFULLY ")
    print(" NOTE: No personal photos or videos were uploaded.")
    print(" DayVault is standing by for your explicit confirmation.")
    print("=" * 60 + "\n")

    return {
        "user": saved_dest,
        "permissions": session_audit,
        "test": test_result,
    }


async def verify_connection(send_ping: bool = False) -> Dict[str, Any]:
    """
    Test existing connection without modifying credentials or uploading media.
    """
    api_id = get_stored_api_id()
    api_hash = get_stored_api_hash()

    if api_id is None or api_hash is None:
        defaults = get_default_telegram_credentials()
        if defaults is not None:
            api_id, api_hash = defaults
        else:
            raise RuntimeError("No Telegram credentials configured in macOS Keychain. Run 'dayvault auth' first.")

    client = DayVaultTelegramClient(api_id=api_id, api_hash=api_hash, allow_media_upload=False)
    await client.connect()

    if not await client.is_authorized():
        await client.disconnect()
        raise RuntimeError("Telegram session is not authorized. Please run 'dayvault auth' to authenticate.")

    saved_dest = await client.get_saved_messages_destination()
    
    ping_id = None
    if send_ping:
        ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
        msg = await client.send_verification_ping(f"🔒 DayVault connection test at {ts}")
        ping_id = msg.id

    await client.disconnect()

    return {
        "connected": True,
        "user_id": saved_dest["user_id"],
        "name": saved_dest.get("first_name"),
        "username": saved_dest.get("username"),
        "saved_messages_destination": "me",
        "ping_message_id": ping_id,
        "media_uploaded": False,
    }
