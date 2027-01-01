"""Tests for the USB Plug-In (ImageCaptureCore) media source and coordinator wiring."""

from __future__ import annotations

import asyncio
import hashlib
import plistlib
import subprocess
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from PIL import Image
from telethon.tl import types

from dayvault.coordinator import USB_PLUG_IN_TRIGGER, DayVaultEngine, SyncCoordinator, UsbConnectionRequired
from dayvault.events import EventBus
from dayvault.icloud import ICloudError, ICloudZeroStorageUploader
from dayvault.settings import MEDIA_SOURCES, SettingsStore, _options_metadata
from dayvault.sources import (
    MediaSourceProvider,
    UsbDeviceLockedError,
    UsbDeviceNotFoundError,
    UsbPhotosManager,
    UsbSource,
)
from dayvault.sources.base import SourceCancelled
from dayvault.sources.usb_source import USB_TOOLCHAIN_MESSAGE, UsbError
from dayvault.system_monitor import SystemMonitor
from dayvault.tracker import UploadTracker
from dayvault.web_server import WebApp


def _sample_catalog() -> Dict[str, Any]:
    return {
        "ok": True,
        "device": "Test iPhone",
        "items": [
            {
                "id": "usb-1",
                "filename": "IMG_0001.HEIC",
                "size": 12,
                "created": "2026-12-30T10:00:00Z",
                "is_video": False,
            },
            {
                "id": "usb-2",
                "filename": "IMG_0002.MOV",
                "size": 15,
                "created": "2026-12-30T12:00:00Z",
                "is_video": True,
            },
        ],
    }


def test_usb_source_implements_protocol(tmp_path: Path):
    mgr = UsbPhotosManager(bin_dir=tmp_path, helper_runner=lambda args, t: _sample_catalog())
    src = UsbSource(mgr)
    assert isinstance(src, MediaSourceProvider)
    assert src.source_name == "usb"


def test_usb_auth_errors(tmp_path: Path):
    no_dev = UsbPhotosManager(
        bin_dir=tmp_path,
        helper_runner=lambda args, t: {"ok": False, "error": "no_device", "message": "No device"},
    )
    with pytest.raises(UsbDeviceNotFoundError):
        no_dev.authenticate()

    locked = UsbPhotosManager(
        bin_dir=tmp_path,
        helper_runner=lambda args, t: {"ok": False, "error": "locked", "message": "Locked"},
    )
    with pytest.raises(UsbDeviceLockedError):
        locked.authenticate()


def test_usb_discover_and_stream(tmp_path: Path):
    payload = b"usb-photo-payload"
    expected_sha = hashlib.sha256(payload).hexdigest()

    def runner(args: List[str], _timeout: int) -> Dict[str, Any]:
        if args[0] == "list":
            return _sample_catalog()
        if args[0] == "download":
            out_idx = args.index("--out") + 1
            out_dir = Path(args[out_idx])
            target = out_dir / "IMG_0001.HEIC"
            target.write_bytes(payload)
            return {"ok": True, "path": str(target), "filename": "IMG_0001.HEIC"}
        raise AssertionError(f"Unexpected args: {args}")

    mgr = UsbPhotosManager(bin_dir=tmp_path / "bin", helper_runner=runner)
    src = UsbSource(mgr)
    assert src.authenticate() is True
    assert mgr.device_name == "Test iPhone"

    all_items = src.discover_media(media_type="all")
    assert [it.source_item_id for it in all_items] == ["usb-2", "usb-1"]
    assert all(it.source_provider == "usb" for it in all_items)

    photos_only = src.discover_media(media_type="photos")
    assert [it.source_item_id for it in photos_only] == ["usb-1"]

    videos_only = src.discover_media(media_type="videos")
    assert [it.source_item_id for it in videos_only] == ["usb-2"]

    dest = tmp_path / "staging" / "IMG_0001.HEIC"
    sha = src.stream_to_file(photos_only[0], dest)
    assert sha == expected_sha
    assert dest.read_bytes() == payload

    tracker = UploadTracker(tmp_path / "dayvault.db")
    tracker.record_upload(
        uuid="usb:usb-1",
        original_filename="IMG_0001.HEIC",
        media_type="photo",
        format="HEIC",
        capture_date="2026-12-30T10:00:00+00:00",
        original_filesize=len(payload),
        source_sha256=expected_sha,
        status="uploaded",
        source_provider="usb",
        source_item_id="usb-1",
        telegram_message_id=101,
    )
    new_items = src.discover_new_media(tracker, media_type="all")
    assert [it.source_item_id for it in new_items] == ["usb-2"]


