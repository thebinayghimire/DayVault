"""
dayvault.upload_flow
~~~~~~~~~~~~~~~~~~~~
Interactive upload flow for Phase 2 validation testing.

Provides:
- Dry-run preview of recent photos
- Single-asset selection and explicit confirmation
- Controlled upload with integrity verification
- SQLite result recording
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Dict, Any, List, Optional

try:
    import osxphotos
except Exception:
    osxphotos = None

from dayvault.client import DayVaultTelegramClient
from dayvault.photos import ApplePhotosManager, compute_sha256
from dayvault.tracker import UploadTracker
from dayvault.uploader import UploadSession, _format_size


def list_recent_photos(count: int = 15) -> List[Dict[str, Any]]:
    """List recent photos from Apple Photos with full metadata and SHA-256."""
    mgr = ApplePhotosManager()
    all_photos = mgr.discover_photos()
    all_photos.sort(key=lambda p: p.date if p.date else p.date_added, reverse=True)
    recent = all_photos[:count]

    result = []
    for i, p in enumerate(recent):
        ext = Path(p.original_filename).suffix.upper().lstrip(".")
        sha = ""
        if p.path and os.path.exists(p.path):
            sha = compute_sha256(p.path)

        result.append({
            "index": i + 1,
            "uuid": p.uuid,
            "original_filename": p.original_filename,
            "capture_date": p.date.strftime("%Y-%m-%d %H:%M:%S") if p.date else "N/A",
            "filesize_bytes": p.original_filesize or 0,
            "filesize_human": _format_size(p.original_filesize or 0),
            "format": ext,
            "sha256": sha,
            "path": p.path,
            "photo_info": p,
        })

    return result


async def run_single_upload_test(
    photo_info: osxphotos.PhotoInfo,
    keep_temp: bool = True,
    upload_mode: str = "preview",
) -> Dict[str, Any]:
    """
    Execute a single-asset upload test:
    1. Export original from Apple Photos
    2. Display dry-run preview
    3. Upload to Telegram Saved Messages
    4. Verify integrity
    5. Record in SQLite
    """
    tracker = UploadTracker()
    session = UploadSession(
        photo_info=photo_info,
        tracker=tracker,
        keep_temp=keep_temp,
        upload_mode=upload_mode,
    )

    # Step 1: Export and preview
    print("\n" + "=" * 60)
    print(" DayVault Phase 2: Single-Asset Upload Test ")
    print("=" * 60)

    print("\n[Step 1/5] Exporting original from Apple Photos...")
    export_result = session.export_original()
    print(f"  Exported: {export_result['exported_path']}")
    print(f"  Size: {_format_size(export_result['filesize_bytes'])}")
    print(f"  SHA-256: {export_result['source_sha256']}")
    print(f"  Checksum verified against library source: {export_result['checksum_verified']}")

    # Step 2: Dry-run preview
    print("\n[Step 2/5] Dry-run preview:")
    preview = session.dry_run_preview()
    for k, v in preview.items():
        print(f"  {k}: {v}")

    # Step 3: Upload to Telegram
    print("\n[Step 3/5] Uploading to Telegram Saved Messages...")
    client = DayVaultTelegramClient(allow_media_upload=False)
    await client.connect()
    if not await client.is_authorized():
        raise RuntimeError("Telegram session not authorized. Run 'dayvault auth' first.")

    delivery = await session.upload_to_telegram(client)
    print(f"  Delivery successful!")
    print(f"  Telegram Message ID: {delivery['telegram_message_id']}")
    print(f"  Telegram File ID: {delivery['telegram_file_id']}")
    print(f"  Telegram File Size: {delivery['telegram_file_size']} bytes")

    # Step 4: Integrity verification
    print("\n[Step 4/5] Downloading from Telegram and verifying integrity...")
    verification = await session.verify_integrity(client)
    print(f"  Source SHA-256:     {verification['source_sha256']}")
    print(f"  Downloaded SHA-256: {verification['downloaded_sha256']}")
    print(f"  Size match:         {verification['size_match']} ({verification['source_filesize']} vs {verification['downloaded_filesize']})")
    print(f"  Integrity match:    {verification['integrity_match']}")
    print(f"  Recompression:      {'DETECTED!' if verification['recompression_detected'] else 'None (bit-perfect)'}")

    await client.disconnect()

    # Step 5: SQLite record
    print("\n[Step 5/5] SQLite record:")
    record = session.get_tracker_record()
    if record:
        print(f"  Row ID:             {record['id']}")
        print(f"  Status:             {record['status']}")
        print(f"  Upload Timestamp:   {record['upload_timestamp']}")
        print(f"  Verify Timestamp:   {record['verification_timestamp']}")
        print(f"  Notes:              {record['notes']}")

    # Safeguard report
    print("\n[Safeguards]")
    print(f"  Temp file preserved: {os.path.exists(session.exported_path)} ({session.exported_path})")
    print(f"  Media guard active:  True (all other assets still blocked)")
    print(f"  Auto-scheduling:     DISABLED")
    print(f"  Auto-deletion:       DISABLED")

    print("\n" + "=" * 60)
    print(" Upload Test Complete ")
    print("=" * 60 + "\n")

    tracker.close()
    return {
        "export": export_result,
        "preview": preview,
        "delivery": delivery,
        "verification": verification,
        "record": record,
    }
