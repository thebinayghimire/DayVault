"""
Hermetic tests for the isolated gallery demo data set.
"""

import argparse
import json
import os
from pathlib import Path

import pytest

import dayvault.demo as demo_module
from dayvault.cli import cmd_gallery_demo
from dayvault.demo import DemoLayout, demo_stats, generate_demo
from dayvault.tracker import UploadTracker


@pytest.fixture
def demo_root(tmp_path, monkeypatch):
    root = tmp_path / "demo"
    monkeypatch.setenv("DAYVAULT_DEMO_ROOT", str(root))
    return root


def test_generate_demo_builds_isolated_complete_dataset(demo_root):
    stats = generate_demo(40, seed=7)

    layout = DemoLayout.build()
    assert stats["created"] is True
    assert stats["count"] == 40
    assert stats["metadata_count"] == 40
    assert stats["thumb_count"] == 40
    assert stats["size_bytes"] > 0

    assert layout.db_path.exists()
    assert layout.thumbs_path.exists()
    assert any(layout.media_dir.glob("scene_*.jpg"))
    # Everything lives under the demo root.
    for path in (layout.db_path, layout.thumbs_path, *layout.media_dir.glob("*.jpg")):
        assert demo_root in path.parents

    tracker = UploadTracker(db_path=layout.db_path)
    try:
        rows = tracker.conn.execute(
            "SELECT status, media_type, telegram_message_id FROM uploads ORDER BY id"
        ).fetchall()
        assert len(rows) == 40
        assert all(row[0] == "uploaded" for row in rows)
        assert all(row[1] == "photo" for row in rows)
        assert all(row[2] is not None for row in rows)
        meta = tracker.get_asset_meta(1)
        assert meta["taken_at_utc"] > 0
        assert meta["meta_source"] == "demo"
        assert meta["placeholder"] is not None
        assert meta["width"] > 0 and meta["height"] > 0
        tags = tracker.get_asset_tags(1)
        assert any(tag["kind"] == "album" for tag in tags)
    finally:
        tracker.close()


def test_generate_demo_reuses_existing_dataset(demo_root):
    first = generate_demo(12, seed=1)
    second = generate_demo(500, seed=1)
    assert first["created"] is True
    assert second["created"] is False
    assert second["count"] == 12

    third = generate_demo(25, seed=2, force=True)
    assert third["created"] is True
    assert third["count"] == 25


def test_generate_demo_is_deterministic(demo_root):
    generate_demo(10, seed=99)
    layout = DemoLayout.build()
    tracker = UploadTracker(db_path=layout.db_path)
    try:
        first = tracker.conn.execute(
            "SELECT uuid, original_filename, telegram_message_id FROM uploads ORDER BY id"
        ).fetchall()
        meta = tracker.conn.execute(
            "SELECT taken_at_utc, place_name FROM asset_meta ORDER BY asset_id"
        ).fetchall()
    finally:
        tracker.close()

    generate_demo(10, seed=99, force=True)
    tracker = UploadTracker(db_path=layout.db_path)
    try:
        second = tracker.conn.execute(
            "SELECT uuid, original_filename, telegram_message_id FROM uploads ORDER BY id"
        ).fetchall()
        meta_again = tracker.conn.execute(
            "SELECT taken_at_utc, place_name FROM asset_meta ORDER BY asset_id"
        ).fetchall()
    finally:
        tracker.close()
    assert first == second
    assert meta == meta_again


def test_demo_schema_matches_real_ledger(demo_root):
    generate_demo(5, seed=3)
    layout = DemoLayout.build()
    tracker = UploadTracker(db_path=layout.db_path)
    try:
        tables = {
            row[0]
            for row in tracker.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"uploads", "asset_meta", "asset_tags", "sync_sessions", "restores"}.issubset(
            tables
        )
    finally:
        tracker.close()


def test_demo_stats_reports_paths(demo_root):
    generate_demo(6, seed=4)
    stats = demo_stats(DemoLayout.build())
    assert stats["exists"] is True
    assert stats["count"] == 6
    assert stats["metadata_count"] == 6
    assert stats["thumb_count"] == 6
    assert Path(stats["root"]) == demo_root


def test_cmd_gallery_demo_json(demo_root, capsys):
    args = argparse.Namespace(
        count=8, seed=11, force=True, reset=False, root=str(demo_root), json=True
    )
    cmd_gallery_demo(args)
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 8
    assert payload["created"] is True


def test_cli_regression_os_imported_for_demo_web():
    """`dayvault web --demo` needs a module-level ``os`` import."""
    import dayvault.cli as cli

    assert hasattr(cli, "os")
    assert cli.os.environ  # usable at runtime


def test_demo_does_not_touch_real_ledger(demo_root, tmp_path, monkeypatch):
    real_home = tmp_path / "home"
    real_home.mkdir()
    monkeypatch.setenv("HOME", str(real_home))
    # Existing environment override wins; the real path must stay untouched.
    generate_demo(4, seed=6)
    assert not (real_home / ".dayvault").exists()