def test_usb_legacy_ids_only_skip_unambiguous_matches():
    catalog = _sample_catalog()
    catalog["items"][0]["legacy_id"] = "old-photo"
    manager = UsbPhotosManager(helper_runner=lambda args, timeout: catalog)
    assert [item.source_item_id for item in manager.discover_media(known_ids={"old-photo"})] == ["usb-2"]

    catalog["items"].append({**catalog["items"][0], "id": "same-name-different-folder"})
    assert {item.source_item_id for item in manager.discover_media(known_ids={"old-photo"})} == {
        "usb-1", "usb-2", "same-name-different-folder",
    }


@pytest.mark.parametrize("outcome", ["missing-path", "outside-staging", "cancelled"])
def test_usb_discards_partial_files(tmp_path: Path, outcome: str):
    outside = tmp_path / "untouched.HEIC"
    outside.write_bytes(b"existing media")
    staging = tmp_path / "staging"
    dest = staging / "IMG_0001.HEIC"
    cancel = False

    def runner(args, timeout):
        nonlocal cancel
        out_dir = Path(args[args.index("--out") + 1])
        (out_dir / dest.name).write_bytes(b"partial")
        cancel = outcome == "cancelled"
        path = str(outside) if outcome == "outside-staging" else ""
        return {"ok": True, "path": path}

    manager = UsbPhotosManager(helper_runner=runner)
    error = SourceCancelled if outcome == "cancelled" else UsbError
    with pytest.raises(error):
        manager.stream_item_to_file(
            SimpleNamespace(source_item_id="usb-1"), dest, should_cancel=lambda: cancel
        )
    assert list(staging.iterdir()) == []
    assert outside.read_bytes() == b"existing media"


def test_usb_probe_reads_physical_usb_interfaces(monkeypatch):
    monkeypatch.setattr("dayvault.sources.usb_source.platform.system", lambda: "Darwin")
    interfaces = [
        {"bInterfaceClass": 3, "USB Product Name": "USB Keyboard"},
        {"bInterfaceClass": 6, "USB Product Name": "Sample Camera", "IORegistryEntryID": 100},
        {"bInterfaceClass": 6, "USB Product Name": "iPhone", "IORegistryEntryID": 101},
    ]
    monkeypatch.setattr(
        "dayvault.sources.usb_source.subprocess.check_output",
        lambda *args, **kwargs: plistlib.dumps(interfaces),
    )
    manager = UsbPhotosManager()
    assert manager.probe() == {"usb_connected": True, "usb_device": "iPhone"}
    assert manager.usb_connection_id() == 101
    assert not manager.is_authenticated
    del interfaces[1:]
    assert manager.probe() == {"usb_connected": False, "usb_device": None}
    assert manager.usb_connection_id() is None


def test_usb_setup_detects_missing_mac_sdk_without_launching_an_installer(tmp_path, monkeypatch):
    commands = []

    def run(args, **kwargs):
        commands.append(args)
        if args[0] == "/usr/bin/xcrun":
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr("dayvault.sources.usb_source.platform.system", lambda: "Darwin")
    monkeypatch.setattr("dayvault.sources.usb_source.subprocess.run", run)
    manager = UsbPhotosManager(bin_dir=tmp_path / "bin")
    assert manager.setup_issue() == USB_TOOLCHAIN_MESSAGE
    assert commands == [
        ["/usr/bin/xcode-select", "-p"], ["/usr/bin/xcrun", "--sdk", "macosx", "--find", "swiftc"],
    ]
    with pytest.raises(UsbError, match="xcode-select --install"):
        manager._ensure_helper_binary()
    assert not manager.bin_dir.exists()


