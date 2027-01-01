"""
dayvault.setup_wizard
~~~~~~~~~~~~~~~~~~~~~
Guided, idempotent first-time setup wizard for DayVault.

Reuses the existing Keychain, Telegram auth, iCloud auth, security audit,
web dashboard, and LaunchAgent helpers so new users can go from a fresh clone
to a running local backup setup in one command (`dayvault setup`).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import subprocess
import sys
from typing import Callable, Optional

from dayvault.auth import run_setup_and_auth, verify_connection
from dayvault.daemon import DaemonError, install_agent
from dayvault.icloud import ICloudAuthError, ICloudPhotosManager
from dayvault.keychain import clear_apple_credentials, get_stored_apple_id, get_stored_apple_password
from dayvault.session_manager import audit_session_permissions, enforce_session_permissions
from dayvault.settings import SettingsStore
from dayvault.sources.gphotos_source import (
    GooglePhotosAuthError,
    GooglePhotosError,
    GooglePhotosManager,
)
from dayvault.sources.usb_source import UsbPhotosManager


def _ask_yes_no(prompt: str, *, default: bool = True, input_fn: Callable[[str], str] = input) -> bool:
    """Prompt the user for a yes/no choice with a clear default."""
    suffix = " [Y/n]: " if default else " [y/N]: "
    raw = input_fn(f"{prompt}{suffix}").strip().lower()
    if not raw:
        return default
    return raw in {"y", "yes"}


def _open_url(url: str) -> None:
    """Open a local or setup URL in the default macOS browser (best effort)."""
    if sys.platform != "darwin":
        return
    try:
        subprocess.run(["open", url], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def _check_existing_telegram() -> Optional[dict]:
    """Return connection info if Telegram is already configured and authorized."""
    try:
        return asyncio.run(verify_connection(send_ping=False))
    except Exception:
        return None


def _check_existing_icloud() -> bool:
    """Return True if stored iCloud credentials and trusted session work non-interactively."""
    if not get_stored_apple_id() or not get_stored_apple_password():
        return False
    try:
        mgr = ICloudPhotosManager()
        mgr.authenticate(interactive=False)
        return mgr.is_authenticated
    except Exception:
        return False


def _check_existing_gphotos() -> bool:
    """Return True if a saved Google Photos browser profile is authenticated."""
    mgr = GooglePhotosManager()
    try:
        mgr.authenticate(interactive=False)
        return mgr.is_authenticated
    except Exception:
        return False
    finally:
        mgr.close()


def _choose_media_source(*, input_fn: Callable[[str], str] = input) -> str:
    """Prompt the user to pick iCloud Photos, Google Photos, USB Plug-In, or Both."""
    print("\n[Step 0] Choose Photo Source")
    print("  [1] Apple iCloud Photos (existing zero-storage stream)")
    print("  [2] Google Photos (auto-sync new additions; append-only, never deletes)")
    print("  [3] USB Plug-In (direct iPhone/camera USB cable; zero cloud storage)")
    print("  [4] Both iCloud Photos & Google Photos")
    choice = input_fn("Choose an option [1/2/3/4] (default: 1): ").strip() or "1"
    mapping = {"1": "icloud", "2": "gphotos", "3": "usb", "4": "both"}
    return mapping.get(choice, "icloud")


def _setup_telegram(
    *,
    open_browser: bool,
    input_fn: Callable[[str], str] = input,
) -> bool:
    """Ensure Telegram credentials and Saved Messages session are configured."""
    print("\n[Step 1/3] Telegram Saved Messages")
    existing = _check_existing_telegram()
    if existing:
        username = existing.get("username")
        label = f"@{username}" if username else (existing.get("name") or "Authorized")
        print(f"  Already connected as {label} (Saved Messages ready).")
        if not _ask_yes_no("  Re-authenticate Telegram?", default=False, input_fn=input_fn):
            return True

    print("  DayVault uses your own Telegram API keys from https://my.telegram.org")
    print("  (Log in -> 'API development tools' -> copy App api_id and App api_hash).")
    if open_browser and _ask_yes_no(
        "  Open https://my.telegram.org in your browser now?",
        default=False,
        input_fn=input_fn,
    ):
        _open_url("https://my.telegram.org")

    asyncio.run(run_setup_and_auth(send_ping=True))
    return True


def _setup_icloud(*, input_fn: Callable[[str], str] = input) -> bool:
    """Ensure Apple iCloud Photos session is authenticated and trusted."""
    print("\n[Step 2/3] Apple iCloud Photos")
    if _check_existing_icloud():
        print("  Already authenticated with a trusted iCloud session.")
        if not _ask_yes_no("  Re-authenticate iCloud Photos?", default=False, input_fn=input_fn):
            return True

    if not _ask_yes_no("  Connect Apple iCloud Photos now?", default=True, input_fn=input_fn):
        print("  Skipped iCloud setup for now. You can run 'dayvault icloud-auth' later.")
        return False

    mgr = ICloudPhotosManager()
    try:
        mgr.authenticate(interactive=True)
        print("  iCloud authentication and 2FA verified successfully.")
        return True
    except ICloudAuthError as exc:
        err_msg = str(exc)
        if "Invalid email/password" in err_msg:
            clear_apple_credentials()
            print(
                "  Invalid Apple ID or password. Cleared saved credentials so you can retry cleanly.",
                file=sys.stderr,
            )
        elif "503" in err_msg or "-900007" in err_msg:
            print(
                "  Apple temporarily throttled login requests. Wait 2-3 minutes and run 'dayvault icloud-auth'.",
                file=sys.stderr,
            )
        else:
            print(f"  iCloud setup failed: {exc}", file=sys.stderr)
        return False


def _install_playwright_chromium() -> bool:
    """Install Playwright's Chromium browser binary on demand."""
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            check=False,
        )
        return proc.returncode == 0
    except OSError:
        return False


