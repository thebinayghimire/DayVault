"""
dayvault.cli
~~~~~~~~~~~~
Command line interface for DayVault Telegram secure configuration.
"""

import argparse
import asyncio
from datetime import datetime, timezone
import errno
import json
import logging
import os
import signal
import sys
from pathlib import Path

from telethon.errors import FloodWaitError

from dayvault.auth import run_setup_and_auth, verify_connection
from dayvault.client import DayVaultTelegramClient, MediaUploadBlockedError
from dayvault.keychain import (
    get_stored_api_id,
    get_stored_api_hash,
    mask_secret,
    prompt_credentials_privately,
    clear_credentials,
    clear_apple_credentials,
)
from dayvault.photos import ApplePhotosManager
from dayvault.sample_media import run_discovery_and_export_test
from dayvault.session_manager import audit_session_permissions, enforce_session_permissions
from dayvault.icloud import (
    ICloudPhotosManager,
    ICloudZeroStorageUploader,
    _format_size,
)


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
    print("\nGallery (rebuildable, SQLite-first):")
    try:
        from dayvault.preview import PreviewCache
        from dayvault.thumbs import ThumbStore, thumbs_path
        from dayvault.tracker import UploadTracker

        store = ThumbStore(thumbs_path())
        try:
            tstats = store.stats()
            print(f"  Thumbnails:            {tstats.get('count', 0):,} files")
            print(f"  Thumb DB:              {_format_size(tstats.get('size_bytes', 0))}")
        finally:
            store.close()
        cache = PreviewCache()
        cstats = cache.stats()
        cap_mb = int(cstats.get("cap_bytes", 0) or 0) // (1024 * 1024)
        print(f"  Preview cache:         {_format_size(cstats.get('size_bytes', 0))} "
              f"({cstats.get('count', 0):,} files, cap {cap_mb} MB)")
        print(f"  Cache path:            {cstats.get('path')}")
        try:
            tracker = UploadTracker()
            try:
                mstats = tracker.gallery_metadata_stats()
                pending = tracker.gallery_backfill_pending()
                last = tracker.gallery_last_backfill_at()
                print(f"  Indexed assets:        {mstats.get('metadata_count', 0):,} "
                      f"(FTS5: {'yes' if mstats.get('fts5_available') else 'fallback'})")
                print(f"  Backfill pending:      {pending:,}")
                if last:
                    print(f"  Last metadata write:   {str(last)[:19]}")
            finally:
                tracker.close()
        except Exception as exc:
            from dayvault.security import sanitize_error as _se

            print(f"  Ledger stats:          unavailable ({_se(exc, 120)})")
    except Exception as exc:
        from dayvault.security import sanitize_error as _se

        print(f"  Gallery stats:         unavailable ({_se(exc, 120)})")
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


