"""
Read-only gallery API tests (timeline, assets, detail, media, search, places).
"""

import asyncio
import http.client
import json
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from dayvault.demo import (
    DemoCoordinator,
    DemoLayout,
    DemoScheduler,
    generate_demo,
)
from dayvault.events import EventBus
from dayvault.preview import PreviewCache
from dayvault.settings import SettingsStore
from dayvault.thumbs import ThumbStore
from dayvault.tracker import UploadTracker
from dayvault.web_server import WebApp, WebServer


class FakeMonitor:
    def get_power_snapshot(self):
        return {"available": True, "source": "AC", "battery_percent": 100}

    def get_network_status(self):
        return "online"

    def get_disk_status(self, path):
        return {"available": True, "free_bytes": 10**9}

    def staging_status(self, path):
        return {"state": "clean", "size_bytes": 0}


@pytest.fixture
def gallery_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DAYVAULT_DEMO_ROOT", str(tmp_path / "demo-root"))
    root = tmp_path / "demo-data"
    generate_demo(48, seed=42, root=root)
    layout = DemoLayout.build(root)
    tracker = UploadTracker(db_path=layout.db_path)
    settings = SettingsStore(path=tmp_path / "settings.json")
    thumbs = ThumbStore(layout.thumbs_path)
    cache = PreviewCache(tmp_path / "cache", cap_bytes=10 * 1024 * 1024)

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    app = WebApp(
        tracker=tracker,
        settings=settings,
        events=EventBus(history_size=10),
        coordinator=DemoCoordinator(tracker),
        scheduler=DemoScheduler(),
        monitor=FakeMonitor(),
        staging_dir=layout.staging_dir,
        loop=loop,
        static_dir=Path(__file__).resolve().parents[1] / "dayvault" / "static",
        demo=True,
        demo_dir=layout.media_dir,
        demo_cache_dir=layout.cache_dir,
        thumbs=thumbs,
        preview_cache=cache,
    )
    layout.staging_dir.mkdir(parents=True, exist_ok=True)
    server = WebServer(
        app, host="127.0.0.1", port=0, lock_path=tmp_path / "demo-web.lock"
    )
    host, port = server.start()
    yield {
        "app": app,
        "server": server,
        "tracker": tracker,
        "thumbs": thumbs,
        "cache": cache,
        "layout": layout,
        "port": port,
    }
    server.stop()
    thumbs.close()
    tracker.close()
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=3)
    loop.close()


def request(port, method, path, body=None, headers=None, parse_json=True):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    request_headers = dict(headers or {})
    payload = None
    if body is not None:
        payload = json.dumps(body)
        request_headers.setdefault("Content-Type", "application/json")
    connection.request(method, path, body=payload, headers=request_headers)
    response = connection.getresponse()
    raw = response.read()
    connection.close()
    parsed = None
    if raw and parse_json:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = raw
    return response, parsed, dict(response.getheaders()), raw


def test_timeline_and_heatmap(gallery_env):
    port = gallery_env["port"]
    response, payload, _, _ = request(port, "GET", "/api/gallery/timeline")
    assert response.status == 200
    assert payload["ok"] is True
    assert payload["days"]
    assert sum(day["count"] for day in payload["days"]) == 48
    assert payload["years"]
    assert sum(year["count"] for year in payload["years"]) == 48
    assert payload["days"] == sorted(payload["days"], key=lambda day: day["date"], reverse=True)

    year = payload["years"][0]["year"]
    response, heat, _, _ = request(port, "GET", f"/api/gallery/heatmap?year={year}")
    assert response.status == 200
    assert heat["year"] == int(year)
    assert sum(heat["days"].values()) == payload["years"][0]["count"]


def test_assets_keyset_pagination_without_overlap(gallery_env):
    port = gallery_env["port"]
    seen = []
    cursor = None
    pages = 0
    while True:
        path = "/api/gallery/assets?limit=10" + (f"&cursor={cursor}" if cursor else "")
        response, payload, _, _ = request(port, "GET", path)
        assert response.status == 200
        items = payload["items"]
        assert len(items) <= 10
        seen.extend(item["id"] for item in items)
        pages += 1
        cursor = payload.get("next_cursor")
        if not cursor:
            break
        assert pages < 10
    assert len(seen) == 48
    assert len(set(seen)) == 48

    response, payload, _, _ = request(port, "GET", "/api/gallery/assets?limit=200")
    times = [item["taken_at_utc"] for item in payload["items"]]
    assert times == sorted(times, reverse=True)
    assert payload["total"] == 48