def test_usb_setup_uses_existing_helper_without_requiring_compiler(tmp_path, monkeypatch):
    from dayvault.sources.usb_source import _USB_HELPER_SWIFT

    monkeypatch.setattr("dayvault.sources.usb_source.platform.system", lambda: "Darwin")
    manager = UsbPhotosManager(bin_dir=tmp_path)
    manager.helper_binary.touch()
    manager.helper_binary.chmod(0o700)
    manager._helper_hash_file.write_text(hashlib.sha256(_USB_HELPER_SWIFT.encode()).hexdigest())
    monkeypatch.setattr(manager, "_swift_compiler", lambda: pytest.fail("looked up a compiler"))
    assert manager.setup_issue() is None
    assert manager._ensure_helper_binary() == manager.helper_binary


def test_settings_accepts_usb_source(tmp_path: Path):
    assert "usb" in MEDIA_SOURCES
    meta_values = {opt["value"] for opt in _options_metadata()["media_sources"]}
    assert "usb" in meta_values

    store = SettingsStore(tmp_path / "settings.json")
    updated = store.update({"media_source": "usb"})
    assert updated["media_source"] == "usb"
    assert updated["media_source_chosen"] is True


@pytest.mark.parametrize(
    ("error", "message"),
    [("no_device", "Plug in iPhone"), ("timeout", "Image Capture timed out")],
)
async def test_coordinator_usb_connection_required(tmp_path: Path, error: str, message: str):
    tracker = UploadTracker(tmp_path / "dayvault.db")
    store = SettingsStore(tmp_path / "settings.json")
    store.update({"media_source": "usb", "dry_run": True})

    usb_mgr = UsbPhotosManager(
        bin_dir=tmp_path / "bin",
        helper_runner=lambda args, t: {"ok": False, "error": error, "message": message},
    )
    engine = DayVaultEngine(tracker=tracker, staging_dir=tmp_path / "staging", usb_factory=lambda: usb_mgr)

    with pytest.raises(UsbConnectionRequired):
        await engine.ensure_usb()

    coord = SyncCoordinator(engine=engine, settings=store, tracker=tracker, events=EventBus())
    snap = await coord.request_start(trigger="manual")
    await coord.wait()
    final = coord.snapshot()
    assert final["state"] == "failed"
    assert final["auth_required"] == "usb"
    assert message in (final["last_error"] or "")
    assert snap is not None


async def test_dashboard_probes_usb_before_sync_and_refreshes_after_unplug(tmp_path: Path, monkeypatch):
    tracker = UploadTracker(tmp_path / "dayvault.db")
    store = SettingsStore(tmp_path / "settings.json")
    store.update({"media_source": "usb"})
    manager = UsbPhotosManager()
    engine = DayVaultEngine(tracker, tmp_path, usb_factory=lambda: manager)
    app = WebApp(
        tracker=tracker, settings=store, events=EventBus(), coordinator=None,
        monitor=None, staging_dir=tmp_path, engine=engine,
    )
    started = asyncio.Event()
    unblock = asyncio.Event()
    loop = asyncio.get_running_loop()
    plugged_in = True

    def probe():
        loop.call_soon_threadsafe(started.set)
        asyncio.run_coroutine_threadsafe(unblock.wait(), loop).result(2)
        return {"usb_connected": plugged_in, "usb_device": "iPhone" if plugged_in else None}

    monkeypatch.setattr(manager, "probe", probe)
    monkeypatch.setattr(manager, "setup_issue", lambda: USB_TOOLCHAIN_MESSAGE)
    assert app.usb_status()["usb_checking"]
    await asyncio.wait_for(started.wait(), timeout=2)
    assert app.usb_status()["usb_checking"]
    unblock.set()

    async def wait_for_status(connected):
        for _ in range(100):
            if app.usb_status()["usb_connected"] is connected:
                return
            await asyncio.sleep(0.01)
        pytest.fail("USB presence did not refresh")

    await wait_for_status(True)
    assert app.usb_status()["usb_setup_error"] == USB_TOOLCHAIN_MESSAGE
    assert not engine.status()["usb_connected"]
    plugged_in = False
    with app._usb_status_lock:
        app._usb_status_at -= 4
    await wait_for_status(False)
    tracker.close()


