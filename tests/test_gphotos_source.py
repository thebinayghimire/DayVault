"""
Tests for multi-source support and append-only Google Photos integration.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import stat
import threading
import time
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests

from dayvault.coordinator import (
    GooglePhotosReauthRequired,
    SyncCoordinator,
)
from dayvault.events import EventBus
from dayvault.icloud import ICloudMediaItem
from dayvault.settings import SettingsStore, SettingsValidationError
from dayvault.setup_wizard import run_setup_wizard
from dayvault.sources.base import MediaItem
from dayvault.sources.gphotos_source import (
    GooglePhotosAuthError,
    GooglePhotosCancelled,
    GooglePhotosManager,
    _parse_content_disposition_filename,
    _parse_rpc_item,
    _rpc_field,
)
from dayvault.tracker import UploadTracker
from dayvault.web_server import WebApp, WebServer


class _FakeDownload:
    def __init__(self, filename: str, payload: bytes):
        self.suggested_filename = filename
        self._payload = payload

    def save_as(self, path: str) -> None:
        Path(path).write_bytes(self._payload)


class _FakePage:
    def __init__(self, entries, downloads):
        self.url = "https://photos.google.com/"
        self._entries = entries
        self._downloads = downloads
        self._current_photo_id = None
        self.keyboard = self
        self.mouse = self

    def goto(self, url: str, **_kwargs) -> None:
        self.url = url
        if "/photo/" in url:
            self._current_photo_id = url.rsplit("/photo/", 1)[-1]

    def wait_for_timeout(self, _ms: int) -> None:
        pass

    def evaluate(self, _script: str):
        return list(self._entries)

    def wheel(self, _dx: int, _dy: int) -> None:
        pass

    def press(self, _key: str) -> None:
        pass

    @contextmanager
    def expect_download(self, timeout: int = 0):
        del timeout
        filename, payload = self._downloads[self._current_photo_id]

        class _Holder:
            value = _FakeDownload(filename, payload)

        yield _Holder()

    def close(self) -> None:
        pass


class _FakeContext:
    def __init__(self, entries, downloads):
        self._entries = entries
        self._downloads = downloads
        self.pages = []

    def new_page(self):
        return _FakePage(self._entries, self._downloads)

    def close(self) -> None:
        pass


def test_gphotos_auth_fails_without_profile(tmp_path):
    mgr = GooglePhotosManager(session_dir=tmp_path / "gphotos")
    try:
        with pytest.raises(GooglePhotosAuthError):
            mgr.authenticate(interactive=False)
    finally:
        mgr.close()


def test_gphotos_profile_requires_google_account_cookie(tmp_path):
    import sqlite3

    session_dir = tmp_path / "gphotos"
    mgr = GooglePhotosManager(session_dir=session_dir)
    cookies_db = session_dir / "profile" / "Default" / "Cookies"
    cookies_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(cookies_db)
    try:
        conn.execute(
            "CREATE TABLE cookies (host_key TEXT, name TEXT)"
        )
        conn.execute(
            "INSERT INTO cookies VALUES ('.google.com', 'NID')"
        )
        conn.commit()
    finally:
        conn.close()
    assert mgr._profile_has_cookies() is False

    conn = sqlite3.connect(cookies_db)
    try:
        conn.execute(
            "INSERT INTO cookies VALUES ('.google.com', 'SID')"
        )
        conn.commit()
    finally:
        conn.close()
    assert mgr._profile_has_cookies() is True
    mgr.close()


def test_gphotos_prepare_profile_reclaims_stale_singleton_lock(tmp_path):
    session_dir = tmp_path / "gphotos"
    mgr = GooglePhotosManager(session_dir=session_dir)
    profile = session_dir / "profile"
    lock = profile / "SingletonLock"
    socket = profile / "SingletonSocket"
    cookie = profile / "SingletonCookie"
    lock.symlink_to("test-host-999999")
    socket.symlink_to("/tmp/dayvault-missing-socket")
    cookie.symlink_to("12345")
    try:
        mgr._prepare_profile_dir()
        assert not lock.is_symlink()
        assert not socket.is_symlink()
        assert not cookie.is_symlink()
    finally:
        mgr.close()


def test_gphotos_interactive_auth_closes_browser_after_confirming_library(tmp_path):
    class Page:
        url = "https://accounts.google.com/"

        def goto(self, *_args, **_kwargs):
            pass

        def bring_to_front(self):
            pass

        def is_closed(self):
            return False

        def wait_for_timeout(self, delay):
            waits.append(delay)
            self.url = "https://photos.google.com/"

        def evaluate(self, expression):
            if "navigator.userAgent" in expression:
                return "Test browser"
            checks.append(expression)
            return True

    class Context:
        pages = [Page()]

        def close(self):
            closed.append(True)

    waits, checks, closed = [], [], []
    mgr = GooglePhotosManager(session_dir=tmp_path / "gphotos", driver_factory=Context)
    try:
        assert mgr.authenticate(interactive=True)
        assert mgr.is_authenticated
        assert waits == [500, 500]
        assert len(checks) == 2
        assert closed == [True]
        assert mgr._context is None
    finally:
        mgr.close()


def test_gphotos_interactive_auth_fails_when_window_closed(tmp_path):
    class _ClosedPage:
        def is_closed(self):
            return True

        def bring_to_front(self):
            pass

        def goto(self, *_args, **_kwargs):
            pass

    class _Context:
        pages = [_ClosedPage()]

        def new_page(self):
            return _ClosedPage()

        def close(self):
            pass

    mgr = GooglePhotosManager(
        session_dir=tmp_path / "gphotos",
        driver_factory=lambda: _Context(),
    )
    try:
        with pytest.raises(GooglePhotosAuthError, match="closed before completing"):
            mgr.authenticate(interactive=True, timeout_seconds=30)
        assert mgr._context is None
    finally:
        mgr.close()


def test_gphotos_discover_and_stream_append_only(tmp_path):
    entries = [
        {"id": "AF1QipNew1", "href": "./photo/AF1QipNew1", "label": "Photo - Dec 26, 2026, 4:15:02 PM"},
        {"id": "AF1QipVid1", "href": "./photo/AF1QipVid1", "label": "Video - Dec 25, 2026, 1:10:00 PM"},
        {"id": "AF1QipOld1", "href": "./photo/AF1QipOld1", "label": "Photo - Dec 20, 2026, 9:00:00 AM"},
    ]
    payload = b"original-google-photo-bytes"
    downloads = {
        "AF1QipNew1": ("PXL_20261226_161502.jpg", payload),
    }

    tracker = UploadTracker(tmp_path / "dayvault.db")
    tracker.record_upload(
        uuid="gphotos:AF1QipOld1",
        original_filename="old.jpg",
        media_type="photo",
        format="JPG",
        capture_date="2026-12-20T09:00:00+00:00",
        original_filesize=123,
        source_sha256="a" * 64,
        status="uploaded",
        source_provider="gphotos",
        source_item_id="AF1QipOld1",
    )
    # Item that was later deleted from Google Photos must stay in DayVault tracker!
    tracker.record_upload(
        uuid="gphotos:AF1QipDeletedUpstream",
        original_filename="deleted_upstream.jpg",
        media_type="photo",
        format="JPG",
        capture_date="2026-12-19T09:00:00+00:00",
        original_filesize=456,
        source_sha256="b" * 64,
        status="uploaded",
        source_provider="gphotos",
        source_item_id="AF1QipDeletedUpstream",
    )

    mgr = GooglePhotosManager(
        session_dir=tmp_path / "gphotos",
        driver_factory=lambda: _FakeContext(entries, downloads),
    )
    try:
        items = mgr.discover_new_media(tracker, media_type="all")
        ids = [item.id for item in items]
        assert ids == ["gphotos:AF1QipNew1", "gphotos:AF1QipVid1"]
        assert items[0].source_provider == "gphotos"
        assert items[0].is_video is False
        assert items[1].is_video is True

        # Photos-only filter
        photo_only = mgr.discover_new_media(tracker, media_type="photos")
        assert [item.id for item in photo_only] == ["gphotos:AF1QipNew1"]

        # Stream original file and verify SHA-256 + updated real filename
        dest = tmp_path / "staging" / "transient_test"
        sha = mgr.stream_item_to_file(items[0], dest)
        assert sha == hashlib.sha256(payload).hexdigest()
        assert items[0].filename == "PXL_20261226_161502.jpg"
        assert items[0].size == len(payload)

        # Upstream-deleted record is STILL preserved in DayVault (append-only)
        assert tracker.is_uploaded(uuid="gphotos:AF1QipDeletedUpstream") is True
    finally:
        mgr.close()


def test_gphotos_stream_uses_more_options_menu_and_falls_back_to_shortcut(tmp_path):
    payload = b"menu-download-bytes"
    clicked = []

    class _MenuLocator:
        def __init__(self, selector: str):
            self.selector = selector
            self.first = self

        def click(self, **_kwargs):
            clicked.append(self.selector)

    class _MenuPage:
        url = "https://photos.google.com/photo/AF1QipMenu1"

        def __init__(self):
            self.keyboard = self

        def goto(self, url: str, **_kwargs):
            self.url = url

        def wait_for_selector(self, _sel: str, **_kwargs):
            pass

        def wait_for_timeout(self, _ms: int):
            pass

        def locator(self, selector: str):
            return _MenuLocator(selector)

        def press(self, _key: str):
            pass

        @contextmanager
        def expect_download(self, timeout: int = 0):
            del timeout

            class _Holder:
                value = _FakeDownload("IMG_MENU.JPG", payload)

            yield _Holder()

        def close(self):
            pass

    class _MenuCtx:
        def new_page(self):
            return _MenuPage()

        def close(self):
            pass

    mgr = GooglePhotosManager(
        session_dir=tmp_path / "gphotos",
        driver_factory=lambda: _MenuCtx(),
    )
    try:
        item = MediaItem(
            id="gphotos:AF1QipMenu1",
            filename="fallback.jpg",
            size=0,
            created=None,
            item_type="image",
            is_video=False,
            asset=None,
            source_provider="gphotos",
            source_item_id="AF1QipMenu1",
        )
        dest = tmp_path / "staging" / "transient_menu"
        sha = mgr.stream_item_to_file(item, dest)
        assert sha == hashlib.sha256(payload).hexdigest()
        assert item.filename == "IMG_MENU.JPG"
        assert '[aria-label="More options"]' in clicked
        assert '[role="menuitem"]:has-text("Download"), [aria-label="Download"]' in clicked
    finally:
        mgr.close()


def test_gphotos_rpc_discovery_filters_paginates_and_stops_on_known(tmp_path):
    photo_new = [
        "AF1QipPhotoNew",
        ["https://photos.fife.usercontent.google.com/pw/photoNew", 4032, 3024],
        2000,
        "dedup1",
        0,
        2000,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    ]
    video_new = [
        "AF1QipVideoNew",
        ["https://photos.fife.usercontent.google.com/pw/videoNew", 1920, 1080],
        3000,
        "dedup2",
        0,
        3000,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        {"76647426": [1500, None, 1920, 1080]},
    ]
    photo_known = [
        "AF1QipKnown",
        ["https://photos.fife.usercontent.google.com/pw/known", 100, 100],
        1000,
        "dedup3",
        0,
        1000,
        None,
    ]
    calls = []

    def fake_rpc(rpcid, data):
        calls.append((rpcid, data))
        token = data[2]
        if token is None:
            return [[photo_new, video_new], "next-token", None]
        return [[photo_known], None, None]

    mgr = GooglePhotosManager(session_dir=tmp_path / "gphotos")
    try:
        with patch.object(mgr, "_prepare_http_session", return_value=object()), patch.object(
            mgr, "_rpc", side_effect=fake_rpc
        ):
            items = mgr.discover_media(media_type="all")
            assert [item.id for item in items] == [
                "gphotos:AF1QipPhotoNew",
                "gphotos:AF1QipVideoNew",
                "gphotos:AF1QipKnown",
            ]
            assert items[0].is_video is False
            assert items[0].asset["thumbnail_url"].endswith("/photoNew")
            assert items[0].created == datetime(1970, 1, 1, 0, 0, 2, tzinfo=timezone.utc)
            assert items[1].is_video is True
            assert items[1].item_type == "video"
            assert len(calls) == 2
            assert calls[0][0] == "EzkLib"
            assert calls[0][1] == ["", [[4, "ra", 0, 0]], None]
            assert calls[1][1] == ["", [[4, "ra", 0, 0]], "next-token"]

            calls.clear()
            videos = mgr.discover_media(media_type="videos")
            assert [item.id for item in videos] == ["gphotos:AF1QipVideoNew"]

            calls.clear()
            limited = mgr.discover_media(media_type="all", limit=1)
            assert [item.id for item in limited] == ["gphotos:AF1QipPhotoNew"]
            assert len(calls) == 1

            calls.clear()
            # 15 consecutive known items (default streak) stops before requesting another page.
            known_items = [
                [
                    f"AF1QipKnown{i}",
                    [f"https://photos.fife.usercontent.google.com/pw/known{i}", 100, 100],
                    1000 - i,
                    f"dedup-{i}",
                    0,
                    1000,
                    None,
                ]
                for i in range(15)
            ]
            known_ids = {f"gphotos:AF1QipKnown{i}" for i in range(15)}

            def stop_rpc(rpcid, data):
                calls.append((rpcid, data))
                return [[photo_new] + known_items, "should-not-follow", None]

            with patch.object(mgr, "_rpc", side_effect=stop_rpc):
                incremental = mgr.discover_media(
                    media_type="all",
                    known_ids=known_ids,
                )
            assert [item.id for item in incremental] == ["gphotos:AF1QipPhotoNew"]
            assert len(calls) == 1
    finally:
        mgr.close()


class _DirectResponse:
    def __init__(
        self,
        chunks,
        *,
        status_code: int = 200,
        headers=None,
        url: str = "https://photos.fife.usercontent.google.com/download",
    ):
        self._chunks = list(chunks)
        self.status_code = status_code
        self.headers = headers or {}
        self.url = url
        self.closed = False

    def iter_content(self, chunk_size: int = 1):
        del chunk_size
        for chunk in self._chunks:
            yield chunk

    def close(self) -> None:
        self.closed = True


class _DirectSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.urls = []
        self.closed = False

    def get(self, url, **_kwargs):
        self.urls.append(url)
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def close(self) -> None:
        self.closed = True


def test_gphotos_direct_http_stream_progress_sha_and_permissions(tmp_path):
    payload = b"direct-http-streamed-photo-bytes" * 40
    response = _DirectResponse(
        [payload[:100], payload[100:500], payload[500:]],
        headers={
            "Content-Length": str(len(payload)),
            "Content-Type": "image/jpeg",
            "Content-Disposition": 'attachment;filename="PXL_20261226_161502.jpg"',
        },
    )
    session = _DirectSession([response])
    progress = []
    mgr = GooglePhotosManager(session_dir=tmp_path / "gphotos")
    item = MediaItem(
        id="gphotos:AF1QipDirectPhoto",
        filename="fallback.jpg",
        size=0,
        created=None,
        item_type="image",
        is_video=False,
        asset={
            "photo_id": "AF1QipDirectPhoto",
            "thumbnail_url": "https://photos.fife.usercontent.google.com/pw/directPhoto",
        },
        source_provider="gphotos",
        source_item_id="AF1QipDirectPhoto",
    )
    dest = tmp_path / "staging" / "transient_direct"
    try:
        with patch.object(mgr, "_prepare_http_session", return_value=session), patch.object(
            mgr, "_rpc", side_effect=AssertionError("RPC should not be needed")
        ):
            sha = mgr.stream_item_to_file(
                item,
                dest,
                chunk_size=128,
                progress_callback=progress.append,
                should_cancel=lambda: False,
            )
    finally:
        mgr.close()

    assert sha == hashlib.sha256(payload).hexdigest()
    assert dest.read_bytes() == payload
    assert item.filename == "PXL_20261226_161502.jpg"
    assert item.size == len(payload)
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert session.urls == [
        "https://photos.fife.usercontent.google.com/pw/directPhoto=s0-d-I"
    ]
    assert response.closed is True
    assert progress[0]["stage"] == "downloading"
    assert progress[0]["bytes_transferred"] == 0
    downloading = [p for p in progress if p["stage"] == "downloading"]
    assert len(downloading) >= 3
    assert downloading[-1]["bytes_transferred"] == len(payload)
    assert downloading[-1]["percent"] == 100.0
    assert progress[-1]["stage"] == "download_complete"
    assert progress[-1]["total_bytes"] == len(payload)


def test_gphotos_direct_http_uses_video_suffix_and_rpc_fallback(tmp_path):
    payload = b"video-bytes"
    first = _DirectResponse([], status_code=403)
    second = _DirectResponse([], status_code=403)
    third = _DirectResponse(
        [payload],
        headers={
            "Content-Length": str(len(payload)),
            "Content-Type": "video/quicktime",
            "Content-Disposition": 'attachment;filename="IMG_1470.MOV"',
        },
    )
    session1 = _DirectSession([first, second])
    session2 = _DirectSession([third])
    rpc_calls = []

    def fake_rpc(rpcid, data):
        rpc_calls.append((rpcid, data))
        assert rpcid == "VrseUb"
        return [
            [data[0], ["https://photos.fife.usercontent.google.com/pw/rpcVideo", 100, 100]],
            None,
        ]

    mgr = GooglePhotosManager(session_dir=tmp_path / "gphotos")
    item = MediaItem(
        id="gphotos:AF1QipVideo",
        filename="fallback.mp4",
        size=0,
        created=None,
        item_type="video",
        is_video=True,
        asset={
            "photo_id": "AF1QipVideo",
            "thumbnail_url": "https://photos.fife.usercontent.google.com/pw/videoThumb",
        },
        source_provider="gphotos",
        source_item_id="AF1QipVideo",
    )
    dest = tmp_path / "staging" / "transient_video"

    def fake_prepare(force_refresh=False):
        return session2 if force_refresh else session1

    try:
        with patch.object(
            mgr, "_prepare_http_session", side_effect=fake_prepare
        ), patch.object(mgr, "_rpc", side_effect=fake_rpc):
            sha = mgr.stream_item_to_file(item, dest, should_cancel=lambda: False)
    finally:
        mgr.close()

    assert sha == hashlib.sha256(payload).hexdigest()
    assert dest.read_bytes() == payload
    assert item.filename == "IMG_1470.MOV"
    assert item.size == len(payload)
    assert session1.urls == [
        "https://photos.fife.usercontent.google.com/pw/videoThumb=dv",
        "https://photos.fife.usercontent.google.com/pw/rpcVideo=dv",
    ]
    assert session2.urls == [
        "https://photos.fife.usercontent.google.com/pw/rpcVideo=dv"
    ]
    assert len(rpc_calls) == 2
    assert first.closed is True
    assert second.closed is True
    assert third.closed is True


def test_gphotos_direct_http_cancellation_cleans_partial_file(tmp_path):
    payload = b"0123456789" * 20
    response = _DirectResponse(
        [payload[:50], payload[50:100], payload[100:]],
        headers={
            "Content-Length": str(len(payload)),
            "Content-Type": "image/jpeg",
            "Content-Disposition": 'attachment;filename="cancel.jpg"',
        },
    )
    session = _DirectSession([response])
    cancelled = {"flag": False}
    progress = []

    def on_progress(payload_dict):
        progress.append(payload_dict)
        if payload_dict.get("bytes_transferred", 0) > 0:
            cancelled["flag"] = True

    mgr = GooglePhotosManager(session_dir=tmp_path / "gphotos")
    item = MediaItem(
        id="gphotos:AF1QipCancel",
        filename="cancel.jpg",
        size=len(payload),
        created=None,
        item_type="image",
        is_video=False,
        asset={
            "photo_id": "AF1QipCancel",
            "thumbnail_url": "https://photos.fife.usercontent.google.com/pw/cancel",
        },
        source_provider="gphotos",
        source_item_id="AF1QipCancel",
    )
    dest = tmp_path / "staging" / "transient_cancel"
    try:
        with patch.object(mgr, "_prepare_http_session", return_value=session):
            with pytest.raises(GooglePhotosCancelled):
                mgr.stream_item_to_file(
                    item,
                    dest,
                    progress_callback=on_progress,
                    should_cancel=lambda: cancelled["flag"],
                )
    finally:
        mgr.close()

    assert dest.exists() is False
    assert response.closed is True
    assert any(
        p.get("stage") == "downloading" and p.get("bytes_transferred", 0) > 0
        for p in progress
    )
    assert all(p.get("stage") != "download_complete" for p in progress)


def test_gphotos_direct_http_retries_transient_failure_and_refreshes_cookie(tmp_path):
    payload = b"retry-success-bytes"
    session1 = _DirectSession([requests.ConnectionError("connection reset")])
    session2 = _DirectSession(
        [
            _DirectResponse(
                [payload],
                headers={
                    "Content-Length": str(len(payload)),
                    "Content-Type": "image/jpeg",
                    "Content-Disposition": 'attachment;filename="retry.jpg"',
                },
            )
        ]
    )
    prepare_calls = []

    def fake_prepare(force_refresh=False):
        prepare_calls.append(force_refresh)
        return session2 if force_refresh else session1

    rpc_calls = []

    def fake_rpc(rpcid, data):
        rpc_calls.append(rpcid)
        return [
            [data[0], ["https://photos.fife.usercontent.google.com/pw/thumb"]],
            "https://photos.fife.usercontent.google.com/pw/rpc-download=s0-d-I",
        ]

    mgr = GooglePhotosManager(session_dir=tmp_path / "gphotos")
    item = MediaItem(
        id="gphotos:AF1QipRetry",
        filename="retry.jpg",
        size=0,
        created=None,
        item_type="image",
        is_video=False,
        asset={"photo_id": "AF1QipRetry"},
        source_provider="gphotos",
        source_item_id="AF1QipRetry",
    )
    dest = tmp_path / "staging" / "transient_retry"
    try:
        with patch.object(
            mgr, "_prepare_http_session", side_effect=fake_prepare
        ), patch.object(mgr, "_rpc", side_effect=fake_rpc):
            sha = mgr.stream_item_to_file(item, dest, should_cancel=lambda: False)
    finally:
        mgr.close()

    assert sha == hashlib.sha256(payload).hexdigest()
    assert dest.read_bytes() == payload
    assert session1.urls == [
        "https://photos.fife.usercontent.google.com/pw/rpc-download=s0-d-I"
    ]
    assert session2.urls == [
        "https://photos.fife.usercontent.google.com/pw/rpc-download=s0-d-I"
    ]
    assert rpc_calls == ["VrseUb", "VrseUb"]
    assert True in prepare_calls


def test_gphotos_prepare_http_session_builds_cookies_and_resets(tmp_path):
    class _CookieContext:
        def cookies(self):
            return [
                {"name": "SID", "value": "sid-value", "domain": ".google.com", "path": "/"},
                {"name": "HSID", "value": "hsid-value", "domain": "photos.google.com", "path": "/"},
            ]

    mgr = GooglePhotosManager(session_dir=tmp_path / "gphotos")
    mgr._driver_factory = lambda: _CookieContext()
    try:
        session = mgr._prepare_http_session()
        assert session is not None
        names = {cookie.name: cookie.value for cookie in session.cookies}
        assert names["SID"] == "sid-value"
        assert names["HSID"] == "hsid-value"
        assert "Mozilla" in session.headers["User-Agent"]
        assert mgr._prepare_http_session() is session

        mgr._rpc_config = {"SNlM0e": "old-token"}
        mgr._rpc_config_time = 123.0
        refreshed = mgr._prepare_http_session(force_refresh=True)
        assert refreshed is not None and refreshed is not session
        assert mgr._rpc_config is None
        assert mgr._rpc_config_time == 0.0

        mgr._rpc_config = {"SNlM0e": "stale"}
        mgr._rpc_config_time = 456.0
        mgr._reset_http_session()
        assert mgr._http_session is None
        assert mgr._rpc_config is None
        assert mgr._rpc_config_time == 0.0
    finally:
        mgr.close()


def test_gphotos_parse_content_disposition_filename_variants():
    assert (
        _parse_content_disposition_filename('attachment;filename="IMG_0689.JPG"')
        == "IMG_0689.JPG"
    )
    assert (
        _parse_content_disposition_filename(
            "attachment; filename*=UTF-8''My%20Photo%20%E2%9C%93.jpg"
        )
        == "My Photo ✓.jpg"
    )
    assert _parse_content_disposition_filename("attachment; filename=plain.jpg") == "plain.jpg"
    assert _parse_content_disposition_filename("") is None


def test_gphotos_rpc_field_reads_sparse_folded_tail():
    # Google batchexecute responses put high-numbered fields in a trailing dict
    # keyed by the 1-based field number instead of padding the main list.
    sparse = [
        "AF1QipVideo",
        ["https://photos.fife.usercontent.google.com/pw/thumb", 1080, 1920],
        None,
        None,
        {"11": "", "13": "https://lh3.googleusercontent.com/pw/videoThumb"},
    ]
    assert _rpc_field(sparse, 0) == "AF1QipVideo"
    assert _rpc_field(sparse, 1)[0].endswith("/thumb")
    assert _rpc_field(sparse, 12) == "https://lh3.googleusercontent.com/pw/videoThumb"
    assert _rpc_field(sparse, 2) is None
    assert _rpc_field(sparse, 99, "missing") == "missing"
    assert _rpc_field(None, 0) is None


def test_gphotos_parse_rpc_item_handles_sparse_and_invalid_records():
    sparse_video = [
        "AF1QipSparseVideo",
        ["https://photos.fife.usercontent.google.com/pw/thumb", 1920, 1080],
        1700000000000,
        "dedup",
        0,
        1700000005000,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        {"76647426": [7766, None, 360, 640]},
    ]
    parsed = _parse_rpc_item(sparse_video)
    assert parsed["id"] == "AF1QipSparseVideo"
    assert parsed["is_video"] is True
    assert parsed["thumbnail_url"].endswith("/thumb")
    assert parsed["created"] == datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc)
    assert _parse_rpc_item([]) is None
    assert _parse_rpc_item(["", ["https://thumb"], 1]) is None
    assert _parse_rpc_item(None) is None


def test_gphotos_resolve_video_url_from_folded_tail(tmp_path):
    mgr = GooglePhotosManager(session_dir=tmp_path / "gphotos")
    item = MediaItem(
        id="gphotos:AF1QipSparseVideo",
        filename="clip.mov",
        size=0,
        created=None,
        item_type="video",
        is_video=True,
        asset={"photo_id": "AF1QipSparseVideo"},
        source_provider="gphotos",
        source_item_id="AF1QipSparseVideo",
    )
    sparse_response = [
        ["AF1QipSparseVideo", ["https://photos.fife.usercontent.google.com/pw/thumb", 1920, 1080]],
        None,
        [[1], [2]],
        ["owner"],
        {"11": "", "13": "https://lh3.googleusercontent.com/pw/videoThumb=s220"},
    ]
    try:
        with patch.object(mgr, "_rpc", return_value=sparse_response) as rpc:
            url = mgr._resolve_download_url_via_rpc("AF1QipSparseVideo", item)
        assert url == "https://lh3.googleusercontent.com/pw/videoThumb=dv"
        rpc.assert_called_once_with("VrseUb", ["AF1QipSparseVideo", None, None, None, None])
    finally:
        mgr.close()


def test_settings_and_tracker_support_media_source(tmp_path):
    store = SettingsStore(path=tmp_path / "settings.json")
    assert store.get()["media_source"] == "icloud"

    updated = store.update({"media_source": "gphotos"})
    assert updated["media_source"] == "gphotos"
    assert updated["media_source_chosen"] is True

    updated_both = store.update({"media_source": "both"})
    assert updated_both["media_source"] == "both"

    with pytest.raises(SettingsValidationError):
        store.update({"media_source": "dropbox"})


async def test_coordinator_runs_both_sources(tmp_path):
    tracker = UploadTracker(tmp_path / "dayvault.db")
    settings = SettingsStore(path=tmp_path / "settings.json")
    settings.update(
        {
            "media_source": "both",
            "gphotos_sync_after": "2026-12-26T00:00:00+00:00",
            "battery_pause_enabled": False,
        }
    )
    events = EventBus()

    ic_item = ICloudMediaItem(
        id="ic-1",
        filename="IMG_0001.JPG",
        size=100,
        created=datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc),
        item_type="image",
        is_video=False,
        asset=None,
        source_provider="icloud",
        source_item_id="ic-1",
    )
    gp_item = MediaItem(
        id="gphotos:gp-1",
        filename="PXL_0001.jpg",
        size=200,
        created=datetime(2026, 12, 26, 11, 0, tzinfo=timezone.utc),
        item_type="image",
        is_video=False,
        asset=None,
        source_provider="gphotos",
        source_item_id="gp-1",
    )

    class _DualEngine:
        def __init__(self):
            self.uploaded = []
            self.released = 0

        async def ensure_telegram(self):
            return {"connected": True}

        async def ensure_icloud(self):
            return {"authenticated": True}

        async def ensure_gphotos(self):
            return {"authenticated": True}

        async def discover_media(self, _media_type):
            return [ic_item]

        async def discover_gphotos_media(self, _media_type):
            return [gp_item]

        async def upload_item(self, item, upload_mode, **_kwargs):
            self.uploaded.append((item.id, upload_mode))
            return {"status": "uploaded", "telegram_message_id": 1, "size_bytes": item.size}

        async def release_idle_resources(self):
            self.released += 1

        def status(self):
            return {"telegram_connected": True, "icloud_authenticated": True, "gphotos_authenticated": True}

    class _FakeMonitor:
        def snapshot(self):
            return {
                "power": {"available": True, "source": "AC", "battery_percent": 90, "low_power_mode": False},
                "network": "online",
                "disk": {"available": True, "free_bytes": 50 * 1024**3},
                "staging": {"size_bytes": 0, "state": "clean"},
            }

    (tmp_path / "staging").mkdir()
    engine = _DualEngine()
    coordinator = SyncCoordinator(
        engine=engine,
        tracker=tracker,
        settings=settings,
        events=events,
        monitor=_FakeMonitor(),
        staging_dir=tmp_path / "staging",
    )

    await coordinator.request_start(trigger="manual")
    await coordinator.wait()

    snap = coordinator.snapshot()
    assert snap["last_status"] == "completed"
    assert snap["items_uploaded"] == 2
    assert engine.released == 1
    assert {item_id for item_id, _ in engine.uploaded} == {"ic-1", "gphotos:gp-1"}


async def test_coordinator_reports_gphotos_auth_required(tmp_path):
    tracker = UploadTracker(tmp_path / "dayvault.db")
    settings = SettingsStore(path=tmp_path / "settings.json")
    settings.update({"media_source": "gphotos", "battery_pause_enabled": False})
    events = EventBus()

    class _MissingGPhotosEngine:
        async def ensure_telegram(self):
            return {"connected": True}

        async def ensure_gphotos(self):
            raise GooglePhotosReauthRequired("Google Photos login needed")

        def status(self):
            return {"telegram_connected": True, "gphotos_authenticated": False}

    class _FakeMonitor:
        def snapshot(self):
            return {
                "power": {"available": True, "source": "AC", "battery_percent": 90, "low_power_mode": False},
                "network": "online",
                "disk": {"available": True, "free_bytes": 50 * 1024**3},
                "staging": {"size_bytes": 0, "state": "clean"},
            }

    (tmp_path / "staging").mkdir()
    coordinator = SyncCoordinator(
        engine=_MissingGPhotosEngine(),
        tracker=tracker,
        settings=settings,
        events=events,
        monitor=_FakeMonitor(),
        staging_dir=tmp_path / "staging",
    )
    await coordinator.request_start(trigger="manual")
    await coordinator.wait()

    snap = coordinator.snapshot()
    assert snap["last_status"] == "failed"
    assert snap["auth_required"] == "gphotos"


def test_setup_wizard_can_choose_google_photos(tmp_path, monkeypatch):
    monkeypatch.setenv("DAYVAULT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    mock_gp = MagicMock()
    answers = iter(["2", "n", "y", "3"])

    with patch("dayvault.setup_wizard.enforce_session_permissions"), \
         patch("dayvault.setup_wizard.audit_session_permissions", return_value={"overall_secure": True}), \
         patch("dayvault.setup_wizard._check_existing_telegram", return_value={"username": "alice"}), \
         patch("dayvault.setup_wizard._check_existing_gphotos", return_value=False), \
         patch("dayvault.setup_wizard.GooglePhotosManager", return_value=mock_gp):
        code = run_setup_wizard(
            open_browser=False,
            choose_source=True,
            input_fn=lambda _p="": next(answers, ""),
        )

    assert code == 0
    mock_gp.authenticate.assert_called_once_with(interactive=True)
    assert SettingsStore().get()["media_source"] == "gphotos"


def test_web_sources_status_and_selection(tmp_path):
    tracker = UploadTracker(tmp_path / "dayvault.db")
    settings = SettingsStore(path=tmp_path / "settings.json")
    events = EventBus()

    class _FakeCoord:
        engine = None

        def snapshot(self):
            return {
                "state": "idle",
                "active": False,
                "engine": {"telegram_connected": True, "icloud_authenticated": False, "gphotos_authenticated": False},
            }

    class _FakeMonitor:
        def snapshot(self):
            return {
                "power": {"available": True, "source": "AC", "battery_percent": 90, "low_power_mode": False},
                "network": "online",
                "disk": {"available": True, "free_bytes": 50 * 1024**3},
                "staging": {"size_bytes": 0, "state": "clean"},
            }

    loop = asyncio.new_event_loop()
    (tmp_path / "staging").mkdir()
    app = WebApp(
        tracker=tracker,
        settings=settings,
        events=events,
        coordinator=_FakeCoord(),
        monitor=_FakeMonitor(),
        staging_dir=tmp_path / "staging",
        loop=loop,
    )
    server = WebServer(
        app,
        host="127.0.0.1",
        port=0,
        lock_path=tmp_path / "web.lock",
    )
    _host, port = server.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/api/sources/status") as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        assert payload["ok"] is True
        assert payload["media_source"] == "icloud"

        req = urllib.request.Request(
            f"{base}/api/settings",
            data=json.dumps({"media_source": "gphotos"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            updated = json.loads(resp.read().decode("utf-8"))
        assert updated["settings"]["media_source"] == "gphotos"

        with urllib.request.urlopen(f"{base}/api/sources/status") as resp:
            after = json.loads(resp.read().decode("utf-8"))
        assert after["media_source"] == "gphotos"
        assert after["gphotos_append_only"] is True
        assert after["gphotos_auth_in_progress"] is False
    finally:
        server.stop()
        loop.close()


def test_web_gphotos_connect_starts_auth_and_deduplicates(tmp_path):
    tracker = UploadTracker(tmp_path / "dayvault.db")
    settings = SettingsStore(path=tmp_path / "settings.json")
    events = EventBus()

    class _FakeCoord:
        engine = None

        def snapshot(self):
            return {
                "state": "idle",
                "active": False,
                "engine": {
                    "telegram_connected": True,
                    "icloud_authenticated": True,
                    "gphotos_authenticated": False,
                },
            }

    class _FakeMonitor:
        def snapshot(self):
            return {
                "power": {"available": True, "source": "AC", "battery_percent": 90, "low_power_mode": False},
                "network": "online",
                "disk": {"available": True, "free_bytes": 50 * 1024**3},
                "staging": {"size_bytes": 0, "state": "clean"},
            }

    loop = asyncio.new_event_loop()
    (tmp_path / "staging").mkdir()
    app = WebApp(
        tracker=tracker,
        settings=settings,
        events=events,
        coordinator=_FakeCoord(),
        monitor=_FakeMonitor(),
        staging_dir=tmp_path / "staging",
        loop=loop,
    )
    server = WebServer(app, host="127.0.0.1", port=0, lock_path=tmp_path / "web.lock")
    _host, port = server.start()
    started = threading.Event()
    release = threading.Event()
    calls = []

    class _FakeManager:
        def authenticate(self, interactive=False):
            calls.append(interactive)
            started.set()
            release.wait(5)
            return True

        def close(self):
            pass

    try:
        base = f"http://127.0.0.1:{port}"
        with patch("dayvault.sources.gphotos_source.GooglePhotosManager", _FakeManager):
            req = urllib.request.Request(
                f"{base}/api/gphotos/connect", data=b"", method="POST"
            )
            with urllib.request.urlopen(req) as resp:
                first = json.loads(resp.read().decode("utf-8"))
            assert first["ok"] is True
            assert first["already_running"] is False
            assert started.wait(2)

            with urllib.request.urlopen(f"{base}/api/sources/status") as resp:
                status = json.loads(resp.read().decode("utf-8"))
            assert status["gphotos_auth_in_progress"] is True

            req2 = urllib.request.Request(
                f"{base}/api/gphotos/connect", data=b"", method="POST"
            )
            with urllib.request.urlopen(req2) as resp:
                second = json.loads(resp.read().decode("utf-8"))
            assert second["ok"] is True
            assert second["already_running"] is True
            assert calls == [True]

            release.set()
            deadline = time.time() + 5
            while app.gphotos_auth_in_progress() and time.time() < deadline:
                time.sleep(0.02)
            assert app.gphotos_auth_in_progress() is False
            completed = [
                event
                for event in events.recent(limit=20)
                if event.get("event_type") == "gphotos_auth_completed"
            ]
            assert completed
    finally:
        release.set()
        server.stop()
        loop.close()


def test_web_gphotos_connect_reuses_engine_manager(tmp_path):
    tracker = UploadTracker(tmp_path / "dayvault.db")
    settings = SettingsStore(path=tmp_path / "settings.json")
    events = EventBus()
    started = threading.Event()
    release = threading.Event()
    calls = []
    closed = []

    class _FakeManager:
        def authenticate(self, interactive=False):
            calls.append(interactive)
            started.set()
            release.wait(5)
            return True

        def close(self):
            closed.append(True)

    fake_manager = _FakeManager()

    class _FakeEngine:
        def get_gphotos_manager(self):
            return fake_manager

    class _FakeCoord:
        engine = _FakeEngine()

        def snapshot(self):
            return {
                "state": "idle",
                "active": False,
                "engine": {
                    "telegram_connected": True,
                    "icloud_authenticated": True,
                    "gphotos_authenticated": False,
                },
            }

    class _FakeMonitor:
        def snapshot(self):
            return {
                "power": {"available": True, "source": "AC", "battery_percent": 90, "low_power_mode": False},
                "network": "online",
                "disk": {"available": True, "free_bytes": 50 * 1024**3},
                "staging": {"size_bytes": 0, "state": "clean"},
            }

    loop = asyncio.new_event_loop()
    (tmp_path / "staging").mkdir()
    app = WebApp(
        tracker=tracker,
        settings=settings,
        events=events,
        coordinator=_FakeCoord(),
        monitor=_FakeMonitor(),
        staging_dir=tmp_path / "staging",
        engine=_FakeCoord.engine,
        loop=loop,
    )
    server = WebServer(app, host="127.0.0.1", port=0, lock_path=tmp_path / "web.lock")
    _host, port = server.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with patch(
            "dayvault.sources.gphotos_source.GooglePhotosManager",
            side_effect=AssertionError("should reuse engine manager"),
        ):
            req = urllib.request.Request(
                f"{base}/api/gphotos/connect", data=b"", method="POST"
            )
            with urllib.request.urlopen(req) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        assert payload["ok"] is True
        assert started.wait(2)
        release.set()
        deadline = time.time() + 5
        while app.gphotos_auth_in_progress() and time.time() < deadline:
            time.sleep(0.02)
        assert calls == [True]
        assert closed == []
        with urllib.request.urlopen(f"{base}/api/sources/status") as resp:
            status = json.loads(resp.read().decode("utf-8"))
        assert status["gphotos_auth_in_progress"] is False
        assert status["gphotos_auth_last_result"] == "completed"
    finally:
        release.set()
        server.stop()
        loop.close()


def test_gphotos_rpc_after_date_skips_newly_uploaded_old_photos_and_stops(tmp_path):
    # Simulates Google Photos mobile app uploading 2024/2025 photos today (upload_ts >= cutoff)
    # alongside a genuinely new photo taken after cutoff, followed by older uploads.
    cutoff = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
    ms_today = int(datetime(2026, 12, 27, 8, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    ms_2025 = int(datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    ms_new = int(datetime(2026, 12, 27, 7, 30, 0, tzinfo=timezone.utc).timestamp() * 1000)
    ms_old_upload = int(datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)

    old_taken_new_upload = [
        "AF1QipOldTakenUploadedToday",
        ["https://photos.fife.usercontent.google.com/pw/old1", 100, 100],
        ms_2025,
        "dedup1",
        0,
        ms_today,
        None,
    ]
    new_taken_new_upload = [
        "AF1QipBrandNew",
        ["https://photos.fife.usercontent.google.com/pw/new1", 100, 100],
        ms_new,
        "dedup2",
        0,
        ms_today - 1000,
        None,
    ]
    old_streak = [
        [
            f"AF1QipOlder{i}",
            [f"https://photos.fife.usercontent.google.com/pw/older{i}", 100, 100],
            ms_2025,
            f"dedup-older-{i}",
            0,
            ms_old_upload - i * 1000,
            None,
        ]
        for i in range(15)
    ]

    calls = []

    def fake_rpc(rpcid, data):
        calls.append(data[2])
        if data[2] is None:
            return [[old_taken_new_upload, new_taken_new_upload] + old_streak, "page-2-should-not-fetch", None]
        raise AssertionError("Should stop after older streak without fetching page 2")

    mgr = GooglePhotosManager(session_dir=tmp_path / "gphotos")
    try:
        with patch.object(mgr, "_prepare_http_session", return_value=object()), patch.object(
            mgr, "_rpc", side_effect=fake_rpc
        ):
            items = mgr.discover_media(media_type="all", after_date=cutoff)
            assert [item.id for item in items] == ["gphotos:AF1QipBrandNew"]
            assert calls == [None]
    finally:
        mgr.close()


async def test_coordinator_auto_sets_gphotos_cutoff_and_skips_older_photos(tmp_path):
    tracker = UploadTracker(tmp_path / "dayvault.db")
    settings = SettingsStore(path=tmp_path / "settings.json")
    settings.update({"media_source": "gphotos", "battery_pause_enabled": False})
    events = EventBus()

    old_gp = MediaItem(
        id="gphotos:old-2025",
        filename="IMG_2025.JPG",
        size=100,
        created=datetime(2025, 5, 1, 10, 0, tzinfo=timezone.utc),
        item_type="image",
        is_video=False,
        asset=None,
        source_provider="gphotos",
        source_item_id="old-2025",
    )
    future_gp = MediaItem(
        id="gphotos:new-future",
        filename="IMG_NEW.JPG",
        size=200,
        created=datetime(2099, 1, 1, 10, 0, tzinfo=timezone.utc),
        item_type="image",
        is_video=False,
        asset=None,
        source_provider="gphotos",
        source_item_id="new-future",
    )

    class _CutoffEngine:
        def __init__(self):
            self.uploaded = []
            self.received_after = None
            self.items = [old_gp, future_gp]

        async def ensure_telegram(self):
            return {"connected": True}

        async def ensure_gphotos(self):
            return {"authenticated": True}

        async def discover_gphotos_media(self, _media_type, after_date=None):
            self.received_after = after_date
            return self.items

        async def upload_item(self, item, upload_mode, **_kwargs):
            self.uploaded.append((item.id, upload_mode))
            return {"status": "uploaded", "telegram_message_id": 10, "size_bytes": item.size}

        async def release_idle_resources(self):
            pass

        def status(self):
            return {"telegram_connected": True, "gphotos_authenticated": True}

    class _FakeMonitor:
        def snapshot(self):
            return {
                "power": {"available": True, "source": "AC", "battery_percent": 90, "low_power_mode": False},
                "network": "online",
                "disk": {"available": True, "free_bytes": 50 * 1024**3},
                "staging": {"size_bytes": 0, "state": "clean"},
            }

    (tmp_path / "staging").mkdir()
    engine = _CutoffEngine()
    coordinator = SyncCoordinator(
        engine=engine,
        tracker=tracker,
        settings=settings,
        events=events,
        monitor=_FakeMonitor(),
        staging_dir=tmp_path / "staging",
    )

    await coordinator.request_start(trigger="manual")
    await coordinator.wait()

    snap = coordinator.snapshot()
    assert snap["last_status"] == "completed"
    assert engine.received_after is not None
    assert settings.get()["gphotos_sync_after"] != ""
    assert [item_id for item_id, _ in engine.uploaded] == ["gphotos:new-future"]

    engine.items = [old_gp]
    await coordinator.request_start(trigger="manual")
    await coordinator.wait()
    assert coordinator.snapshot()["items_uploaded"] == 0

    from dayvault.scheduler import Scheduler

    async def wait_for_automatic_start():
        while coordinator.snapshot()["trigger"] != "scheduled":
            await asyncio.sleep(0.01)

    scheduler = Scheduler(coordinator, tracker, settings, events, coordinator.monitor)
    await scheduler.start()
    try:
        settings.update({"auto_sync_enabled": True, "gphotos_include_older": True})
        scheduler.prompt_wake()
        await asyncio.wait_for(wait_for_automatic_start(), timeout=3)
        await coordinator.wait()
        assert engine.received_after is None
        assert coordinator.snapshot()["trigger"] == "scheduled"
        assert coordinator.snapshot()["items_uploaded"] == 1
        assert [item_id for item_id, _ in engine.uploaded] == ["gphotos:new-future", "gphotos:old-2025"]
    finally:
        await scheduler.stop()


async def test_cross_source_dedup_remembers_alias_and_matches_reencoded_metadata(tmp_path):
    from dayvault.icloud import ICloudZeroStorageUploader

    tracker = UploadTracker(tmp_path / "dayvault.db")
    # Existing photo backed up from iCloud
    icloud_sha = hashlib.sha256(b"icloud-original-bytes").hexdigest()
    tracker.record_upload(
        uuid="icloud-uuid-0679",
        original_filename="IMG_0679.JPG",
        media_type="photo",
        format="JPG",
        capture_date="2026-12-26T11:06:51.634000+00:00",
        original_filesize=1866599,
        source_sha256=icloud_sha,
        telegram_message_id=13129,
        status="uploaded",
        source_provider="icloud",
        source_item_id="icloud-uuid-0679",
    )
    # Exact hash photo from iCloud
    exact_payload = b"exact-same-photo-bytes"
    exact_sha = hashlib.sha256(exact_payload).hexdigest()
    tracker.record_upload(
        uuid="icloud-uuid-0698",
        original_filename="IMG_0698.JPG",
        media_type="photo",
        format="JPG",
        capture_date="2026-12-26T14:27:02+00:00",
        original_filesize=len(exact_payload),
        source_sha256=exact_sha,
        telegram_message_id=13118,
        status="uploaded",
        source_provider="icloud",
        source_item_id="icloud-uuid-0698",
    )

    uploader = ICloudZeroStorageUploader(
        tracker=tracker,
        staging_dir=tmp_path / "staging",
        upload_mode="preview",
    )
    fake_client = MagicMock()
    fake_client.client.send_file = AsyncMock(side_effect=AssertionError("Should never upload duplicate"))

    # Case 1: Google Photos re-encoded version of IMG_0679.JPG (different bytes/SHA, same name+capture time)
    gp_reencoded = MediaItem(
        id="gphotos:AF1QipReencoded0679",
        filename="gphotos_20261226_110652_AF1Qip.jpg",
        size=0,
        created=datetime(2026, 12, 26, 11, 6, 52, tzinfo=timezone.utc),
        item_type="image",
        is_video=False,
        asset=None,
        source_provider="gphotos",
        source_item_id="AF1QipReencoded0679",
    )

    def stream_reencoded(item, dest_path, _chunk_size=1024, _cb=None, _cancel=None):
        data = b"gphotos-reencoded-bytes-different-sha"
        dest_path.write_bytes(data)
        item.filename = "IMG_0679.JPG"
        item.size = len(data)
        return hashlib.sha256(data).hexdigest()

    setattr(gp_reencoded, "_stream_fn", stream_reencoded)
    res1 = await uploader.stream_and_upload(
        gp_reencoded, fake_client, strict_sha256_dedup=True
    )
    assert res1["status"] == "skipped"
    assert res1["reason"] == "duplicate_cross_source_metadata"

    # Case 2: Exact SHA-256 match
    gp_exact = MediaItem(
        id="gphotos:AF1QipExact0698",
        filename="IMG_0698.JPG",
        size=0,
        created=datetime(2026, 12, 26, 14, 27, 2, tzinfo=timezone.utc),
        item_type="image",
        is_video=False,
        asset=None,
        source_provider="gphotos",
        source_item_id="AF1QipExact0698",
    )

    def stream_exact(item, dest_path, _chunk_size=1024, _cb=None, _cancel=None):
        dest_path.write_bytes(exact_payload)
        item.size = len(exact_payload)
        return exact_sha

    setattr(gp_exact, "_stream_fn", stream_exact)
    res2 = await uploader.stream_and_upload(
        gp_exact, fake_client, strict_sha256_dedup=True
    )
    assert res2["status"] == "skipped"
    assert res2["reason"] == "duplicate_sha256"

    # Both aliases are now remembered so discovery & future syncs skip without re-downloading!
    known_gp = tracker.get_successful_uuids(source_provider="gphotos")
    assert "gphotos:AF1QipReencoded0679" in known_gp
    assert "AF1QipReencoded0679" in known_gp
    assert "gphotos:AF1QipExact0698" in known_gp
    assert tracker.is_uploaded(uuid="gphotos:AF1QipExact0698") is True
    assert tracker.is_uploaded(uuid="gphotos:AF1QipReencoded0679") is True
    # Gallery upload count did NOT inflate
    assert len(tracker.get_all_uploads()) == 2


def test_settings_auto_anchors_gphotos_sync_after_via_web_api(tmp_path):
    tracker = UploadTracker(tmp_path / "dayvault.db")
    settings = SettingsStore(path=tmp_path / "settings.json")
    events = EventBus()

    class _FakeCoord:
        engine = None

        def snapshot(self):
            return {
                "state": "idle",
                "active": False,
                "engine": {"telegram_connected": True, "icloud_authenticated": False, "gphotos_authenticated": False},
            }

    class _FakeMonitor:
        def snapshot(self):
            return {
                "power": {"available": True, "source": "AC", "battery_percent": 90, "low_power_mode": False},
                "network": "online",
                "disk": {"available": True, "free_bytes": 50 * 1024**3},
                "staging": {"size_bytes": 0, "state": "clean"},
            }

    loop = asyncio.new_event_loop()
    (tmp_path / "staging").mkdir()
    app = WebApp(
        tracker=tracker,
        settings=settings,
        events=events,
        coordinator=_FakeCoord(),
        monitor=_FakeMonitor(),
        staging_dir=tmp_path / "staging",
        loop=loop,
    )
    server = WebServer(app, host="127.0.0.1", port=0, lock_path=tmp_path / "web.lock")
    _host, port = server.start()
    try:
        base = f"http://127.0.0.1:{port}"
        req = urllib.request.Request(
            f"{base}/api/settings",
            data=json.dumps({"media_source": "gphotos"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            updated = json.loads(resp.read().decode("utf-8"))
        assert updated["settings"]["media_source"] == "gphotos"
        assert updated["settings"]["gphotos_include_older"] is False
        assert updated["settings"]["gphotos_sync_after"] != ""

        with urllib.request.urlopen(f"{base}/api/sources/status") as resp:
            status = json.loads(resp.read().decode("utf-8"))
        assert status["gphotos_include_older"] is False
        assert status["gphotos_sync_after"] == updated["settings"]["gphotos_sync_after"]
    finally:
        server.stop()
        loop.close()