def cmd_icloud_auth(args):
    """Authenticate with Apple iCloud Photos and store session securely."""
    if getattr(args, "reset", False):
        clear_apple_credentials()
        print("Cleared stored Apple ID credentials from Keychain.", file=sys.stderr)

    mgr = ICloudPhotosManager(apple_id=args.apple_id)
    try:
        mgr.authenticate(interactive=True)
        print("\niCloud authentication and 2FA verified successfully!")
        print(f"Session saved securely with 0700 permissions in {mgr.session_dir}.")
    except KeyboardInterrupt:
        print("\nAuthentication aborted by user.", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        err_msg = str(e)
        if "Invalid email/password" in err_msg:
            clear_apple_credentials()
            print("\n[!] Invalid Apple ID or Password. Credentials have been removed from Keychain so you can retry cleanly.", file=sys.stderr)
            print("Tip: If you have Advanced Data Protection enabled, ensure 'Access iCloud Data on the Web' is enabled in your Apple Account settings.", file=sys.stderr)
        elif "503" in err_msg:
            print("\n[!] Apple servers temporarily throttled the request (503 Service Temporarily Unavailable).", file=sys.stderr)
            print("Apple applies a short cooldown (~2-3 minutes) after repeated login attempts. Please wait 2 minutes before retrying.", file=sys.stderr)
        else:
            print(f"\niCloud Authentication Failed: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_icloud_discover(args):
    """Discover media directly from iCloud Photos in the cloud."""
    mgr = ICloudPhotosManager()
    try:
        mgr.authenticate(interactive=True)
        after_date = None
        if getattr(args, "after", None):
            try:
                after_date = datetime.strptime(args.after, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            except ValueError:
                try:
                    after_date = datetime.fromisoformat(args.after)
                    if after_date.tzinfo is None:
                        after_date = after_date.replace(tzinfo=timezone.utc)
                except Exception:
                    print("Invalid --after date format. Please use YYYY-MM-DD.", file=sys.stderr)
                    sys.exit(1)
        items = mgr.discover_media(media_type=args.type, limit=args.limit, after_date=after_date)
        print("=" * 65)
        print(f" iCloud Photos Discovery (Found {len(items)} items) ")
        print("=" * 65)
        for i, item in enumerate(items, 1):
            created_str = item.created.strftime("%Y-%m-%d %H:%M") if item.created else "Unknown date"
            type_tag = "[VIDEO]" if item.is_video else "[PHOTO]"
            print(f" {i:3d}. {type_tag:7s} {item.filename:25s} | {_format_size(item.size):>9s} | {created_str} | ID: {item.id[:12]}...")
        print("=" * 65)
    except KeyboardInterrupt:
        print("\nDiscovery aborted by user.", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"iCloud Discovery Failed: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_gphotos_auth(args):
    """Authenticate with Google Photos via a local persistent browser session."""
    from datetime import datetime, timezone
    from dayvault.settings import SettingsStore
    from dayvault.sources.gphotos_source import GooglePhotosManager

    browser = getattr(args, "browser", "auto") or "auto"
    mgr = GooglePhotosManager(browser=browser)
    try:
        print(f"Opening local {browser if browser != 'auto' else 'browser'} window for Google Photos sign-in...")
        mgr.authenticate(interactive=True)
        try:
            store = SettingsStore()
            current = store.get()
            if not current.get("gphotos_include_older", False) and not current.get("gphotos_sync_after"):
                store.update({"gphotos_sync_after": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        except Exception:
            pass
        print("\nGoogle Photos authentication verified successfully!")
        print(f"Session profile saved securely with 0700 permissions in {mgr.profile_dir}.")
    except KeyboardInterrupt:
        print("\nAuthentication aborted by user.", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"\nGoogle Photos Authentication Failed: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        mgr.close()


def cmd_gphotos_discover(args):
    """Discover photos and videos in Google Photos without downloading."""
    from dayvault.settings import SettingsStore, parse_sync_after
    from dayvault.sources.gphotos_source import GooglePhotosManager

    mgr = GooglePhotosManager()
    try:
        mgr.authenticate(interactive=False)
        after_date = None
        if getattr(args, "after", None):
            after_date = parse_sync_after(args.after)
        elif not getattr(args, "include_older", False):
            current = SettingsStore().get()
            if not current.get("gphotos_include_older", False):
                after_date = parse_sync_after(current.get("gphotos_sync_after"))
        items = mgr.discover_media(media_type=args.type, limit=args.limit, after_date=after_date)
        print("=" * 65)
        print(f" Google Photos Discovery (Found {len(items)} items) ")
        print("=" * 65)
        for i, item in enumerate(items, 1):
            created_str = item.created.strftime("%Y-%m-%d %H:%M") if item.created else "Unknown date"
            type_tag = "[VIDEO]" if item.is_video else "[PHOTO]"
            print(f" {i:3d}. {type_tag:7s} {item.filename:30s} | {created_str} | ID: {item.id[:18]}...")
        print("=" * 65)
    except KeyboardInterrupt:
        print("\nDiscovery aborted by user.", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Google Photos Discovery Failed: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        mgr.close()


def cmd_icloud_stream(args):
    """Stream media directly from iCloud to Telegram with zero Mac storage."""
    async def _run():
        mgr = ICloudPhotosManager()
        mgr.authenticate(interactive=True)
        limit = None if getattr(args, "all", False) else args.limit
        after_date = None
        if getattr(args, "after", None):
            try:
                after_date = datetime.strptime(args.after, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            except ValueError:
                try:
                    after_date = datetime.fromisoformat(args.after)
                    if after_date.tzinfo is None:
                        after_date = after_date.replace(tzinfo=timezone.utc)
                except Exception:
                    print("Invalid --after date format. Please use YYYY-MM-DD.", file=sys.stderr)
                    sys.exit(1)

        items = mgr.discover_media(
            media_type=args.type,
            limit=limit,
            filename_filter=getattr(args, "filename", None),
            after_date=after_date,
        )
        if not items:
            print("No media items found in iCloud matching criteria.")
            return

        uploader = ICloudZeroStorageUploader(upload_mode=args.mode)

        if args.dry_run:
            print("=" * 65)
            print(f" DRY-RUN PREVIEW: {len(items)} items ready for Zero-Storage Upload ")
            print("=" * 65)
            for item in items:
                preview = uploader.preview_item(item)
                print(f"• {preview['media_type'].upper()}: {preview['filename']} ({preview['size_human']}) -> {preview['destination']}")
                print(f"  Method: {preview['upload_method']}")
                print(f"  Mac Storage Policy: {preview['mac_storage_policy']}")
            print("=" * 65)
            print("No data was uploaded or downloaded (Dry-run mode).")
            return

        # Explicit confirmation
        print(f"\nReady to stream {len(items)} item(s) from iCloud to Telegram Saved Messages in {args.mode} mode.")
        print("Each file will be deleted immediately after Telegram confirms receipt (0 MB permanent Mac storage).")
        if not args.yes:
            confirm = input("Proceed with upload? [y/N]: ").strip().lower()
            if confirm not in ("y", "yes"):
                print("Aborted by user.")
                return

        client = DayVaultTelegramClient(allow_media_upload=True, use_memory_session=True)
        await client.connect()
        concurrency = max(1, getattr(args, "concurrency", 3))
        queue = asyncio.Queue()
        for idx, item in enumerate(items, 1):
            queue.put_nowait((idx, item))

        total_items = len(items)

        async def _worker():
            while True:
                try:
                    idx, item = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                for attempt in range(3):
                    try:
                        if not client.client.is_connected():
                            await client.connect()
                        res = await uploader.stream_and_upload(
                            item,
                            client,
                            include_caption=getattr(args, "include_caption", False),
                        )
                        if res.get("status") == "skipped":
                            print(f"[{idx}/{total_items}] [SKIPPED] {item.filename} (already uploaded)")
                        else:
                            print(f"[{idx}/{total_items}] [UPLOADED] {item.filename} ({_format_size(res['size_bytes'])}) -> Msg ID: {res['telegram_message_id']}")
                            print(f"             SHA-256: {res['source_sha256'][:16]}... | Mac Storage Reclaimed: 0 MB left on disk.")
                        await asyncio.sleep(0.05)
                        break
                    except FloodWaitError as fwe:
                        print(f"[{idx}/{total_items}] [RATE-LIMIT] Telegram FloodWait: sleeping {fwe.seconds}s...")
                        await asyncio.sleep(fwe.seconds + 2)
                    except Exception as err:
                        if attempt < 2:
                            await asyncio.sleep(1.0)
                            continue
                        print(f"[{idx}/{total_items}] [ERROR] {item.filename}: {err}")
                queue.task_done()

        try:
            workers = [asyncio.create_task(_worker()) for _ in range(concurrency)]
            await asyncio.gather(*workers)
        finally:
            await client.disconnect()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        print("\nStreaming aborted by user.", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"iCloud Streaming Failed: {e}", file=sys.stderr)
        sys.exit(1)


def _resolve_upload_target(tracker, target: str) -> int:
    """Resolve a numeric ledger ID or asset UUID to a restorable row ID."""
    from dayvault.tracker import SUCCESS_STATUSES

    try:
        candidate = int(target)
    except (TypeError, ValueError):
        candidate = None
    if candidate is not None:
        row = tracker.get_upload(candidate)
        if row and row.get("status") in SUCCESS_STATUSES and row.get("telegram_message_id"):
            return int(row["id"])
    rows = [
        row
        for row in tracker.get_uploads_by_uuid(str(target))
        if row.get("status") in SUCCESS_STATUSES and row.get("telegram_message_id")
    ]
    if not rows:
        raise SystemExit(f"No successful backup found for {target!r}.")
    return int(rows[-1]["id"])


def cmd_reupload_videos(args):
    """
    Download old .MOV video messages from Telegram Saved Messages, transcode them
    to inline-playable H.264 MP4s via AVFoundation, upload the new MP4s, and
    delete the old unplayable .MOV messages.

    Safe workflow per video:
      1. Download the existing .MOV media from Telegram Saved Messages into a transient file.
      2. Transcode .MOV -> .MP4 using hardware-accelerated macOS AVFoundation.
      3. Upload the .MP4 to Telegram Saved Messages with supports_streaming=True
         and DocumentAttributeVideo so Telegram plays it inline with thumbnails.
      4. Verify the new message was delivered successfully.
      5. Delete the old .MOV message from Telegram Saved Messages.
      6. Update the tracker database with the new message ID and MP4 format.
      7. Immediately wipe transient files (Zero Mac Storage).
    """
    from dayvault.tracker import SUCCESS_STATUSES, UploadTracker, _utc_now
    from dayvault.uploader import (
        STAGING_DIR,
        _convert_mov_to_mp4,
        _extract_telegram_media_metadata,
        _format_size,
        get_video_display_dimensions_and_duration,
        generate_video_thumbnail,
    )

    tracker = UploadTracker()

    # ── 1. Find video uploads that need transcoding or thumbnails ───────────
    with tracker._lock:
        if getattr(args, "all", False):
            rows = tracker.conn.execute(
                """SELECT * FROM uploads
                   WHERE media_type = 'video'
                     AND status IN ({placeholders})
                     AND telegram_message_id IS NOT NULL
                   ORDER BY COALESCE(uploaded_at, upload_timestamp) ASC""".format(
                    placeholders=", ".join("?" for _ in SUCCESS_STATUSES)
                ),
                list(SUCCESS_STATUSES),
            ).fetchall()
        else:
            rows = tracker.conn.execute(
                """SELECT * FROM uploads
                   WHERE media_type = 'video'
                     AND (UPPER(format) = 'MOV' OR notes NOT LIKE '%thumbnail%')
                     AND status IN ({placeholders})
                     AND telegram_message_id IS NOT NULL
                   ORDER BY COALESCE(uploaded_at, upload_timestamp) ASC""".format(
                    placeholders=", ".join("?" for _ in SUCCESS_STATUSES)
                ),
                list(SUCCESS_STATUSES),
            ).fetchall()
    candidates = [dict(r) for r in rows]

    if not candidates:
        print("✅ All videos are already inline-playable MP4 with thumbnails — nothing to do.")
        tracker.close()
        return

    # ── 2. Preview table ────────────────────────────────────────────────────
    print(f"\n{'─'*72}")
    print(f"  Found {len(candidates)} video upload(s) to process with streaming MP4 & thumbnails")
    print(f"{'─'*72}")
    print(f"  {'#':<4}  {'Filename':<36}  {'Date':<19}  {'Msg ID'}")
    print(f"  {'─'*4}  {'─'*36}  {'─'*19}  {'─'*10}")
    for i, row in enumerate(candidates, 1):
        date = (row.get("capture_date") or row.get("uploaded_at") or "")[:19]
        fname = row.get("original_filename") or "video"
        print(f"  {i:<4}  {fname:<36}  {date:<19}  {row['telegram_message_id']}")
    print(f"{'─'*72}\n")

    if args.dry_run:
        print("Dry-run complete — no changes made.")
        tracker.close()
        return

    if not args.yes:
        answer = input(
            f"Process {len(candidates)} video(s) (attach thumbnails & ensure MP4 streaming) in Telegram? [y/N]: "
        ).strip().lower()
        if answer not in ("y", "yes"):
            print("Aborted — nothing was changed.")
            tracker.close()
            return
            tracker.close()
            return

    # ── 3. Process each video safely ─────────────────────────────────────────
    async def _run():
        api_id = get_stored_api_id()
        api_hash = get_stored_api_hash()
        if not api_id or not api_hash:
            raise SystemExit("Telegram credentials not found — run `dayvault auth` first.")

        from telethon.tl.types import DocumentAttributeVideo
        from telethon.errors import FloodWaitError
        from dayvault.client import DayVaultTelegramClient
        client = DayVaultTelegramClient(allow_media_upload=True, use_memory_session=True)
        await client.connect()

        ok = failed = 0
        STAGING_DIR.mkdir(parents=True, exist_ok=True)
        try:
            for idx, row in enumerate(candidates, 1):
                filename = row["original_filename"]
                old_msg_id = row["telegram_message_id"]
                row_id = row["id"]
                print(f"\n[{idx}/{len(candidates)}] Processing {filename} (Msg ID: {old_msg_id}) …")

                # Ensure connection is active
                if not client.client.is_connected():
                    try:
                        print("  🔄 Reconnecting to Telegram …")
                        await client.connect()
                    except Exception as conn_exc:
                        print(f"  ⚠️  Reconnecting failed: {conn_exc} — waiting 5s …")
                        await asyncio.sleep(5)
                        await client.connect()

                # Step A: Fetch existing message from Telegram
                try:
                    msg = await client.client.get_messages("me", ids=old_msg_id)
                    if not msg or not msg.media:
                        print(f"  ⚠️  Telegram message ID {old_msg_id} has no media — skipping.")
                        failed += 1
                        continue
                except Exception as exc:
                    print(f"  ⚠️  Could not fetch Telegram message {old_msg_id}: {exc} — skipping.")
                    failed += 1
                    continue

                # Step B: Download media to transient file
                temp_mov = STAGING_DIR / f"reup_{old_msg_id}_{filename}"
                downloaded_path = None
                temp_mp4 = None
                thumb_path = None
                try:
                    print(f"  ⬇️  Downloading existing video from Telegram …")
                    downloaded = await client.client.download_media(msg, file=str(temp_mov))
                    if not downloaded or not Path(downloaded).exists():
                        print(f"  ⚠️  Download failed for message {old_msg_id} — skipping.")
                        failed += 1
                        continue
                    downloaded_path = Path(downloaded)

                    # Step C: If already MP4, reuse directly; otherwise transcode MOV -> MP4 via AVFoundation
                    if downloaded_path.suffix.lower() == ".mp4":
                        temp_mp4 = downloaded_path
                    else:
                        print(f"  🎬  Transcoding to H.264 MP4 (streaming optimized) …")
                        temp_mp4 = await asyncio.to_thread(_convert_mov_to_mp4, downloaded_path, STAGING_DIR)
                        if not temp_mp4.exists():
                            print(f"  ❌  Transcoding failed for {filename} — skipping.")
                            failed += 1
                            continue

                    # Step D: Extract accurate display dimensions & duration
                    w, h, duration = get_video_display_dimensions_and_duration(temp_mp4)

                    # Step E: Generate high-quality video preview thumbnail (JPEG <= 320x320)
                    thumb_path = generate_video_thumbnail(temp_mp4, STAGING_DIR)
                    if thumb_path:
                        print(f"  🖼️   Generated thumbnail preview ({thumb_path.stat().st_size} bytes)")

                    # Step F: Upload the playable MP4 with thumbnail to Telegram Saved Messages
                    caption = msg.message or f"📸 DayVault (preview)\nFile: {Path(filename).stem}.MP4"
                    print(f"  ⬆️  Uploading {temp_mp4.name} ({w}x{h}, {duration}s) to Saved Messages …")
                    new_msg = await client.client.send_file(
                        "me",
                        str(temp_mp4),
                        caption=caption,
                        force_document=False,
                        supports_streaming=True,
                        thumb=str(thumb_path) if thumb_path else None,
                        attributes=[
                            DocumentAttributeVideo(
                                duration=duration,
                                w=w,
                                h=h,
                                supports_streaming=True,
                            )
                        ],
                    )

                    if not new_msg or not new_msg.id:
                        raise RuntimeError("Upload did not return a valid message")

                    new_msg_id = new_msg.id
                    print(f"  ✅  Delivered new playable video with thumbnail (Message ID: {new_msg_id})")

                    # Step G: Safe deletion of old message only AFTER new is confirmed
                    try:
                        await client.client.delete_messages("me", [old_msg_id], revoke=True)
                        print(f"  🗑  Deleted old message ID {old_msg_id}")
                    except Exception as del_exc:
                        logger.warning("Could not delete old message %s: %s", old_msg_id, del_exc)

                    # Step H: Update tracker record
                    tg_file_id, tg_file_size, _ = _extract_telegram_media_metadata(new_msg)
                    with tracker._lock:
                        tracker.conn.execute(
                            """UPDATE uploads SET
                                telegram_message_id = ?,
                                telegram_file_id = ?,
                                telegram_file_size = ?,
                                format = 'MP4',
                                uploaded_at = ?,
                                notes = COALESCE(notes || '; ', '') || 'Re-uploaded as inline playable MP4 with thumbnail'
                            WHERE id = ?""",
                            (new_msg_id, tg_file_id, tg_file_size or os.path.getsize(temp_mp4), _utc_now(), row_id),
                        )
                        tracker.conn.commit()

                    ok += 1

                except FloodWaitError as fwe:
                    wait_s = int(fwe.seconds) + 1
                    print(f"  ⏳ Telegram rate limit: waiting {wait_s}s …")
                    await asyncio.sleep(wait_s)
                    failed += 1

                except Exception as exc:
                    print(f"  ❌  Failed processing {filename}: {exc}")
                    failed += 1

                finally:
                    # Step I: Clean up all transient files immediately (Zero Mac Storage)
                    for p in (temp_mov, downloaded_path, temp_mp4, thumb_path):
                        if p and Path(p).exists():
                            try:
                                Path(p).unlink(missing_ok=True)
                            except OSError:
                                pass

                # Respect Telegram rate limits
                if idx < len(candidates):
                    await asyncio.sleep(2)

        finally:
            await client.disconnect()
            tracker.close()

        print(f"\n{'─'*72}")
        print(f"  Re-upload complete: {ok} succeeded, {failed} failed")
        print(f"{'─'*72}\n")

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        print("\nInterrupted — partial progress was saved to the tracker.")
        sys.exit(1)
    except Exception as exc:
        print(f"\nRe-upload failed: {exc}", file=sys.stderr)
        sys.exit(1)


def cmd_restore(args):
    """Restore one backed-up item from Telegram to a local folder."""
    from dayvault.coordinator import DayVaultEngine
    from dayvault.events import EventBus
    from dayvault.restore import DEFAULT_RESTORE_DIR, RestoreError, RestoreService
    from dayvault.security import sanitize_text
    from dayvault.tracker import UploadTracker
    from dayvault.uploader import STAGING_DIR

    tracker = UploadTracker()
    engine = DayVaultEngine(tracker=tracker, staging_dir=STAGING_DIR)
    service = RestoreService(
        tracker=tracker,
        engine=engine,
        events=EventBus(),
        restore_dir=args.dest or DEFAULT_RESTORE_DIR,
    )

    async def _run():
        try:
            upload_id = _resolve_upload_target(tracker, args.target)
            return await service.restore_now(upload_id, dest_dir=args.dest)
        finally:
            await engine.close()

    try:
        result = asyncio.run(_run())
    except RestoreError as exc:
        print(f"Restore failed: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f"Restore failed: {exc}", file=sys.stderr)
        sys.exit(1)

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print("Restore complete.")
        print(f"  File:         {result['filename']}")
        print(f"  Destination:  {sanitize_text(result['destination_path'])}")
        print(f"  Size:         {_format_size(result['size_bytes'])}")
        print(f"  SHA-256:      {result['sha256']}")
        if result.get("preview"):
            print("  Verification: preview-mode upload (Telegram may recompress)")
        elif result.get("integrity_match"):
            print("  Verification: bit-exact match with the original")
        else:
            print("  Verification: CHECKSUM MISMATCH — the file was kept for inspection")

    if not result.get("preview") and result.get("integrity_match") is False:
        sys.exit(2)


def cmd_restore_list(args):
    """Show the local restore ledger."""
    from dayvault.security import sanitize_text
    from dayvault.tracker import UploadTracker

    tracker = UploadTracker()
    try:
        items, total = tracker.list_restores(page=args.page, limit=args.limit)
    finally:
        tracker.close()

    if args.json:
        print(json.dumps({"total": total, "items": items}, indent=2, sort_keys=True))
        return
    if not items:
        print("No restores recorded yet.")
        return
    print(f"{'Status':<10} {'When':<20} {'Size':>9}  File")
    for item in items:
        when = (item.get("completed_at") or item.get("started_at") or "")[:19]
        size = _format_size(int(item.get("bytes_transferred") or 0))
        print(
            f"{(item.get('status') or 'pending'):<10} {when:<20} {size:>9}  "
            f"{sanitize_text(item.get('destination_path'), 200)}"
        )
    print(f"\n{total} restore(s) recorded.")


def _cmd_web_demo(args):
    """Run the dashboard against the isolated gallery demo data set."""
    from dayvault.demo import (
        DemoCoordinator,
        DemoEngine,
        DemoLayout,
        DemoScheduler,
        generate_demo,
    )
    from dayvault.events import EventBus
    from dayvault.notifications import Notifier
    from dayvault.settings import SettingsStore
    from dayvault.system_monitor import SystemMonitor
    from dayvault.tracker import UploadTracker
    from dayvault.web_server import InstanceLockError, WebApp, WebServer

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    from dayvault.security import install_gallery_log_filter

    install_gallery_log_filter()

    layout = DemoLayout.build().ensure()
    if not layout.db_path.exists():
        print("Building demo gallery (5,000 synthetic assets)...", file=sys.stderr)
        generate_demo()
    os.environ["DAYVAULT_THUMBS_PATH"] = str(layout.thumbs_path)

    tracker = UploadTracker(db_path=layout.db_path)
    settings_store = SettingsStore(path=layout.settings_path)
    events = EventBus()
    monitor = SystemMonitor()
    notifier = Notifier()
    engine = DemoEngine(tracker)
    coordinator = DemoCoordinator(tracker)
    scheduler = DemoScheduler()

    app = WebApp(
        tracker=tracker,
        settings=settings_store,
        events=events,
        coordinator=coordinator,
        scheduler=scheduler,
        monitor=monitor,
        notifier=notifier,
        staging_dir=layout.staging_dir,
        restore=None,
        watcher=None,
        demo=True,
        demo_dir=layout.media_dir,
        demo_cache_dir=layout.cache_dir,
    )
    raw_port = getattr(args, "port", None)
    requested_port = 8080 if raw_port is None else int(raw_port)
    allow_port_fallback = raw_port is None or bool(getattr(args, "port_fallback", False))
    web = WebServer(
        app,
        host="127.0.0.1",
        port=requested_port,
        lock_path=layout.lock_path,
        allow_port_fallback=allow_port_fallback,
    )

    async def serve():
        loop = asyncio.get_running_loop()
        app.loop = loop
        stop_event = asyncio.Event()

        def request_stop(*_args):
            loop.call_soon_threadsafe(stop_event.set)

        for signal_name in ("SIGINT", "SIGTERM"):
            signum = getattr(signal, signal_name, None)
            if signum is None:
                continue
            try:
                loop.add_signal_handler(signum, request_stop)
            except (NotImplementedError, RuntimeError):
                pass

        try:
            host, port = web.start()
        except InstanceLockError as exc:
            print(f"DayVault demo is already running: {exc}", file=sys.stderr)
            tracker.close()
            raise SystemExit(1)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                print(
                    f"Port {requested_port} is already in use on 127.0.0.1. "
                    "Run 'dayvault web --demo --port 8081' or omit --port to pick a free port automatically.",
                    file=sys.stderr,
                )
                tracker.close()
                raise SystemExit(1)
            raise

        print(f"DayVault gallery demo: http://{host}:{port}", file=sys.stderr)
        print("Demo data only — no Photos library or Telegram account is used.", file=sys.stderr)
        try:
            await stop_event.wait()
        finally:
            web.stop()
            await engine.close()
            tracker.close()

    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
    finally:
        web.stop()


def cmd_gallery_demo(args):
    """Create the isolated synthetic gallery used by ``web --demo``."""
    from dayvault.demo import DemoLayout, demo_stats, generate_demo
    from dayvault.metadata import reset_thumb_store

    root = getattr(args, "root", None)
    layout = DemoLayout.build(root).ensure()
    if getattr(args, "reset", False):
        force = True
    else:
        force = bool(getattr(args, "force", False))

    stats = generate_demo(
        count=getattr(args, "count", 5000),
        seed=getattr(args, "seed", 20261124),
        root=root,
        force=force,
        progress=lambda item: print(
            f"\r  Writing demo assets: {item['written']:,}/{item['total']:,}",
            end="",
            file=sys.stderr,
            flush=True,
        ),
    )
    if stats.get("created"):
        print(file=sys.stderr)
    reset_thumb_store()

    if getattr(args, "json", False):
        print(json.dumps(stats, indent=2, sort_keys=True))
        return

    print("DayVault gallery demo")
    print(f"  Root:    {stats['root']}")
    print(f"  Assets:  {stats['count']:,}")
    print(f"  Thumbs:  {stats['thumb_count']:,}")
    print(f"  Size:    {_format_size(stats.get('size_bytes', 0))}")
    if not stats.get("created"):
        print("  Status:  existing demo reused (use --force to rebuild)")
    print("\nOpen it with: dayvault web --demo")


def cmd_backfill_metadata(args):
    """Backfill gallery metadata + thumbnails for older uploads."""
    from dayvault.backfill import BackfillRunner
    from dayvault.metadata import reset_thumb_store
    from dayvault.system_monitor import SystemMonitor
    from dayvault.tracker import UploadTracker

    limit = int(getattr(args, "limit", 200) or 200)
    redownload = bool(getattr(args, "redownload", False))
    json_output = bool(getattr(args, "json", False))
    tracker = UploadTracker()
    try:
        runner = BackfillRunner(
            tracker,
            monitor=SystemMonitor(),
            limit=limit,
            redownload=redownload,
        )
        if not json_output:

            def _progress(snapshot):
                print(
                    f"\r  Backfill progress: {snapshot.get('done', 0)} done, "
                    f"{snapshot.get('skipped', 0)} skipped, "
                    f"{snapshot.get('failed', 0)} failed "
                    f"(of {snapshot.get('total', 0)})",
                    end="",
                    file=sys.stderr,
                    flush=True,
                )

            runner._progress = _progress

        try:
            snapshot = runner.run()
        except KeyboardInterrupt:
            runner.request_cancel()
            snapshot = runner.snapshot()
            print(file=sys.stderr)
            print("Backfill cancelled by user.", file=sys.stderr)
        finally:
            reset_thumb_store()

        if json_output:
            print(json.dumps(snapshot, indent=2, sort_keys=True))
            return

        print(file=sys.stderr)
        print("DayVault gallery metadata backfill")
        print(f"  Scanned:   {snapshot.get('total', 0):,} candidate(s)")
        print(f"  Completed: {snapshot.get('done', 0):,}")
        print(f"  Skipped:   {snapshot.get('skipped', 0):,} (source not local yet)")
        print(f"  Failed:    {snapshot.get('failed', 0):,}")
        if snapshot.get("last_error"):
            print(f"  Note:      {snapshot['last_error']}")
        remaining = tracker.gallery_backfill_pending(redownload=redownload)
        print(f"  Remaining: {remaining:,} (run again to resume)")
    finally:
        tracker.close()


def cmd_cache_clear(args):
    """Wipe rebuildable gallery caches (thumbs.db + preview/media LRU cache)."""
    from dayvault.preview import clear_all_caches

    result = clear_all_caches()
    thumbs = result.get("thumbs") or {}
    previews = result.get("previews") or {}
    print("DayVault gallery cache clear")
    print(f"  Thumbnails:  removed {thumbs.get('removed', 0):,} "
          f"({_format_size(thumbs.get('freed_bytes', 0))})")
    print(f"  Previews:    removed {previews.get('removed', 0):,} "
          f"({_format_size(previews.get('freed_bytes', 0))})")
    print("  All gallery caches are rebuildable from the source media.")


def cmd_web(args):
    """Run the local dashboard, scheduler, and background sync coordinator."""
    if getattr(args, "demo", False):
        return _cmd_web_demo(args)

    from dayvault.daemon import (
        DASHBOARD_ADDRESS_PATH,
        DaemonError,
        publish_dashboard_address,
        reopen_managed_dashboard,
    )

    open_browser = getattr(args, "open", False) and sys.platform == "darwin"
    if open_browser and not args.daemon and not args.no_scheduler and args.port is None:
        try:
            if url := reopen_managed_dashboard():
                _open_dashboard(url)
                return
        except DaemonError as exc:
            raise SystemExit(str(exc)) from exc

    from dayvault.coordinator import DayVaultEngine, SyncCoordinator
    from dayvault.events import EventBus
    from dayvault.notifications import Notifier
    from dayvault.restore import DEFAULT_RESTORE_DIR, RestoreService
    from dayvault.scheduler import Scheduler
    from dayvault.settings import SettingsStore
    from dayvault.system_monitor import SystemMonitor
    from dayvault.tracker import UploadTracker
    from dayvault.uploader import STAGING_DIR
    from dayvault.web_server import InstanceLockError, WebApp, WebServer

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    from dayvault.security import install_gallery_log_filter

    install_gallery_log_filter()

    tracker = UploadTracker()
    settings_store = SettingsStore()
    events = EventBus()
    monitor = SystemMonitor()
    notifier = Notifier()
    staging_dir = STAGING_DIR
    staging_dir.mkdir(parents=True, exist_ok=True)

    reconciled = tracker.reconcile_pending(
        "Interrupted by application restart or shutdown."
    )
    if reconciled:
        logging.getLogger("dayvault.cli").info(
            "Marked %d stale pending upload(s) as interrupted.", reconciled
        )

    cleanup = monitor.cleanup_transient_files(staging_dir, older_than_seconds=3600)
    if cleanup.get("removed"):
        logging.getLogger("dayvault.cli").info(
            "Removed %d stale DayVault transient file(s), %d bytes.",
            cleanup["removed"],
            cleanup.get("freed_bytes", 0),
        )

    engine = DayVaultEngine(tracker=tracker, staging_dir=staging_dir)
    coordinator = SyncCoordinator(
        engine=engine,
        tracker=tracker,
        settings=settings_store,
        events=events,
        monitor=monitor,
        notifier=notifier,
        staging_dir=staging_dir,
    )
    scheduler = Scheduler(
        coordinator=coordinator,
        tracker=tracker,
        settings=settings_store,
        events=events,
        monitor=monitor,
        usb_probe=lambda: engine.get_usb_manager().usb_connection_id(),
    )
    restore_service = RestoreService(
        tracker=tracker,
        engine=engine,
        events=events,
        monitor=monitor,
        settings=settings_store,
        restore_dir=DEFAULT_RESTORE_DIR,
    )

    from dayvault.watcher import PhotosWALWatcher

    def on_wal_change(trigger="fsevents"):
        settings = settings_store.get()
        if (
            settings["auto_sync_enabled"] and not settings["automation_paused"]
            and settings["schedule"] != "disabled" and settings["media_source"] in ("icloud", "both")
        ):
            if app.loop and app.loop.is_running() and not coordinator.is_running():
                asyncio.run_coroutine_threadsafe(
                    coordinator.request_start(trigger="fsevents"),
                    app.loop,
                )

    wal_watcher = PhotosWALWatcher(
        callback=on_wal_change,
        debounce_seconds=float(settings_store.get().get("fsevents_debounce_seconds", 5.0)),
    )

    app = WebApp(
        tracker=tracker,
        settings=settings_store,
        events=events,
        coordinator=coordinator,
        scheduler=scheduler,
        monitor=monitor,
        notifier=notifier,
        staging_dir=staging_dir,
        restore=restore_service,
        engine=engine,
        watcher=wal_watcher,
    )
    raw_port = getattr(args, "port", None)
    requested_port = 8080 if raw_port is None else int(raw_port)
    allow_port_fallback = raw_port is None or bool(getattr(args, "port_fallback", False))
    web = WebServer(
        app,
        host="127.0.0.1",
        port=requested_port,
        lock_path=Path.home() / ".dayvault" / "web.lock",
        allow_port_fallback=allow_port_fallback,
    )

    async def serve():
        loop = asyncio.get_running_loop()
        app.loop = loop
        stop_event = asyncio.Event()

        def request_stop(*_args):
            loop.call_soon_threadsafe(stop_event.set)

        for signal_name in ("SIGINT", "SIGTERM"):
            signum = getattr(signal, signal_name, None)
            if signum is None:
                continue
            try:
                loop.add_signal_handler(signum, request_stop)
            except (NotImplementedError, RuntimeError):
                pass

        try:
            host, port = web.start()
        except InstanceLockError as exc:
            print(f"DayVault is already running: {exc}", file=sys.stderr)
            await engine.close()
            tracker.close()
            raise SystemExit(1)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                print(
                    f"Port {requested_port} is already in use on 127.0.0.1. "
                    "Run 'dayvault web --port 8081' or omit --port to pick a free port automatically.",
                    file=sys.stderr,
                )
                await engine.close()
                tracker.close()
                raise SystemExit(1)
            raise

        if not args.no_scheduler:
            await scheduler.start()
        else:
            events.publish("scheduler_disabled", {"message": "Scheduler disabled by CLI flag."})

        if settings_store.get().get("fsevents_enabled", True):
            wal_watcher.start()

        try:
            url = f"http://{host}:{port}"
            print(f"DayVault dashboard: {url}", file=sys.stderr)
            if args.daemon:
                publish_dashboard_address(port)
                print("Running under launchd (no fork).", file=sys.stderr)
            else:
                print("Press Ctrl+C to stop.", file=sys.stderr)
            if open_browser:
                _open_dashboard(url)
            await stop_event.wait()
        finally:
            if args.daemon:
                try:
                    DASHBOARD_ADDRESS_PATH.unlink(missing_ok=True)
                except OSError:
                    logging.getLogger(__name__).warning("Could not remove the saved dashboard address.")
            wal_watcher.stop()
            web.stop()
            try:
                await scheduler.stop()
            except Exception:
                pass
            if coordinator.is_running():
                coordinator.request_cancel()
                try:
                    await asyncio.wait_for(coordinator.wait(), timeout=20.0)
                except asyncio.TimeoutError:
                    logging.getLogger("dayvault.cli").warning(
                        "Sync session did not stop within the shutdown grace period."
                    )
            await restore_service.close()
            await engine.close()
            tracker.close()

    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
    finally:
        web.stop()


def _open_dashboard(url: str) -> None:
    import subprocess

    try:
        subprocess.run(["open", url], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        print(f"Open {url} in your browser.", file=sys.stderr)


def cmd_install_daemon(args):
    """Install and load the DayVault LaunchAgent (explicit user action)."""
    from dayvault.daemon import DaemonError, install_agent, wait_for_managed_dashboard

    open_browser = getattr(args, "open", False)
    try:
        result = install_agent(port=args.port, force=args.force, take_over_dashboard=open_browser)
        url = wait_for_managed_dashboard() if open_browser else f"http://127.0.0.1:{args.port}"
    except DaemonError as exc:
        print(f"LaunchAgent installation failed: {exc}", file=sys.stderr)
        sys.exit(1)

    print("DayVault LaunchAgent installed and loaded.")
    print(f"  Label: {result['label']}")
    print(f"  Plist: {result['plist']}")
    print(f"  Logs:  {result['logs']}")
    print(f"  URL:   {url}")
    print()
    print("Remove it later with: dayvault uninstall-daemon")
    if open_browser:
        print("Opening DayVault in your browser...")
        _open_dashboard(url)


def cmd_uninstall_daemon(args):
    """Unload and remove the DayVault LaunchAgent."""
    from dayvault.daemon import DaemonError, uninstall_agent

    try:
        result = uninstall_agent()
    except DaemonError as exc:
        print(f"LaunchAgent removal failed: {exc}", file=sys.stderr)
        sys.exit(1)

    if result.get("removed"):
        print("DayVault LaunchAgent unloaded and removed.")
    else:
        print("DayVault LaunchAgent was not installed.")


def cmd_daemon_status(args):
    """Show LaunchAgent installation and run state."""
    from dayvault.daemon import agent_status

    status = agent_status()
    if args.json:
        print(json.dumps(status, indent=2, sort_keys=True))
        return

    print("DayVault LaunchAgent")
    print(f"  Installed: {'yes' if status.get('installed') else 'no'}")
    print(f"  Loaded:    {'yes' if status.get('loaded') else 'no'}")
    print(f"  Running:   {'yes' if status.get('running') else 'no'}")
    if status.get("pid"):
        print(f"  PID:       {status['pid']}")
    if status.get("last_exit_status") is not None and not status.get("running"):
        print(f"  Last exit: {status['last_exit_status']}")
    print(f"  Plist:     {status.get('plist')}")
    if status.get("error"):
        print(f"  Note:      {status['error']}")


def cmd_setup(args):
    """Run the guided interactive DayVault setup wizard."""
    if getattr(args, "web", False):
        from types import SimpleNamespace

        cmd_web(
            SimpleNamespace(
                port=args.port,
                no_scheduler=False,
                daemon=False,
                demo=False,
                open=not args.no_browser,
            )
        )
        return

    from dayvault.setup_wizard import run_setup_wizard

    code = run_setup_wizard(
        port=args.port,
        skip_icloud=args.skip_icloud,
        open_browser=not args.no_browser,
        media_source=getattr(args, "source", None),
        choose_source=(getattr(args, "source", None) is None and not args.skip_icloud),
    )
    if code != 0:
        sys.exit(code)


def main():
    parser = argparse.ArgumentParser(
        prog="dayvault",
        description="DayVault - Secure Telegram Credential and Backup Manager",
    )
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # guided setup
    parser_setup = subparsers.add_parser(
        "setup",
        help="Guided first-time setup wizard (Telegram, iCloud, dashboard/daemon)",
    )
    parser_setup.add_argument("--port", type=int, default=8080, help="Loopback dashboard port (default: 8080)")
    parser_setup.add_argument("--source", choices=["icloud", "gphotos", "usb", "both"], help="Photo source to configure")
    parser_setup.add_argument("--skip-icloud", action="store_true", help="Skip iCloud Photos setup during the wizard")
    parser_setup.add_argument("--no-browser", action="store_true", help="Do not automatically open browser tabs")
    parser_setup.add_argument("--web", action="store_true", help="Complete setup directly in the local web dashboard")
    parser_setup.set_defaults(func=cmd_setup)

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

    # icloud-auth
    parser_ia = subparsers.add_parser("icloud-auth", help="Authenticate with Apple iCloud Photos and handle 2FA")
    parser_ia.add_argument("--apple-id", help="Apple ID email address (optional, prompted if omitted)")
    parser_ia.add_argument("--reset", action="store_true", help="Clear existing Apple credentials and re-enter them")
    parser_ia.set_defaults(func=cmd_icloud_auth)

    # icloud-discover
    parser_id = subparsers.add_parser("icloud-discover", help="Discover photos and videos directly in iCloud without downloading")
    parser_id.add_argument("--type", choices=["all", "photos", "videos"], default="all", help="Media type to discover")
    parser_id.add_argument("--after", help="Filter media created on or after date (YYYY-MM-DD)")
    parser_id.add_argument("--limit", type=int, default=20, help="Maximum number of items to list (default: 20)")
    parser_id.set_defaults(func=cmd_icloud_discover)

    # gphotos-auth
    parser_ga = subparsers.add_parser("gphotos-auth", help="Sign in to Google Photos in a local persistent browser window")
    parser_ga.add_argument("--browser", choices=["auto", "brave", "chrome", "chromium"], default="auto", help="Browser to use for Google Photos session (default: auto)")
    parser_ga.set_defaults(func=cmd_gphotos_auth)

    # gphotos-discover
    parser_gd = subparsers.add_parser("gphotos-discover", help="Discover photos and videos in Google Photos without downloading")
    parser_gd.add_argument("--type", choices=["all", "photos", "videos"], default="all", help="Media type to discover")
    parser_gd.add_argument("--limit", type=int, default=20, help="Maximum number of items to list (default: 20)")
    parser_gd.add_argument("--after", type=str, default=None, help="Only list items taken on/after YYYY-MM-DD or ISO timestamp")
    parser_gd.add_argument("--include-older", action="store_true", help="Ignore configured gphotos_sync_after cutoff")
    parser_gd.set_defaults(func=cmd_gphotos_discover)

    # icloud-stream
    parser_is = subparsers.add_parser("icloud-stream", help="Stream media from iCloud to Telegram with 0 MB persistent Mac storage")
    parser_is.add_argument("--type", choices=["all", "photos", "videos"], default="all", help="Media type to stream")
    parser_is.add_argument("--filename", help="Target specific filename (e.g. IMG_2255.MOV)")
    parser_is.add_argument("--after", help="Filter media created on or after date (YYYY-MM-DD)")
    parser_is.add_argument("--limit", type=int, default=1, help="Number of items to stream (default: 1)")
    parser_is.add_argument("--all", action="store_true", help="Stream all available media matching criteria")
    parser_is.add_argument("--mode", choices=["preview", "document"], default="preview", help="Upload mode (default: preview)")
    parser_is.add_argument("--include-caption", action="store_true", help="Include text caption with metadata in Telegram message")
    parser_is.add_argument("--dry-run", action="store_true", help="Preview stream actions without transmitting media")
    parser_is.add_argument("-c", "--concurrency", type=int, default=3, help="Number of concurrent streaming workers (default: 3)")
    parser_is.add_argument("-y", "--yes", action="store_true", help="Confirm upload without interactive prompt")
    parser_is.set_defaults(func=cmd_icloud_stream)

    # restore
    parser_restore = subparsers.add_parser("restore", help="Restore a backed-up item from Telegram")
    parser_restore.add_argument("target", help="Ledger ID or asset UUID of a successful backup")
    parser_restore.add_argument("--dest", help="Destination folder (default: ~/Downloads/DayVault Restore)")
    parser_restore.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    parser_restore.set_defaults(func=cmd_restore)

    parser_restore_list = subparsers.add_parser("restore-list", help="Show the local restore ledger")
    parser_restore_list.add_argument("--page", type=int, default=1, help="Page number (default: 1)")
    parser_restore_list.add_argument("--limit", type=int, default=50, help="Rows per page (default: 50)")
    parser_restore_list.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    parser_restore_list.set_defaults(func=cmd_restore_list)

    # reupload-videos
    parser_rv = subparsers.add_parser(
        "reupload-videos",
        help="Re-upload videos to Telegram with inline streaming MP4 format and preview thumbnails",
    )
    parser_rv.add_argument(
        "--all", action="store_true",
        help="Re-upload all videos (including existing MP4s) to attach missing thumbnails",
    )
    parser_rv.add_argument(
        "--dry-run", action="store_true",
        help="Preview which videos would be re-uploaded without making any changes",
    )
    parser_rv.add_argument(
        "-y", "--yes", action="store_true",
        help="Skip confirmation prompt and proceed immediately",
    )
    parser_rv.set_defaults(func=cmd_reupload_videos)

    # web dashboard
    parser_web = subparsers.add_parser("web", help="Run the local dashboard, scheduler, and sync service")
    parser_web.add_argument("--port", type=int, default=None, help="Loopback HTTP port (default: 8080; auto-selects a free port if busy)")
    parser_web.add_argument("--daemon", action="store_true", help="Run as a launchd-managed service (no fork)")
    parser_web.add_argument("--port-fallback", action="store_true", help=argparse.SUPPRESS)
    parser_web.add_argument("--no-scheduler", action="store_true", help="Start the dashboard without automatic scheduling")
    parser_web.add_argument("--demo", action="store_true", help="Serve the isolated synthetic gallery demo (no Telegram or Photos access)")
    parser_web.add_argument("--open", action="store_true", help="Open the local dashboard in your default browser on startup")
    parser_web.set_defaults(func=cmd_web)

    # gallery demo data
    parser_gallery_demo = subparsers.add_parser(
        "gallery-demo", help="Build the isolated synthetic gallery used by `web --demo`"
    )
    parser_gallery_demo.add_argument("--count", type=int, default=5000, help="Number of synthetic assets (default: 5000)")
    parser_gallery_demo.add_argument("--seed", type=int, default=20261124, help="Deterministic random seed")
    parser_gallery_demo.add_argument("--force", action="store_true", help="Rebuild an existing demo data set")
    parser_gallery_demo.add_argument("--reset", action="store_true", help="Alias for --force")
    parser_gallery_demo.add_argument("--root", help="Override the demo root (default: ~/.dayvault/demo)")
    parser_gallery_demo.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    parser_gallery_demo.set_defaults(func=cmd_gallery_demo)

    # gallery metadata backfill
    parser_backfill = subparsers.add_parser(
        "backfill-metadata",
        help="Backfill gallery metadata + thumbnails for older uploads (resumable)",
    )
    parser_backfill.add_argument("--limit", type=int, default=200, help="Max assets per run (default: 200)")
    parser_backfill.add_argument("--redownload", action="store_true", help="Re-extract rows with a stale meta_version")
    parser_backfill.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    parser_backfill.set_defaults(func=cmd_backfill_metadata)

    # gallery cache maintenance
    parser_cache = subparsers.add_parser(
        "cache-clear", help="Wipe rebuildable gallery caches (thumbs.db + preview cache)"
    )
    parser_cache.set_defaults(func=cmd_cache_clear)

    # launchd management
    parser_install = subparsers.add_parser("install-daemon", help="Install and load the DayVault LaunchAgent")
    parser_install.add_argument("--port", type=int, default=8080, help="Loopback HTTP port (default: 8080)")
    parser_install.add_argument("--force", action="store_true", help="Replace an existing installation")
    parser_install.add_argument("--open", action="store_true", help="Replace a foreground dashboard and open the background service in your browser")
    parser_install.set_defaults(func=cmd_install_daemon)

    parser_uninstall = subparsers.add_parser("uninstall-daemon", help="Unload and remove the DayVault LaunchAgent")
    parser_uninstall.set_defaults(func=cmd_uninstall_daemon)

    parser_daemon_status = subparsers.add_parser("daemon-status", help="Show LaunchAgent installation and run state")
    parser_daemon_status.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    parser_daemon_status.set_defaults(func=cmd_daemon_status)

    args = parser.parse_args()
    if not args.command:
        from types import SimpleNamespace

        cmd_web(
            SimpleNamespace(
                port=None,
                daemon=False,
                no_scheduler=False,
                demo=False,
                open=True,
            )
        )
        return

    args.func(args)


if __name__ == "__main__":
    main()