@pytest.mark.parametrize("trigger", ["manual", "realtime", USB_PLUG_IN_TRIGGER])
async def test_usb_sync_forces_inline_preview_verifies_delivery_and_cleans_staging(
    tmp_path: Path, trigger: str, monkeypatch,
):
    tracker = UploadTracker(tmp_path / "dayvault.db")
    store = SettingsStore(tmp_path / "settings.json")
    store.update({
        "media_source": "usb", "upload_mode": "document", "verify_after_upload": False,
        "battery_pause_enabled": False, "storage_safety_margin_mb": 100, "notifications_enabled": False,
        "auto_sync_enabled": True, "max_retries": 0,
    })
    catalog = {**_sample_catalog(), "device_id": "test-device"}
    image = BytesIO()
    Image.new("RGB", (40, 24), "green").save(image, format="PNG")
    contents = {"usb-1": image.getvalue(), "usb-2": b"test MOV bytes"}
    video_preview = b"test inline MP4 bytes"
    staging = tmp_path / "staging"
    calls = []

    def convert_heic(path, directory):
        target = directory / f"{path.stem}_preview.jpg"
        with Image.open(path) as still:
            still.save(target, "JPEG")
        return target

    def convert_video(path, directory):
        target = directory / f"{path.stem}_tg.mp4"
        target.write_bytes(video_preview)
        return target

    monkeypatch.setattr("dayvault.uploader._convert_heic_to_jpeg", convert_heic)
    monkeypatch.setattr("dayvault.icloud._convert_mov_to_mp4", convert_video)
    monkeypatch.setattr("dayvault.icloud.get_video_display_dimensions_and_duration", lambda _: (40, 24, 1))
    monkeypatch.setattr("dayvault.icloud.generate_video_thumbnail", lambda *_: None)

    def runner(args, timeout):
        calls.append(args[0])
        if args[0] == "list":
            return catalog
        assert args[args.index("--device") + 1] == "test-device"
        item_id = args[args.index("--id") + 1]
        filename = next(item["filename"] for item in catalog["items"] if item["id"] == item_id)
        path = Path(args[args.index("--out") + 1]) / filename
        path.write_bytes(contents[item_id])
        return {"ok": True, "path": str(path)}

    class Telegram:
        def __init__(self):
            self.client = self
            self.sent = {}

        async def connect(self):
            return True

        async def disconnect(self):
            pass

        async def get_me(self):
            return SimpleNamespace(first_name="Test account")

        def is_connected(self):
            return True

        async def send_file(self, peer, path, **kwargs):
            assert peer == "me"
            assert kwargs["force_document"] is False
            assert path.parent == staging
            msg_id = len(self.sent) + 1
            date = datetime.now(timezone.utc)
            if kwargs["supports_streaming"]:
                assert path.suffix == ".mp4"
                assert isinstance(kwargs["attributes"][0], types.DocumentAttributeVideo)
                data = path.read_bytes()
                media = types.MessageMediaDocument(document=types.Document(
                    id=msg_id, access_hash=0, file_reference=b"", date=date,
                    mime_type="video/mp4", size=len(data), dc_id=1, attributes=kwargs["attributes"],
                ))
            else:
                assert path.suffix == ".jpg"
                delivered = BytesIO()
                with Image.open(path) as still:
                    still.save(delivered, "JPEG", quality=60)
                data = delivered.getvalue()
                assert data != path.read_bytes()
                media = types.MessageMediaPhoto(photo=types.Photo(
                    id=msg_id, access_hash=0, file_reference=b"", date=date,
                    sizes=[types.PhotoSize(type="x", w=40, h=24, size=len(data))], dc_id=1,
                ))
            self.sent[msg_id] = data
            return SimpleNamespace(id=msg_id, media=media)

        async def download_media(self, message, file):
            assert len(list(staging.glob("transient_*"))) == 2
            Path(file).write_bytes(self.sent[message.id])
            return file

    telegram = Telegram()
    engine = DayVaultEngine(
        tracker, staging, client_factory=lambda: telegram,
        usb_factory=lambda: UsbPhotosManager(helper_runner=runner),
    )
    coordinator = SyncCoordinator(engine=engine, settings=store, tracker=tracker, events=EventBus())
    await coordinator.request_start(trigger=trigger)
    await coordinator.wait()

    assert calls == ["list", "download", "download"]
    assert coordinator.snapshot()["items_uploaded"] == 2
    for item_id, payload in contents.items():
        row, = tracker.get_uploads_by_uuid(f"usb:{item_id}")
        expected = hashlib.sha256(payload).hexdigest()
        delivered = telegram.sent[row["telegram_message_id"]]
        assert row["upload_mode"] == "preview"
        assert row["status"] == "verified_preview"
        assert row["source_sha256"] == expected
        assert row["downloaded_sha256"] == hashlib.sha256(delivered).hexdigest()
        assert row["integrity_match"] == 0
        assert row["recompression_detected"] == (item_id == "usb-1")
    assert not any(path.is_file() for path in staging.rglob("*"))
    assert not list(staging.glob("dayvault_usb_*"))
    if trigger == USB_PLUG_IN_TRIGGER:
        await coordinator.request_start(trigger=USB_PLUG_IN_TRIGGER)
        await coordinator.wait()
        assert calls == ["list", "download", "download", "list"]
        assert coordinator.snapshot()["items_uploaded"] == 0
        assert len(telegram.sent) == 2
    await engine.close()
    tracker.close()


