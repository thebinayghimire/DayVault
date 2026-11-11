"""
dayvault.cli
~~~~~~~~~~~~
Command line interface for DayVault Telegram secure configuration.
"""

import argparse
import asyncio
import sys

from dayvault.auth import run_setup_and_auth, verify_connection
from dayvault.keychain import (
    get_stored_api_id,
    get_stored_api_hash,
    mask_secret,
    prompt_credentials_privately,
    clear_credentials,
)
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

    # set-credentials
    parser_set = subparsers.add_parser("set-credentials", help="Privately enter or update credentials in macOS Keychain")
    parser_set.set_defaults(func=cmd_set_credentials)

    # status
    parser_status = subparsers.add_parser("status", help="Display security and credential status (masked)")
    parser_status.set_defaults(func=cmd_status)

    # clear-credentials
    parser_clear = subparsers.add_parser("clear-credentials", help="Remove credentials from macOS Keychain")
    parser_clear.set_defaults(func=cmd_clear_credentials)

    args = parser.parse_args()
    if not args.command:
        # Default to auth if no command specified
        parser.print_help()
        sys.exit(0)

    args.func(args)


if __name__ == "__main__":
    main()