def test_asset_filters_search_places_and_suggestions(gallery_env):
    port = gallery_env["port"]
    response, payload, _, _ = request(port, "GET", "/api/gallery/assets?favorite=1")
    assert response.status == 200
    assert all(item["favorite"] for item in payload["items"])
    assert payload["items"]

    response, payload, _, _ = request(port, "GET", "/api/gallery/assets?q=Travel")
    assert response.status == 200
    assert payload["items"]
    detail_response, detail, _, _ = request(
        port, "GET", f"/api/gallery/assets/{payload['items'][0]['id']}"
    )
    assert detail_response.status == 200
    assert "Travel" in detail["item"]["labels"]

    response, payload, _, _ = request(port, "GET", "/api/gallery/assets?kind=photo&limit=5")
    assert response.status == 200
    assert all(item["kind"] == "photo" for item in payload["items"])

    first = payload["items"][0]
    response, payload, _, _ = request(
        port, "GET", "/api/gallery/assets?place=" + first["city"]
    )
    assert response.status == 200
    assert payload["items"]

    response, places, _, _ = request(port, "GET", "/api/gallery/places")
    assert response.status == 200
    assert places["places"]
    assert any(place["count"] > 0 for place in places["places"])

    response, suggestions, _, _ = request(port, "GET", "/api/gallery/suggest?q=Tra")
    assert response.status == 200
    assert "Travel" in suggestions["labels"]

    response, suggestions, _, _ = request(port, "GET", "/api/gallery/suggest")
    assert response.status == 200
    assert suggestions["labels"] or suggestions["people"] or suggestions["places"]


def test_asset_detail_includes_metadata_and_tags(gallery_env):
    port = gallery_env["port"]
    response, payload, _, _ = request(port, "GET", "/api/gallery/assets?limit=1")
    asset_id = payload["items"][0]["id"]
    response, payload, _, _ = request(port, "GET", f"/api/gallery/assets/{asset_id}")
    assert response.status == 200
    item = payload["item"]
    assert item["id"] == asset_id
    assert item["thumb_url"].endswith("/thumb")
    assert item["preview_url"].endswith("/preview")
    assert item["original_url"].endswith("/original")
    assert "tags" in item
    assert item["taken_at_local"]
    assert isinstance(payload["restores"], list)


def test_thumb_etag_and_media_types(gallery_env):
    port = gallery_env["port"]
    asset_id = 1
    response, _, headers, raw = request(
        port, "GET", f"/api/gallery/assets/{asset_id}/thumb", parse_json=False
    )
    assert response.status == 200
    assert raw
    assert headers["Content-Type"] in ("image/webp", "image/jpeg")
    assert "immutable" in headers["Cache-Control"]
    etag = headers["ETag"]

    response, _, headers2, raw2 = request(
        port,
        "GET",
        f"/api/gallery/assets/{asset_id}/thumb",
        headers={"If-None-Match": etag},
        parse_json=False,
    )
    assert response.status == 304
    assert raw2 == b""


def test_preview_is_jpeg_and_cached(gallery_env):
    port = gallery_env["port"]
    cache = gallery_env["cache"]
    response, _, headers, raw = request(
        port, "GET", "/api/gallery/assets/2/preview", parse_json=False
    )
    assert response.status == 200
    assert headers["Content-Type"] == "image/jpeg"
    assert raw[:2] == b"\xff\xd8"
    assert cache.stats()["count"] >= 1
    assert cache.stats()["size_bytes"] <= cache.cap_bytes


def test_original_supports_ranges(gallery_env):
    port = gallery_env["port"]
    response, _, headers, full = request(
        port, "GET", "/api/gallery/assets/3/original", parse_json=False
    )
    assert response.status == 200
    assert int(headers["Content-Length"]) == len(full)
    assert headers["Accept-Ranges"] == "bytes"
    assert headers["Content-Type"] == "image/jpeg"

    response, _, headers, partial = request(
        port,
        "GET",
        "/api/gallery/assets/3/original",
        headers={"Range": "bytes=10-29"},
        parse_json=False,
    )
    assert response.status == 206
    assert len(partial) == 20
    assert partial == full[10:30]
    assert headers["Content-Range"] == f"bytes 10-29/{len(full)}"

    response, _, headers, _ = request(
        port,
        "GET",
        "/api/gallery/assets/3/original",
        headers={"Range": "bytes=999999-"},
        parse_json=False,
    )
    assert response.status == 416


def test_gallery_stats(gallery_env):
    port = gallery_env["port"]
    response, payload, _, _ = request(port, "GET", "/api/gallery/stats")
    assert response.status == 200
    assert payload["assets"] == 48
    assert payload["metadata_count"] == 48
    assert payload["thumbs"]["count"] == 48
    assert payload["previews"]["path"]