def _setup_gphotos(*, input_fn: Callable[[str], str] = input) -> bool:
    """Ensure Google Photos persistent browser session is authenticated."""
    print("\n[Step 2/3] Google Photos (Append-Only Sync)")
    print("  New photos/videos added to Google Photos are backed up to Telegram.")
    print("  Deleting items in Google Photos will NEVER delete your backups.")
    if _check_existing_gphotos():
        print("  Already connected to Google Photos.")
        if not _ask_yes_no("  Re-authenticate Google Photos?", default=False, input_fn=input_fn):
            return True

    if not _ask_yes_no("  Open local browser window to sign in to Google Photos now?", default=True, input_fn=input_fn):
        print("  Skipped Google Photos setup for now. You can run 'dayvault gphotos-auth' later.")
        return False

    mgr = GooglePhotosManager()
    try:
        mgr.authenticate(interactive=True)
        try:
            store = SettingsStore()
            current = store.get()
            if not current.get("gphotos_include_older", False) and not current.get("gphotos_sync_after"):
                store.update({"gphotos_sync_after": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        except Exception:
            pass
        print("  Google Photos session saved securely in ~/.dayvault/sessions/gphotos/.")
        return True
    except GooglePhotosAuthError as exc:
        print(f"  Google Photos setup failed: {exc}", file=sys.stderr)
        return False
    except GooglePhotosError as exc:
        msg = str(exc)
        if "playwright install chromium" in msg.lower():
            print("  No compatible browser (Chrome/Brave/Chromium) was found locally.")
            if _ask_yes_no("  Download Playwright Chromium now (~150 MB)?", default=True, input_fn=input_fn):
                if _install_playwright_chromium():
                    try:
                        mgr.authenticate(interactive=True)
                        print("  Google Photos session saved securely in ~/.dayvault/sessions/gphotos/.")
                        return True
                    except GooglePhotosError as retry_exc:
                        print(f"  Google Photos setup failed: {retry_exc}", file=sys.stderr)
                        return False
                print(
                    "  Could not install Playwright Chromium automatically. Run: python -m playwright install chromium",
                    file=sys.stderr,
                )
                return False
        print(f"  Google Photos setup failed: {exc}", file=sys.stderr)
        return False
    finally:
        mgr.close()


def run_setup_wizard(
    *,
    port: int = 8080,
    skip_icloud: bool = False,
    open_browser: bool = True,
    input_fn: Callable[[str], str] = input,
    start_web_fn: Optional[Callable[[int, bool], None]] = None,
    media_source: Optional[str] = None,
    choose_source: bool = False,
) -> int:
    """Run the end-to-end guided setup wizard and return an exit status code."""
    print("=" * 60)
    print(" DayVault Guided Setup")
    print("=" * 60)
    print("Everything runs locally on your Mac. Credentials stay local.")

    enforce_session_permissions()

    selected_source = media_source
    if selected_source is None and choose_source:
        try:
            selected_source = _choose_media_source(input_fn=input_fn)
        except KeyboardInterrupt:
            print("\nSetup cancelled.", file=sys.stderr)
            return 1
    effective_source = selected_source or ("gphotos" if skip_icloud else "icloud")
    if effective_source == "usb":
        issue = UsbPhotosManager().setup_issue()
        if issue:
            print(issue, file=sys.stderr)
            return 1
    if selected_source in ("icloud", "gphotos", "usb", "both"):
        try:
            store = SettingsStore()
            patch = {"media_source": selected_source}
            current = store.get()
            if (
                selected_source in ("gphotos", "both")
                and not current.get("gphotos_include_older", False)
                and not current.get("gphotos_sync_after")
            ):
                patch["gphotos_sync_after"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            store.update(patch)
        except Exception:
            pass

    try:
        telegram_ok = _setup_telegram(open_browser=open_browser, input_fn=input_fn)
    except KeyboardInterrupt:
        print("\nSetup cancelled.", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"\nTelegram setup failed: {exc}", file=sys.stderr)
        return 1

    icloud_ok = False
    gphotos_ok = False
    if effective_source == "usb":
        print("\n[Step 2/3] USB Plug-In")
        print("  Connect and unlock your iPhone. DayVault sends photos and videos as Telegram previews.")
    elif skip_icloud or effective_source == "gphotos":
        if skip_icloud:
            print("\n[Step 2/3] Apple iCloud Photos\n  Skipped (--skip-icloud).")
    else:
        try:
            icloud_ok = _setup_icloud(input_fn=input_fn)
        except KeyboardInterrupt:
            print("\nSetup cancelled.", file=sys.stderr)
            return 1

    if effective_source in ("gphotos", "both"):
        try:
            gphotos_ok = _setup_gphotos(input_fn=input_fn)
        except KeyboardInterrupt:
            print("\nSetup cancelled.", file=sys.stderr)
            return 1

    perm_audit = audit_session_permissions()
    print("\n[Step 3/3] Summary & Launch")
    print(f"  Photo Source: {effective_source}")
    print(f"  Telegram:     {'READY' if telegram_ok else 'NEEDS SETUP'}")
    if effective_source in ("icloud", "both"):
        print(f"  iCloud:       {'READY' if icloud_ok else 'SKIPPED / PENDING'}")
    if effective_source in ("gphotos", "both"):
        print(f"  Google Photos:{'READY' if gphotos_ok else 'SKIPPED / PENDING'}")
    print(f"  Permissions:  {'SECURE' if perm_audit.get('overall_secure') else 'CHECK STATUS'}")

    print("\nHow would you like to run DayVault?")
    print(f"  [1] Start local dashboard now (http://127.0.0.1:{port})")
    print("  [2] Install & start background LaunchAgent (auto-start at login)")
    print("  [3] Finish without starting the web server")

    choice = input_fn("Choose an option [1/2/3] (default: 1): ").strip() or "1"

    if choice == "2":
        try:
            result = install_agent(port=port, force=True)
            print(f"\nDayVault LaunchAgent installed and running at http://127.0.0.1:{port}")
            print(f"  Plist: {result['plist']}")
            print(f"  Logs:  {result['logs']}")
            if open_browser:
                _open_url(f"http://127.0.0.1:{port}")
            return 0
        except DaemonError as exc:
            print(f"\nCould not install LaunchAgent: {exc}", file=sys.stderr)
            return 1

    if choice == "3":
        print("\nSetup complete! Start anytime with:")
        print(f"  dayvault web --port {port}")
        print(f"  dayvault install-daemon --port {port}")
        return 0

    url = f"http://127.0.0.1:{port}"
    print(f"\nStarting DayVault dashboard at {url} (Ctrl+C to stop)...")
    if open_browser:
        _open_url(url)
    if start_web_fn is not None:
        start_web_fn(port, open_browser)
    else:
        from types import SimpleNamespace
        from dayvault.cli import cmd_web

        cmd_web(
            SimpleNamespace(
                port=port,
                no_scheduler=False,
                daemon=False,
                demo=False,
            )
        )
    return 0
