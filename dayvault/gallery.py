"""
dayvault.gallery
~~~~~~~~~~~~~~~~
Read-side gallery queries over the SQLite ledger.

Every browse request is answered from SQLite (metadata, tags and the thumbnail
store). Nothing in this module contacts Telegram, iCloud or Photos. The only
network operation in the gallery is an explicit preview/original/motion fetch,
which lives in the web layer.

Keyset pagination uses ``(taken_at_utc, asset_id)`` and never ``OFFSET``.
Legacy uploads without an ``asset_meta`` row stay visible by falling back to
``capture_date`` / ``upload_timestamp`` and ``media_type``.
"""

from __future__ import annotations

import base64
import datetime as dt
import re
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from dayvault.metadata import local_date_key, local_datetime_iso
from dayvault.security import sanitize_text
from dayvault.tracker import SUCCESS_STATUSES, UploadTracker

MAX_LIMIT = 200
DEFAULT_LIMIT = 80
MAX_SUGGESTIONS = 16

_LOCAL_DAY = (
    "date(COALESCE(m.taken_at_utc, "
    "CAST(strftime('%s', u.capture_date) AS INTEGER), "
    "CAST(strftime('%s', u.upload_timestamp) AS INTEGER), 0), "
    "'unixepoch', printf('%+d minutes', COALESCE(m.tz_offset_min, 0)))"
)

_EFFECTIVE_TAKEN = (
    "COALESCE(m.taken_at_utc, "
    "CAST(strftime('%s', u.capture_date) AS INTEGER), "
    "CAST(strftime('%s', u.upload_timestamp) AS INTEGER), 0)"
)

_SELECT = f"""
SELECT
    u.id                         AS asset_id,
    u.uuid                       AS uuid,
    u.original_filename          AS original_filename,
    u.media_type                 AS media_type,
    u.format                     AS format,
    u.upload_mode                AS upload_mode,
    u.capture_date               AS capture_date,
    u.original_filesize          AS original_filesize,
    u.telegram_message_id        AS telegram_message_id,
    u.status                     AS status,
    u.upload_timestamp           AS upload_timestamp,
    u.uploaded_at                AS uploaded_at,
    u.is_live_photo              AS is_live_photo,
    u.live_photo_id              AS live_photo_id,
    u.companion_filename         AS companion_filename,
    u.companion_telegram_message_id AS companion_telegram_message_id,
    m.taken_at_utc               AS meta_taken_at_utc,
    m.tz_offset_min              AS meta_tz_offset_min,
    m.lat                        AS lat,
    m.lon                        AS lon,
    m.place_name                 AS place_name,
    m.street                     AS street,
    m.city                       AS city,
    m.region                     AS region,
    m.country                    AS country,
    m.camera                     AS camera,
    m.lens                       AS lens,
    m.iso                        AS iso,
    m.aperture                   AS aperture,
    m.shutter                    AS shutter,
    m.focal_mm                   AS focal_mm,
    m.width                      AS width,
    m.height                     AS height,
    m.duration_s                 AS duration_s,
    m.is_favorite                AS is_favorite,
    m.kind                       AS meta_kind,
    m.caption                    AS caption,
    m.placeholder                AS placeholder,
    m.meta_source                AS meta_source,
    m.meta_version               AS meta_version,
    {_EFFECTIVE_TAKEN}           AS taken_at_utc,
    COALESCE(m.tz_offset_min, 0) AS tz_offset_min,
    COALESCE(m.kind, u.media_type) AS kind,
    {_LOCAL_DAY}                 AS local_day
FROM uploads u
LEFT JOIN asset_meta m ON m.asset_id = u.id
"""


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def encode_cursor(taken_at_utc: int, asset_id: int) -> str:
    raw = f"{int(taken_at_utc)}:{int(asset_id)}".encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> Tuple[int, int]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("ascii")
        taken, asset = raw.split(":", 1)
        return int(taken), int(asset)
    except Exception:
        raise ValueError("Invalid cursor.") from None


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def fts_query(value: str) -> Optional[str]:
    terms = re.findall(r"[A-Za-z0-9]+", value or "")[:8]
    if not terms:
        return None
    return " AND ".join(f'"{term}"*' for term in terms)