def test_usb_stale_staging_is_reclaimed(tmp_path: Path):
    scratch = tmp_path / "dayvault_usb_previous"
    scratch.mkdir()
    (scratch / "video.MOV").write_bytes(b"unfinished transfer")
    legacy = tmp_path / "export.HEIC"
    legacy.write_bytes(b"unmanaged photo")
    monitor = SystemMonitor()
    assert monitor.staging_status(tmp_path)["transient_files"] == 1
    assert monitor.cleanup_transient_files(tmp_path, older_than_seconds=3600)["removed"] == 0
    assert monitor.emergency_cleanup(tmp_path)["removed"] == 1
    assert not scratch.exists()
    assert legacy.read_bytes() == b"unmanaged photo"


async def test_failed_usb_video_conversion_cannot_send_a_document(tmp_path: Path, monkeypatch):
    def runner(args, timeout):
        if args[0] == "list":
            return _sample_catalog()
        downloaded = Path(args[args.index("--out") + 1]) / "IMG_0002.MOV"
        downloaded.write_bytes(b"original")
        return {"ok": True, "path": str(downloaded)}

    def reject_upload(*args, **kwargs):
        pytest.fail("An unconverted MOV was sent to Telegram.")

    monkeypatch.setattr("dayvault.icloud._convert_mov_to_mp4", lambda path, directory: path)
    manager = UsbPhotosManager(helper_runner=runner)
    video, = manager.discover_media(media_type="videos")
    tracker = UploadTracker(tmp_path / "dayvault.db")
    staging = tmp_path / "staging"
    uploader = ICloudZeroStorageUploader(tracker, staging, upload_mode="document")
    telegram = SimpleNamespace(client=SimpleNamespace(send_file=reject_upload))

    with pytest.raises(ICloudError, match="playable Telegram preview"):
        await uploader.stream_and_upload(video, telegram)
    assert list(staging.iterdir()) == []
    tracker.close()
