"""
dayvault.demo
~~~~~~~~~~~~~
Hermetic demo data for the gallery.

Everything created here lives under ``~/.dayvault/demo/`` (or
``DAYVAULT_DEMO_ROOT``). The real ledger, Telegram session, Keychain entries and
Photos library are never touched. The demo database contains synthetic assets
whose originals are generated JPEGs in the demo media directory.

``dayvault gallery-demo --count 5000`` builds the data set once;
``dayvault web --demo`` opens it in the dashboard, serving the synthetic files
instead of contacting Telegram.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import os
import random
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from dayvault.metadata import to_utc_parts
from dayvault.thumbs import ThumbStore, generate_thumbnail
from dayvault.tracker import UploadTracker

logger = logging.getLogger("dayvault.demo")

DEFAULT_DEMO_COUNT = 5000
DEFAULT_DEMO_SEED = 20261124

DEFAULT_DEMO_ROOT = Path.home() / ".dayvault" / "demo"


def demo_root(override: Optional[str | Path] = None) -> Path:
    if override:
        return Path(override).expanduser().resolve()
    env = os.environ.get("DAYVAULT_DEMO_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    return DEFAULT_DEMO_ROOT


@dataclass(frozen=True)
class DemoLayout:
    root: Path
    db_path: Path
    thumbs_path: Path
    settings_path: Path
    media_dir: Path
    cache_dir: Path
    staging_dir: Path
    lock_path: Path

    @classmethod
    def build(cls, root: Optional[str | Path] = None) -> "DemoLayout":
        base = demo_root(root)
        return cls(
            root=base,
            db_path=base / "dayvault-demo.db",
            thumbs_path=base / "thumbs-demo.db",
            settings_path=base / "settings.json",
            media_dir=base / "media",
            cache_dir=base / "cache",
            staging_dir=base / "staging",
            lock_path=base / "web.lock",
        )

    def ensure(self) -> "DemoLayout":
        for directory in (
            self.root,
            self.media_dir,
            self.cache_dir,
            self.staging_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass
        return self


# Synthetic scene definitions. Every image is generated locally with Pillow;
# no network, no sample photos and no external assets are involved.
_SCENES = (
    ("Himalayan Dawn", (24, 42, 78), (255, 171, 92), "mountain"),
    ("Pokhara Lake", (15, 72, 96), (129, 212, 250), "water"),
    ("Bhaktapur Bricks", (120, 48, 34), (230, 168, 116), "city"),
    ("Kathmandu Evening", (35, 28, 58), (255, 138, 101), "city"),
    ("Tokyo Neon", (14, 18, 38), (255, 70, 160), "city"),
    ("Paris Morning", (86, 92, 110), (250, 220, 180), "city"),
    ("New York Blocks", (40, 44, 52), (190, 200, 210), "city"),
    ("Alpine Trail", (32, 78, 58), (176, 214, 172), "nature"),
    ("Desert Light", (150, 88, 46), (255, 205, 130), "nature"),
    ("Monsoon Green", (20, 64, 44), (118, 196, 128), "nature"),
    ("Family Table", (92, 40, 34), (255, 206, 150), "food"),
    ("Morning Coffee", (58, 38, 28), (226, 188, 148), "food"),
    ("Night Market", (28, 22, 30), (255, 170, 70), "food"),
    ("Studio Portrait", (62, 52, 72), (220, 190, 200), "people"),
    ("Courtyard", (104, 84, 62), (246, 224, 190), "city"),
    ("First Snow", (180, 194, 210), (250, 252, 255), "mountain"),
)

_LABELS = (
    "Travel",
    "Family",
    "Temple",
    "Mountain",
    "Sunset",
    "City",
    "Food",
    "Heritage",
    "Nature",
    "Portrait",
)
_PEOPLE = ("Asha", "Bikash", "Maya", "Sam", "Rita", "Nabin", "Lina")
_ALBUMS = ("Nepal 2023", "Nepal 2024", "Trips", "Everyday", "Favorites", "Family")

_PLACES = (
    ("Bhaktapur Durbar Square", "Bhaktapur", "Bagmati", "Nepal", 27.6727, 85.4280, 345),
    ("Phewa Lake", "Pokhara", "Gandaki", "Nepal", 28.2096, 83.9856, 345),
    ("Boudhanath", "Kathmandu", "Bagmati", "Nepal", 27.7215, 85.3620, 345),
    ("Shibuya Crossing", "Tokyo", "Tokyo", "Japan", 35.6595, 139.7005, 540),
    ("Jardin du Luxembourg", "Paris", "Ile-de-France", "France", 48.8462, 2.3372, 60),
    ("Central Park", "New York", "New York", "United States", 40.7829, -73.9654, -300),
    ("Golden Gate Park", "San Francisco", "California", "United States", 37.7694, -122.4862, -480),
    ("Marina Beach", "Chennai", "Tamil Nadu", "India", 13.0500, 80.2824, 330),
)


class DemoEngine:
    """Minimal engine stand-in so WebApp can run without Telegram/Photos."""

    def __init__(self, tracker: UploadTracker):
        self.tracker = tracker

    async def discover_media(self, media_type: str = "all") -> List[Any]:
        return []

    async def close(self) -> None:
        return None


class DemoScheduler:
    def snapshot(self) -> Dict[str, Any]:
        return {
            "running": False,
            "state": "demo",
            "schedule": "disabled",
            "next_run_at": None,
        }

    def prompt_wake(self) -> None:
        return None

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None


class DemoCoordinator:
    """Read-only coordinator stub used by the demo dashboard."""

    def __init__(self, tracker: UploadTracker):
        self.engine = DemoEngine(tracker)
        self.busy = False

    def snapshot(self) -> Dict[str, Any]:
        return {
            "state": "idle",
            "running": False,
            "engine": {
                "telegram_connected": False,
                "telegram_account": "Demo mode",
                "icloud_authenticated": False,
            },
            "session_id": None,
            "progress": 0,
        }

    def is_running(self) -> bool:
        return False

    def request_cancel(self) -> bool:
        return False

    def request_pause(self) -> bool:
        return False

    def resume(self) -> bool:
        return False

    async def wait(self) -> None:
        return None


def _chmod(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _scene_image(scene, index: int, rng: random.Random):
    from PIL import Image, ImageDraw

    width, height = (1200, 800) if index % 3 else (800, 1200)
    top, bottom = scene[1], scene[2]
    image = Image.new("RGB", (width, height), top)
    draw = ImageDraw.Draw(image, "RGBA")
    for y in range(height):
        blend = y / max(1, height - 1)
        color = tuple(
            int(top[channel] + (bottom[channel] - top[channel]) * blend)
            for channel in range(3)
        )
        draw.line([(0, y), (width, y)], fill=color)

    horizon = int(height * rng.uniform(0.48, 0.68))
    # Soft sun/moon.
    radius = rng.randint(45, 110)
    cx = rng.randint(radius, width - radius)
    cy = rng.randint(radius, max(radius, horizon - radius))
    draw.ellipse(
        [cx - radius, cy - radius, cx + radius, cy + radius],
        fill=(255, 236, 190, 150),
    )

    # Layered hills/buildings.
    for layer in range(3):
        baseline = horizon + layer * int(height * 0.09)
        points = [(0, height)]
        step = rng.randint(70, 150)
        for x in range(0, width + step, step):
            points.append((x, baseline - rng.randint(0, int(height * 0.16))))
        points.append((width, height))
        shade = 15 + layer * 18
        draw.polygon(
            points,
            fill=(
                max(0, top[0] - shade),
                max(0, top[1] - shade),
                max(0, top[2] - shade),
                255,
            ),
        )

    # Foreground silhouettes.
    for _ in range(rng.randint(4, 10)):
        x = rng.randint(0, width)
        w = rng.randint(20, 90)
        h = rng.randint(30, 160)
        draw.rectangle(
            [x, height - h, x + w, height],
            fill=(18, 18, 24, 210),
        )
    return image


def _generate_pool(layout: DemoLayout, pool_size: int, rng: random.Random) -> List[Path]:
    from PIL import Image

    paths: List[Path] = []
    for index, scene in enumerate(_SCENES[:pool_size]):
        image = _scene_image(scene, index, rng)
        path = layout.media_dir / f"scene_{index:02d}.jpg"
        image.save(path, format="JPEG", quality=84, optimize=True)
        _chmod(path, 0o600)
        paths.append(path)
    return paths


def _pool_thumbs(paths: List[Path]):
    results = []
    for path in paths:
        try:
            results.append(generate_thumbnail(path))
        except Exception:
            results.append(None)
    return results


def _demo_date(rng: random.Random) -> dt.datetime:
    start = dt.datetime(2023, 1, 1, 7, 0)
    end = dt.datetime(2026, 11, 20, 21, 0)
    span = int((end - start).total_seconds())
    return start + dt.timedelta(seconds=rng.randint(0, span))


def demo_stats(layout: DemoLayout) -> Dict[str, Any]:
    stats: Dict[str, Any] = {
        "root": str(layout.root),
        "database": str(layout.db_path),
        "thumbs": str(layout.thumbs_path),
        "media": str(layout.media_dir),
        "exists": layout.db_path.exists(),
        "count": 0,
        "metadata_count": 0,
        "thumb_count": 0,
        "size_bytes": 0,
    }
    if layout.db_path.exists():
        try:
            tracker = UploadTracker(db_path=layout.db_path)
            try:
                stats["count"] = int(
                    tracker.conn.execute("SELECT COUNT(*) FROM uploads").fetchone()[0]
                )
                try:
                    stats["metadata_count"] = int(
                        tracker.conn.execute("SELECT COUNT(*) FROM asset_meta").fetchone()[0]
                    )
                except Exception:
                    pass
            finally:
                tracker.close()
        except Exception:
            pass
    if layout.thumbs_path.exists():
        try:
            store = ThumbStore(layout.thumbs_path)
            try:
                stats["thumb_count"] = store.count()
            finally:
                store.close()
        except Exception:
            pass
    for path in layout.root.rglob("*"):
        if path.is_file():
            try:
                stats["size_bytes"] += path.stat().st_size
            except OSError:
                pass
    return stats


def generate_demo(
    count: int = DEFAULT_DEMO_COUNT,
    *,
    seed: int = DEFAULT_DEMO_SEED,
    root: Optional[str | Path] = None,
    force: bool = False,
    progress: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Create (or reuse) the isolated demo database and synthetic media."""
    count = max(1, min(int(count), 100_000))
    layout = DemoLayout.build(root).ensure()

    if layout.db_path.exists() and not force:
        stats = demo_stats(layout)
        stats["created"] = False
        return stats

    if force:
        for path in (layout.db_path, layout.thumbs_path):
            for suffix in ("", "-wal", "-shm", "-journal"):
                candidate = Path(str(path) + suffix)
                if candidate.exists():
                    candidate.unlink()
        if layout.media_dir.exists():
            shutil.rmtree(layout.media_dir)
        layout.media_dir.mkdir(parents=True, exist_ok=True)
        _chmod(layout.media_dir, 0o700)

    rng = random.Random(seed)
    pool_size = min(len(_SCENES), max(6, count // 40 + 6))
    pool = _generate_pool(layout, pool_size, rng)
    pool_thumbs = _pool_thumbs(pool)

    tracker = UploadTracker(db_path=layout.db_path)
    thumbs = ThumbStore(layout.thumbs_path)
    try:
        from PIL import Image as _PILImage

        pool_sizes = []
        for path in pool:
            try:
                with _PILImage.open(path) as image:
                    pool_sizes.append(image.size)
            except Exception:
                pool_sizes.append((1200, 800))

        uploads: List[tuple] = []
        metas: List[tuple] = []
        tag_rows: List[tuple] = []
        fts_rows: List[tuple] = []
        thumb_rows: List[tuple] = []
        updated_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

        for index in range(count):
            asset_id = index + 1
            scene_index = index % len(pool)
            place = _PLACES[(index * 7 + rng.randint(0, 2)) % len(_PLACES)]
            if index % 11 == 0:
                place = None

            local_dt = _demo_date(rng)
            offset = place[6] if place else rng.choice((0, 345, 60, -300, 540))
            taken_at, _ = to_utc_parts(local_dt, offset)

            filename = f"IMG_{index + 1:05d}.JPG"
            file_size = pool[scene_index].stat().st_size
            capture_date = local_dt.replace(
                tzinfo=dt.timezone(dt.timedelta(minutes=offset))
            ).isoformat()
            uploads.append(
                (
                    asset_id,
                    f"demo-{index + 1:05d}",
                    filename,
                    "photo",
                    "JPG",
                    capture_date,
                    file_size,
                    hashlib.sha256(f"demo-{seed}-{index}".encode()).hexdigest(),
                    str(pool[scene_index]),
                    "document",
                    "uploaded",
                    900_000 + index,
                    file_size,
                    updated_at,
                )
            )

            labels = [
                _LABELS[(index + rng.randint(0, 3)) % len(_LABELS)],
                _LABELS[(index * 3 + 2) % len(_LABELS)],
            ]
            people = [_PEOPLE[(index * 5) % len(_PEOPLE)]] if index % 4 == 0 else []
            albums = [_ALBUMS[(index // 90) % len(_ALBUMS)]]
            tags = [("label", value) for value in dict.fromkeys(labels)]
            tags += [("person", value) for value in people]
            tags += [("album", value) for value in albums]
            tag_rows.extend((asset_id, kind, value) for kind, value in tags)

            thumb = pool_thumbs[scene_index]
            if thumb is not None:
                thumb_rows.append((asset_id, thumb))
            width, height = pool_sizes[scene_index]
            metas.append(
                (
                    asset_id,
                    taken_at,
                    offset,
                    place[4] if place else None,
                    place[5] if place else None,
                    place[0] if place else None,
                    None,
                    place[1] if place else None,
                    place[2] if place else None,
                    place[3] if place else None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    width,
                    height,
                    None,
                    1 if index % 13 == 0 else 0,
                    "photo",
                    "",
                    thumb.placeholder if thumb is not None else None,
                    "demo",
                    1,
                    updated_at,
                )
            )
            fts_rows.append(
                (
                    asset_id,
                    " ".join(
                        filter(
                            None,
                            [
                                place[0] if place else None,
                                place[1] if place else None,
                                place[2] if place else None,
                                place[3] if place else None,
                            ],
                        )
                    ),
                    " ".join(people),
                    " ".join(labels),
                    "",
                    filename,
                )
            )

            if progress and (index % 250 == 0 or index == count - 1):
                progress({"written": index + 1, "total": count})

        with tracker._lock:
            tracker.conn.executemany(
                """INSERT INTO uploads
                   (id, uuid, original_filename, media_type, format, capture_date,
                    original_filesize, source_sha256, exported_path, upload_mode,
                    status, telegram_message_id, telegram_file_size, upload_timestamp)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                uploads,
            )
            tracker.conn.executemany(
                """INSERT INTO asset_meta
                   (asset_id, taken_at_utc, tz_offset_min, lat, lon, place_name,
                    street, city, region, country, camera, lens, iso, aperture,
                    shutter, focal_mm, width, height, duration_s, is_favorite,
                    kind, caption, placeholder, meta_source, meta_version, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                metas,
            )
            if tag_rows:
                tracker.conn.executemany(
                    "INSERT OR IGNORE INTO asset_tags (asset_id, kind, value) VALUES (?, ?, ?)",
                    tag_rows,
                )
            if tracker.fts5_available and fts_rows:
                tracker.conn.executemany(
                    """INSERT INTO asset_fts
                       (rowid, place, people, labels, caption, filename)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    fts_rows,
                )
            tracker.conn.commit()

        thumbs.put_many(thumb_rows)
    finally:
        tracker.close()
        thumbs.close()
        try:
            from dayvault.metadata import reset_thumb_store

            reset_thumb_store()
        except Exception:
            pass

    stats = demo_stats(layout)
    stats["created"] = True
    stats["count"] = count
    return stats