def test_invalid_cursor_and_filter_are_rejected(gallery_env):
    port = gallery_env["port"]
    response, payload, _, _ = request(port, "GET", "/api/gallery/assets?cursor=nope")
    assert response.status == 400
    assert payload["ok"] is False

    response, payload, _, _ = request(port, "GET", "/api/gallery/assets?sort=sideways")
    assert response.status == 400

    response, payload, _, _ = request(port, "GET", "/api/gallery/heatmap?year=abc")
    assert response.status == 400


def test_legacy_upload_without_metadata_is_visible(gallery_env):
    tracker = gallery_env["tracker"]
    tracker.record_upload(
        uuid="legacy-1",
        original_filename="LEGACY.JPG",
        media_type="photo",
        format="JPG",
        capture_date="2022-05-04T12:00:00+00:00",
        original_filesize=10,
        source_sha256="b" * 64,
        status="uploaded",
    )
    response, payload, _, _ = request(gallery_env["port"], "GET", "/api/gallery/assets?q=LEGACY")
    assert response.status == 200
    assert any(item["filename"] == "LEGACY.JPG" for item in payload["items"])
    legacy = next(item for item in payload["items"] if item["filename"] == "LEGACY.JPG")
    assert legacy["date"].startswith("2022-05-04")


def test_demo_is_read_only_for_mutations(gallery_env):
    response, payload, _, _ = request(
        gallery_env["port"],
        "POST",
        "/api/gallery/assets/1/restore",
        body={},
    )
    assert response.status == 403
    assert payload["ok"] is False

    response, payload, _, _ = request(
        gallery_env["port"], "POST", "/api/settings", body={"max_retries": 1}
    )
    assert response.status == 403
    response, payload, _, _ = request(
        gallery_env["port"], "PATCH", "/api/settings", body={"display_name": "Demo"}
    )
    assert response.status == 403
    assert gallery_env["app"].settings.get()["display_name"] == ""



def test_security_headers_allow_only_local_media(gallery_env):
    response, _, headers, _ = request(gallery_env["port"], "GET", "/api/health")
    csp = headers["Content-Security-Policy"]
    assert "img-src 'self' data: blob:" in csp
    assert "media-src 'self' blob:" in csp
    assert "default-src 'self'" in csp


def test_demo_preview_cache_stays_inside_demo_root(tmp_path, monkeypatch):
    """Demo-mode preview cache must not touch the real ~/.dayvault/cache."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DAYVAULT_DEMO_ROOT", str(tmp_path / "demo-root"))
    root = tmp_path / "demo-data-2"
    generate_demo(6, seed=5, root=root)
    layout = DemoLayout.build(root)
    tracker = UploadTracker(db_path=layout.db_path)
    settings = SettingsStore(path=tmp_path / "settings.json")
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        app = WebApp(
            tracker=tracker,
            settings=settings,
            events=EventBus(history_size=4),
            coordinator=DemoCoordinator(tracker),
            scheduler=DemoScheduler(),
            monitor=FakeMonitor(),
            staging_dir=layout.staging_dir,
            loop=loop,
            static_dir=Path(__file__).resolve().parents[1] / "dayvault" / "static",
            demo=True,
            demo_dir=layout.media_dir,
        )
        cache = app.preview_cache()
        path = cache.stats()["path"]
        assert str(root) in path
        assert str(tmp_path / "home") not in path
        assert cache.stats()["cap_bytes"] > 0
    finally:
        tracker.close()
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=3)
        loop.close()


def test_gallery_static_assets_are_served(gallery_env):
    port = gallery_env["port"]
    for path, content_type in (
        ("/static/gallery.css", "text/css"),
        ("/static/gallery.js", "text/javascript"),
        ("/static/gallery-lightbox.js", "text/javascript"),
        ("/static/gallery-timeline.js", "text/javascript"),
        ("/gallery.css", "text/css"),
    ):
        response, _, headers, raw = request(port, "GET", path, parse_json=False)
        assert response.status == 200
        assert headers["Content-Type"].startswith(content_type)
        assert raw


def test_index_html_refers_gallery_assets(gallery_env):
    port = gallery_env["port"]
    response, _, headers, raw = request(port, "GET", "/", parse_json=False)
    assert response.status == 200
    page = raw.decode("utf-8")
    assert "galleryView" in page
    assert 'id="galleryTimeline"' in page
    assert 'id="galleryLightbox"' in page
    assert '/static/gallery.css' in page
    assert '/static/gallery.js' in page
    assert '/static/gallery-lightbox.js' in page
    assert '/static/gallery-timeline.js' in page
    assert 'data-view-target="gallery"' in page