def placeholder_colors(value: Any) -> List[str]:
    if not value:
        return []
    try:
        raw = bytes(value)
    except (TypeError, ValueError):
        return []
    if len(raw) < 36:
        return []
    return [f"#{raw[i]:02x}{raw[i + 1]:02x}{raw[i + 2]:02x}" for i in range(0, 36, 3)]


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _clean(value: Any, limit: int = 200) -> Optional[str]:
    if value is None:
        return None
    text = sanitize_text(str(value), limit)
    return text or None


class GalleryRepository:
    """Query facade over the existing ledger connection."""

    def __init__(self, tracker: UploadTracker):
        self.tracker = tracker

    # ------------------------------------------------------------------
    # Filters
    # ------------------------------------------------------------------
    def _filters(
        self, filters: Dict[str, Any], *, apply_cursor: bool = True
    ) -> Tuple[List[str], List[Any]]:
        where: List[str] = [
            "u.status IN ({})".format(", ".join("?" for _ in SUCCESS_STATUSES))
        ]
        params: List[Any] = list(SUCCESS_STATUSES)

        kind = (filters.get("kind") or "").strip().lower()
        if kind:
            if kind == "photo":
                where.append("COALESCE(m.kind, u.media_type) = 'photo'")
            elif kind == "video":
                where.append("COALESCE(m.kind, u.media_type) = 'video'")
            elif kind == "live":
                where.append("(u.is_live_photo = 1 OR m.kind = 'live')")
            elif kind == "favorite":
                where.append("COALESCE(m.is_favorite, 0) = 1")
            else:
                raise ValueError("Unknown media kind.")

        if _bool(filters.get("favorite")):
            where.append("COALESCE(m.is_favorite, 0) = 1")
        if _bool(filters.get("has_gps")):
            where.append("m.lat IS NOT NULL AND m.lon IS NOT NULL")

        year = filters.get("year")
        month = filters.get("month")
        day = filters.get("day")
        if year:
            where.append("substr({}, 1, 4) = ?".format(_LOCAL_DAY))
            params.append(str(int(year)))
        if month:
            where.append("substr({}, 6, 2) = ?".format(_LOCAL_DAY))
            params.append(f"{int(month):02d}")
        if day:
            where.append("{} = ?".format(_LOCAL_DAY))
            params.append(str(day))
        if filters.get("since"):
            where.append(f"{_EFFECTIVE_TAKEN} >= ?")
            params.append(int(filters["since"]))
        if filters.get("until"):
            where.append(f"{_EFFECTIVE_TAKEN} <= ?")
            params.append(int(filters["until"]))

        place = (filters.get("place") or "").strip()
        if place:
            where.append(
                "(m.place_name = ? OR m.city = ? OR m.region = ? OR m.country = ?)"
            )
            params.extend([place] * 4)
        city = (filters.get("city") or "").strip()
        if city:
            where.append("m.city = ?")
            params.append(city)
        country = (filters.get("country") or "").strip()
        if country:
            where.append("m.country = ?")
            params.append(country)
        country_code = (filters.get("country_code") or "").strip()
        if country_code:
            where.append("m.country = ?")
            params.append(country_code)

        for tag_kind, key in (("person", "person"), ("label", "label"), ("album", "album")):
            value = (filters.get(key) or "").strip()
            if value:
                where.append(
                    "EXISTS (SELECT 1 FROM asset_tags t WHERE t.asset_id = u.id "
                    "AND t.kind = ? AND t.value = ?)"
                )
                params.extend([tag_kind, value])

        query = (filters.get("q") or "").strip()
        if query:
            match = fts_query(query)
            if match and getattr(self.tracker, "fts5_available", False):
                like = f"%{_escape_like(query[:120])}%"
                where.append(
                    "(EXISTS (SELECT 1 FROM asset_fts WHERE asset_fts.rowid = u.id "
                    "AND asset_fts MATCH ?) "
                    "OR u.original_filename LIKE ? ESCAPE '\\' "
                    "OR EXISTS (SELECT 1 FROM asset_tags t WHERE t.asset_id = u.id "
                    "AND t.value LIKE ? ESCAPE '\\'))"
                )
                params.extend([match, like, like])
            else:
                like = f"%{_escape_like(query[:120])}%"
                where.append(
                    "(u.original_filename LIKE ? ESCAPE '\\' "
                    "OR COALESCE(m.place_name,'') LIKE ? ESCAPE '\\' "
                    "OR COALESCE(m.city,'') LIKE ? ESCAPE '\\' "
                    "OR COALESCE(m.country,'') LIKE ? ESCAPE '\\' "
                    "OR COALESCE(m.caption,'') LIKE ? ESCAPE '\\' "
                    "OR EXISTS (SELECT 1 FROM asset_tags t WHERE t.asset_id = u.id "
                    "AND t.value LIKE ? ESCAPE '\\'))"
                )
                params.extend([like] * 6)

        if apply_cursor and filters.get("_cursor"):
            taken, asset = decode_cursor(str(filters["_cursor"]))
            if filters.get("_sort") == "oldest":
                where.append("(taken_at_utc, asset_id) > (?, ?)")
            else:
                where.append("(taken_at_utc, asset_id) < (?, ?)")
            params.extend([taken, asset])

        return where, params

    def _base_sql(self, filters: Dict[str, Any]) -> Tuple[str, List[Any]]:
        where, params = self._filters(filters)
        sql = _SELECT + " WHERE " + " AND ".join(where)
        return sql, params

    # ------------------------------------------------------------------
    # Assets
    # ------------------------------------------------------------------
    def list_assets(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> Tuple[List[Dict[str, Any]], int, Optional[str]]:
        filters = dict(filters or {})
        limit = max(1, min(int(filters.get("limit") or DEFAULT_LIMIT), MAX_LIMIT))
        filters["_sort"] = (filters.get("sort") or "newest").lower()
        if filters["_sort"] not in ("newest", "oldest"):
            raise ValueError("Unknown sort order.")
        filters["_cursor"] = filters.get("cursor") or None

        base, base_params = self._base_sql({k: v for k, v in filters.items() if k != "_cursor"})
        with self.tracker._lock:
            total = int(
                self.tracker.conn.execute(
                    f"SELECT COUNT(*) FROM ({base})", tuple(base_params)
                ).fetchone()[0]
            )

        where, params = self._filters({**filters, "_sort": filters["_sort"]})
        inner = _SELECT + " WHERE " + " AND ".join(where)
        direction = "ASC" if filters["_sort"] == "oldest" else "DESC"
        sql = (
            f"SELECT * FROM ({inner}) "
            f"ORDER BY taken_at_utc {direction}, asset_id {direction} LIMIT ?"
        )
        with self.tracker._lock:
            rows = self.tracker.conn.execute(sql, (*params, limit)).fetchall()
        items = [self.asset_json(dict(row)) for row in rows]
        next_cursor = None
        if len(rows) == limit and rows:
            last = dict(rows[-1])
            next_cursor = encode_cursor(last["taken_at_utc"], last["asset_id"])
        return items, total, next_cursor

    def get_asset(self, asset_id: int) -> Optional[Dict[str, Any]]:
        with self.tracker._lock:
            row = self.tracker.conn.execute(
                f"SELECT * FROM ({_SELECT} WHERE u.id = ?) LIMIT 1", (int(asset_id),)
            ).fetchone()
        if not row:
            return None
        data = dict(row)
        data["tags"] = self.tracker.get_asset_tags(int(asset_id))
        return self.asset_json(data, detail=True)

    # ------------------------------------------------------------------
    # Timeline / heatmap / places / suggestions
    # ------------------------------------------------------------------
    def timeline(self, filters: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        filters = dict(filters or {})
        base, params = self._base_sql(filters)
        with self.tracker._lock:
            rows = self.tracker.conn.execute(
                f"""SELECT local_day, COUNT(*) AS count,
                           MAX(taken_at_utc) AS latest, MAX(asset_id) AS cover_asset_id
                    FROM ({base})
                    WHERE local_day IS NOT NULL
                    GROUP BY local_day
                    ORDER BY local_day DESC""",
                tuple(params),
            ).fetchall()
            years = self.tracker.conn.execute(
                f"""SELECT substr(local_day, 1, 4) AS year, COUNT(*) AS count
                    FROM ({base})
                    WHERE local_day IS NOT NULL
                    GROUP BY year ORDER BY year DESC""",
                tuple(params),
            ).fetchall()
        return {
            "days": [
                {
                    "date": row["local_day"],
                    "count": int(row["count"]),
                    "latest_at": int(row["latest"] or 0),
                    "cover_asset_id": int(row["cover_asset_id"] or 0),
                }
                for row in rows
            ],
            "years": [
                {"year": str(row["year"]), "count": int(row["count"])}
                for row in years
                if row["year"]
            ],
        }

    def heatmap(self, year: Optional[int] = None) -> Dict[str, Any]:
        filters: Dict[str, Any] = {}
        if year:
            filters["year"] = year
        base, params = self._base_sql(filters)
        with self.tracker._lock:
            rows = self.tracker.conn.execute(
                f"""SELECT local_day, COUNT(*) AS count
                    FROM ({base})
                    WHERE local_day IS NOT NULL
                    GROUP BY local_day ORDER BY local_day""",
                tuple(params),
            ).fetchall()
        days = {row["local_day"]: int(row["count"]) for row in rows}
        return {
            "year": int(year) if year else None,
            "days": days,
            "max": max(days.values()) if days else 0,
            "total": sum(days.values()),
        }

    def places(self, limit: int = 300) -> List[Dict[str, Any]]:
        base, params = self._base_sql({})
        with self.tracker._lock:
            rows = self.tracker.conn.execute(
                f"""SELECT country, region, city, place_name, COUNT(*) AS count,
                           MIN(asset_id) AS cover_asset_id,
                           MIN(lat) AS lat, MIN(lon) AS lon
                    FROM ({base})
                    WHERE (place_name IS NOT NULL OR city IS NOT NULL OR country IS NOT NULL)
                    GROUP BY country, region, city, place_name
                    ORDER BY count DESC, country, city
                    LIMIT ?""",
                (*params, max(1, min(int(limit), 1000))),
            ).fetchall()
        return [
            {
                "country": row["country"],
                "region": row["region"],
                "city": row["city"],
                "place_name": row["place_name"],
                "label": row["place_name"] or row["city"] or row["region"] or row["country"],
                "count": int(row["count"]),
                "cover_asset_id": int(row["cover_asset_id"] or 0),
                "lat": row["lat"],
                "lon": row["lon"],
            }
            for row in rows
        ]

    def suggest(self, query: str = "", limit: int = MAX_SUGGESTIONS) -> Dict[str, Any]:
        query = (query or "").strip()[:120]
        limit = max(1, min(int(limit), MAX_SUGGESTIONS))
        like = f"%{_escape_like(query)}%" if query else "%"
        tags: Dict[str, List[str]] = {"person": [], "label": [], "album": []}
        with self.tracker._lock:
            for kind in tags:
                rows = self.tracker.conn.execute(
                    """SELECT value, COUNT(*) AS count FROM asset_tags
                       WHERE kind = ? AND value LIKE ? ESCAPE '\\'
                       GROUP BY value ORDER BY count DESC, value LIMIT ?""",
                    (kind, like, limit),
                ).fetchall()
                tags[kind] = [row["value"] for row in rows]

            place_rows = self.tracker.conn.execute(
                """SELECT place_name, city, region, country, COUNT(*) AS count
                   FROM asset_meta
                   WHERE (place_name LIKE ? ESCAPE '\\' OR city LIKE ? ESCAPE '\\'
                          OR region LIKE ? ESCAPE '\\' OR country LIKE ? ESCAPE '\\')
                   GROUP BY place_name, city, region, country
                   ORDER BY count DESC LIMIT ?""",
                (like, like, like, like, limit),
            ).fetchall()
            filename_rows = (
                self.tracker.conn.execute(
                    """SELECT original_filename AS value FROM uploads
                       WHERE original_filename LIKE ? ESCAPE '\\'
                       ORDER BY upload_timestamp DESC LIMIT ?""",
                    (like, limit),
                ).fetchall()
                if query
                else []
            )

        places = []
        seen = set()
        for row in place_rows:
            label = row["place_name"] or row["city"] or row["region"] or row["country"]
            if not label or label in seen:
                continue
            seen.add(label)
            places.append(
                {
                    "label": label,
                    "city": row["city"],
                    "region": row["region"],
                    "country": row["country"],
                    "count": int(row["count"]),
                }
            )
        return {
            "query": query,
            "people": tags["person"],
            "labels": tags["label"],
            "albums": tags["album"],
            "places": places,
            "filenames": [row["value"] for row in filename_rows],
        }

    # ------------------------------------------------------------------
    # JSON mapping
    # ------------------------------------------------------------------
    def asset_json(self, row: Dict[str, Any], *, detail: bool = False) -> Dict[str, Any]:
        asset_id = int(row["asset_id"])
        taken = int(row.get("taken_at_utc") or 0)
        offset = int(row.get("tz_offset_min") or 0)
        is_live = bool(row.get("is_live_photo"))
        kind = row.get("kind") or row.get("media_type") or "photo"
        if is_live:
            kind = "live"
        item: Dict[str, Any] = {
            "id": asset_id,
            "asset_id": asset_id,
            "uuid": row.get("uuid"),
            "filename": _clean(row.get("original_filename"), 255),
            "media_type": row.get("media_type") or "photo",
            "kind": kind,
            "format": (row.get("format") or "").upper() or None,
            "status": row.get("status"),
            "taken_at_utc": taken,
            "taken_at_local": local_datetime_iso(taken, offset),
            "tz_offset_min": offset,
            "date": local_date_key(taken, offset),
            "width": row.get("width"),
            "height": row.get("height"),
            "duration_s": row.get("duration_s"),
            "favorite": bool(row.get("is_favorite")),
            "is_live": is_live,
            "has_motion": bool(row.get("companion_telegram_message_id")),
            "lat": row.get("lat"),
            "lon": row.get("lon"),
            "has_location": row.get("lat") is not None and row.get("lon") is not None,
            "place_name": row.get("place_name"),
            "street": row.get("street"),
            "city": row.get("city"),
            "region": row.get("region"),
            "country": row.get("country"),
            "camera": row.get("camera"),
            "lens": row.get("lens"),
            "iso": row.get("iso"),
            "aperture": row.get("aperture"),
            "shutter": row.get("shutter"),
            "focal_mm": row.get("focal_mm"),
            "caption": _clean(row.get("caption"), 500),
            "size_bytes": int(row.get("original_filesize") or 0),
            "placeholder": placeholder_colors(row.get("placeholder")),
            "thumb_url": f"/api/gallery/assets/{asset_id}/thumb",
            "preview_url": f"/api/gallery/assets/{asset_id}/preview",
            "original_url": f"/api/gallery/assets/{asset_id}/original",
            "restoreable": bool(
                row.get("status") in SUCCESS_STATUSES
                and row.get("telegram_message_id")
            ),
            "meta_source": row.get("meta_source"),
            "meta_version": row.get("meta_version"),
        }
        if item["has_motion"]:
            item["motion_url"] = f"/api/gallery/assets/{asset_id}/motion"
        if detail or row.get("tags") is not None:
            tags = row.get("tags") or []
            item["tags"] = tags
            for kind_name in ("person", "label", "album"):
                item[f"{kind_name}s"] = [
                    tag["value"] for tag in tags if tag["kind"] == kind_name
                ]
            item["original_filename"] = item["filename"]
            item["upload_timestamp"] = row.get("upload_timestamp")
            item["uploaded_at"] = row.get("uploaded_at")
        return item
