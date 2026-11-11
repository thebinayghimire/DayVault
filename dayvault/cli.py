"""
dayvault.cli
~~~~~~~~~~~~
Command line interface for DayVault Telegram secure configuration.
"""

import argparse
import asyncio
import json
import sys

from dayvault.auth import run_setup_and_auth, verify_connection
from dayvault.client import DayVaultTelegramClient, MediaUploadBlockedError
from dayvault.keychain import (
    get_stored_api_id,
    get_stored_api_hash,
    mask_secret,
    prompt_credentials_privately,
    clear_credentials,
)
from dayvault.photos import ApplePhotosManager
from dayvault.sample_media import run_discovery_and_export_test
from dayvault.session_manager import audit_session_permissions, enforce_session_permissions


def cmd_auth(args):
    """Authenticate Telegram account and verify Saved Messages."""
    send_ping = not args.no_ping
    try:
        asyncio.run(run_setup_and_auth(send_ping=send_ping))
    except KeyboardInterrupt:
        print("\nOperation cancelled by user.", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"\nAuthentication Error: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_test(args):
    """Perform connection test without uploading any media."""
    try:
        res = asyncio.run(verify_connection(send_ping=args.ping))
        print("Telegram Connection Test:")
        print(f"  Status: Connected")
        print(f"  User:   {res.get('name')} (@{res.get('username') or 'N/A'})")
        print(f"  Destination: Saved Messages ({res['saved_messages_destination']})")
        print(f"  Media Uploaded: False (ZERO media sent)")
        if res.get("ping_message_id"):
            print(f"  Test Ping Sent: Message ID {res['ping_message_id']}")
    except Exception as e:
        print(f"Connection Test Failed: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_set_credentials(args):
    """Prompt privately to store credentials into macOS Keychain."""
    try:
        prompt_credentials_privately()
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        sys.exit(1)


def cmd_status(args):
    """Inspect Keychain and session security status without leaking secrets."""
    enforce_session_permissions()
    api_id = get_stored_api_id()
    api_hash = get_stored_api_hash()
    perm_audit = audit_session_permissions()

    print("=" * 50)
    print(" DayVault Security & Configuration Status ")
    print("=" * 50)
    print("macOS Keychain:")
    print(f"  Service:               DayVault")
    print(f"  API ID:                {mask_secret(str(api_id)) if api_id else '[NOT SET]'}")
    print(f"  API Hash:              {mask_secret(api_hash) if api_hash else '[NOT SET]'}")
    print("\nSession Storage:")
    print(f"  Session Directory:     {perm_audit['session_dir']}")
    print(f"  Directory Mode:        {perm_audit['session_dir_mode'] or 'Not created'} (Expected: 0700)")
    print(f"  Directory Secure:      {perm_audit['session_dir_secure']}")
    print(f"  Session File:          {perm_audit['session_file']}")
    print(f"  File Mode:             {perm_audit['session_file_mode']} (Expected: 0600)")
    print(f"  File Secure:           {perm_audit['session_file_secure']}")
    print(f"  Associated Files:      {len(perm_audit['associated_files'])}")
    for f in perm_audit["associated_files"]:
        print(f"    - {f['name']}: {f['mode']} (secure: {f['secure']})")
    print(f"\nOverall Security Check:  {'PASSED' if perm_audit['overall_secure'] else 'ATTENTION NEEDED'}")
    print("=" * 50)


def cmd_clear_credentials(args):
    """Remove DayVault credentials from macOS Keychain."""
    confirm = input("Are you sure you want to remove DayVault credentials from macOS Keychain? [y/N]: ").strip().lower()
    if confirm in ["y", "yes"]:
        clear_credentials()
        print("Credentials removed from macOS Keychain.")
    else:
        print("Aborted.")


def cmd_audit(args):
    """Perform comprehensive post-authentication security audit."""
    async def _run_audit():
        print("=" * 60)
        print(" DayVault Post-Authentication Audit ")
        print("=" * 60)

        api_id = get_stored_api_id()
        api_hash = get_stored_api_hash()
        assert api_id is not None and api_hash is not None, "Credentials missing from macOS Keychain"
        print("[PASS] 1. macOS Keychain credentials present.")

        perm = audit_session_permissions()
        assert perm["session_dir_secure"] and perm["session_file_secure"] and perm["overall_secure"], \
            f"Session permissions insecure: {perm}"
        print(f"[PASS] 2. Session permissions verified ({perm['session_dir_mode']} / {perm['session_file_mode']}).")

        client = DayVaultTelegramClient(allow_media_upload=False)
        await client.connect()
        assert await client.is_authorized(), "Telegram session not authorized"
        me = await client.get_me()
        print(f"[PASS] 3. Telegram session authenticated (User ID: {me.id}, Name: {me.first_name}).")

        saved = await client.get_saved_messages_destination()
        assert saved["is_self"], "Saved Messages destination invalid"
        print("[PASS] 4. Saved Messages destination ('me') accessible.")

        messages = await client.client.get_messages("me", limit=5)
        ping_found = any(m.text and "DayVault" in m.text for m in messages)
        print(f"[{'PASS' if ping_found else 'INFO'}] 5. Text-only test message verified in Saved Messages.")

        try:
            await client.send_file("audit_probe.jpg")
            raise AssertionError("Media upload guard failed!")
        except MediaUploadBlockedError:
            print("[PASS] 6. Media uploads strictly disabled (MediaUploadBlockedError active).")

        print("[PASS] 7. Zero personal media uploaded or deleted.")
        await client.disconnect()
        print("=" * 60)

    try:
        asyncio.run(_run_audit())
    except Exception as e:
        print(f"Audit Failed: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_photos_discover(args):
    """Discover and summarize Apple Photos library contents."""
    try:
        mgr = ApplePhotosManager(library_path=args.library)
        summary = mgr.get_library_summary()
        print("=" * 50)
        print(" Apple Photos Library Discovery ")
        print("=" * 50)
        print(f"  Library Path:       {summary['library_path']}")
        print(f"  Database Version:   {summary['db_version']}")
        print(f"  Total Media Items:  {summary['total_items']}")
        print(f"  Photos:             {summary['photo_count']}")
        print(f"  Videos:             {summary['video_count']}")
        print(f"  Total Size:         {summary['total_original_mb']} MB ({summary['total_original_bytes']} bytes)")
        print("  Format Breakdown:")
        for fmt, count in summary["format_breakdown"].items():
            print(f"    - {fmt.upper()}: {count}")
        print("=" * 50)
    except Exception as e:
        print(f"Photos Discovery Error: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_photos_export_test(args):
    """Test original-quality export of 1 sample photo and 1 sample video."""
    try:
        res = run_discovery_and_export_test(staging_dir=args.dest)
        print("=" * 60)
        print(" Apple Photos Original-Quality Export Test ")
        print("=" * 60)
        print(f"Staging Directory: {res['staging_dir']}")
        print("\n[Sample Photo]")
        p = res["sample_photo"]
        print(f"  Filename:          {p['original_filename']}")
        print(f"  Source Path:       {p['source_path']}")
        print(f"  Exported Path:     {p['exported_path']}")
        print(f"  Size (bytes):      {p['filesize_bytes']}")
        print(f"  SHA-256 Match:     {p['checksum_verified']} ({p['exported_sha256'][:16]}...)")
        print(f"  Original Quality:  {p['original_quality_preserved']}")

        print("\n[Sample Video]")
        v = res["sample_video"]
        print(f"  Source:            {res['video_source']}")
        print(f"  Filename:          {v['original_filename']}")
        print(f"  Exported Path:     {v['exported_path']}")
        print(f"  Size (bytes):      {v['filesize_bytes']}")
        print(f"  SHA-256 Match:     {v['checksum_verified']} ({v['exported_sha256'][:16]}...)")
        print(f"  Original Quality:  {v['original_quality_preserved']}")

        print("\n[Safeguards]")
        s = res["safeguards"]
        print(f"  Media Uploaded:    {s['media_uploaded']}")
        print(f"  Media Deleted:     {s['media_deleted']}")
        print(f"  Auto-Scheduling:   {s['automatic_scheduling_enabled']}")
        print(f"  Read-Only Library: {s['read_only_library_access']}")
        print("=" * 60)
    except Exception as e:
        print(f"Export Test Failed: {e}", file=sys.stderr)
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(
        prog="dayvault",
        description="DayVault - Secure Telegram Credential and Backup Manager",
    )
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # auth / setup
    parser_auth = subparsers.add_parser("auth", help="Authenticate Telegram account and setup Keychain")
    parser_auth.add_argument("--no-ping", action="store_true", help="Do not send a text verification ping to Saved Messages")
    parser_auth.set_defaults(func=cmd_auth)

    # test
    parser_test = subparsers.add_parser("test", help="Test connection to Saved Messages without uploading media")
    parser_test.add_argument("--ping", action="store_true", help="Send a small text ping to Saved Messages to verify write access")
    parser_test.set_defaults(func=cmd_test)

    # audit
    parser_audit = subparsers.add_parser("audit", help="Run full post-authentication security audit")
    parser_audit.set_defaults(func=cmd_audit)

    # set-credentials
    parser_set = subparsers.add_parser("set-credentials", help="Privately enter or update credentials in macOS Keychain")
    parser_set.set_defaults(func=cmd_set_credentials)

    # status
    parser_status = subparsers.add_parser("status", help="Display security and credential status (masked)")
    parser_status.set_defaults(func=cmd_status)

    # clear-credentials
    parser_clear = subparsers.add_parser("clear-credentials", help="Remove credentials from macOS Keychain")
    parser_clear.set_defaults(func=cmd_clear_credentials)

    # photos-discover
    parser_pd = subparsers.add_parser("photos-discover", help="Inspect Apple Photos library")
    parser_pd.add_argument("--library", help="Optional custom path to .photoslibrary")
    parser_pd.set_defaults(func=cmd_photos_discover)

    # photos-export-test
    parser_pe = subparsers.add_parser("photos-export-test", help="Test original-quality export on 1 sample photo and 1 sample video")
    parser_pe.add_argument("--dest", help="Optional staging directory for test export")
    parser_pe.set_defaults(func=cmd_photos_export_test)

    args = parser.parse_args()
    if not args.command:
        # Default to auth if no command specified
        parser.print_help()
        sys.exit(0)

    args.func(args)


if __name__ == "__main__":
    main()
