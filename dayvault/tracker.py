"""
dayvault.tracker
~~~~~~~~~~~~~~~~
SQLite-backed upload ledger and synchronization history.

The existing ``uploads`` table is preserved. New columns and the
``sync_sessions`` table are added with safe, backward-compatible migrations.
The connection is serialized with a re-entrant lock so the local web server can
query the ledger from request threads while the sync coordinator writes to it.

Database location: ``~/.dayvault/dayvault.db`` (mode 0600, WAL enabled).
"""

from __future__ import annotations

import datetime
import logging
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from dayvault.security import sanitize_error, sanitize_text

logger = logging.getLogger("dayvault.tracker")

DEFAULT_DB_PATH = Path.home() / ".dayvault" / "dayvault.db"

SUCCESS_STATUSES = ("uploaded", "verified", "verified_preview")
FAILED_STATUSES = ("failed", "interrupted")
TERMINAL_SESSION_STATUSES = ("completed", "completed_with_errors", "failed", "cancelled")

CREATE_UPLOADS_TABLE = """
CREATE TABLE IF NOT EXISTS uploads (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid                  TEXT NOT NULL,
    original_filename     TEXT NOT NULL,
    media_type            TEXT NOT NULL,  -- 'photo' or 'video'
    format                TEXT,           -- file extension (HEIC, JPG, PNG, MOV, MP4)
    upload_mode           TEXT NOT NULL DEFAULT 'preview', -- 'preview' or 'document'
    capture_date          TEXT,           -- ISO 8601 from Apple Photos
    original_filesize     INTEGER NOT NULL,
    source_sha256         TEXT NOT NULL,
    exported_path         TEXT,
    telegram_message_id   INTEGER,
    telegram_file_id      TEXT,
    telegram_file_size    INTEGER,
    downloaded_sha256     TEXT,           -- SHA-256 of file downloaded back from Telegram
    integrity_match       BOOLEAN,        -- True if source_sha256 == downloaded_sha256
    recompression_detected BOOLEAN,       -- True if Telegram altered the file
    upload_timestamp      TEXT NOT NULL,  -- ISO 8601 ledger row creation time
    uploaded_at           TEXT,           -- ISO 8601 Telegram acknowledgement time
    verification_timestamp TEXT,
    status                TEXT NOT NULL DEFAULT 'pending',  -- pending, uploaded, verified, verified_preview, failed, interrupted
    attempt_count         INTEGER NOT NULL DEFAULT 1,
    last_error            TEXT,
    sync_session_id       TEXT,
    cleanup_verified      INTEGER,
    cleanup_timestamp     TEXT,
    is_live_photo         INTEGER NOT NULL DEFAULT 0,
    live_photo_id         TEXT,           -- Apple Live Photo Content Identifier UUID
    companion_filename    TEXT,           -- companion .mov filename
    companion_filesize    INTEGER,        -- companion .mov size
    companion_sha256      TEXT,           -- SHA-256 of companion .mov
    companion_telegram_message_id INTEGER,
    companion_telegram_file_id TEXT,
    source_provider       TEXT NOT NULL DEFAULT 'icloud',
    source_item_id        TEXT,
    notes                 TEXT,
    UNIQUE(uuid, telegram_message_id)
);
"""

CREATE_SYNC_SESSIONS_TABLE = """
CREATE TABLE IF NOT EXISTS sync_sessions (
    id                  TEXT PRIMARY KEY,
    trigger             TEXT NOT NULL,
    mode                TEXT NOT NULL,
    media_type          TEXT NOT NULL,
    started_at          TEXT NOT NULL,
    ended_at            TEXT,
    duration_seconds    REAL,
    items_discovered    INTEGER NOT NULL DEFAULT 0,
    items_uploaded      INTEGER NOT NULL DEFAULT 0,
    items_skipped       INTEGER NOT NULL DEFAULT 0,
    items_failed        INTEGER NOT NULL DEFAULT 0,
    bytes_transferred   INTEGER NOT NULL DEFAULT 0,
    status              TEXT NOT NULL,
    error               TEXT,
    report_text         TEXT
);
"""

CREATE_RESTORES_TABLE = """
CREATE TABLE IF NOT EXISTS restores (
    id                    TEXT PRIMARY KEY,
    upload_id             INTEGER NOT NULL,
    uuid                  TEXT NOT NULL,
    filename              TEXT NOT NULL,
    destination_path      TEXT NOT NULL,
    expected_sha256       TEXT,
    actual_sha256         TEXT,
    bytes_transferred     INTEGER NOT NULL DEFAULT 0,
    status                TEXT NOT NULL,  -- pending, completed, failed
    verify_required       INTEGER NOT NULL DEFAULT 0,
    integrity_match       INTEGER,
    conflict_renamed      INTEGER NOT NULL DEFAULT 0,
    is_live_photo         INTEGER NOT NULL DEFAULT 0,
    companion_restored_path TEXT,
    error                 TEXT,
    notes                 TEXT,
    started_at            TEXT NOT NULL,
    completed_at          TEXT
);
"""

CREATE_SOURCE_ALIASES_TABLE = """
CREATE TABLE IF NOT EXISTS source_aliases (
    source_provider   TEXT NOT NULL,
    source_item_id    TEXT NOT NULL,
    canonical_uuid    TEXT NOT NULL,
    matched_upload_id INTEGER,
    reason            TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    PRIMARY KEY (source_provider, source_item_id)
);
"""

CREATE_ASSET_META_TABLE = """
CREATE TABLE IF NOT EXISTS asset_meta (
    asset_id       INTEGER PRIMARY KEY REFERENCES uploads(id) ON DELETE CASCADE,
    taken_at_utc   INTEGER NOT NULL,
    tz_offset_min  INTEGER,
    lat            REAL,
    lon            REAL,
    place_name     TEXT,
    street         TEXT,
    city           TEXT,
    region         TEXT,
    country        TEXT,
    camera         TEXT,
    lens           TEXT,
    iso            INTEGER,
    aperture       REAL,
    shutter        TEXT,
    focal_mm       REAL,
    width          INTEGER,
    height         INTEGER,
    duration_s     REAL,
    is_favorite    INTEGER NOT NULL DEFAULT 0,
    kind           TEXT,
    caption        TEXT,
    placeholder    BLOB,
    meta_source    TEXT,
    meta_version   INTEGER NOT NULL DEFAULT 1,
    updated_at     TEXT
);
"""

CREATE_ASSET_TAGS_TABLE = """
CREATE TABLE IF NOT EXISTS asset_tags (
    asset_id  INTEGER NOT NULL REFERENCES uploads(id) ON DELETE CASCADE,
    kind      TEXT NOT NULL,
    value     TEXT NOT NULL,
    PRIMARY KEY (asset_id, kind, value)
);
"""

CREATE_GALLERY_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_meta_taken ON asset_meta(taken_at_utc DESC, asset_id DESC);
CREATE INDEX IF NOT EXISTS idx_meta_place ON asset_meta(country, region, city);
CREATE INDEX IF NOT EXISTS idx_meta_kind ON asset_meta(kind);
CREATE INDEX IF NOT EXISTS idx_meta_favorite ON asset_meta(is_favorite);
CREATE INDEX IF NOT EXISTS idx_tags_kind_value ON asset_tags(kind, value);
"""

CREATE_FTS_TABLE = """
CREATE VIRTUAL TABLE IF NOT EXISTS asset_fts USING fts5(
    place,
    people,
    labels,
    caption,
    filename
);
"""

META_FIELDS = (
    "taken_at_utc",
    "tz_offset_min",
    "lat",
    "lon",
    "place_name",
    "street",
    "city",
    "region",
    "country",
    "camera",
    "lens",
    "iso",
    "aperture",
    "shutter",
    "focal_mm",
    "width",
    "height",
    "duration_s",
    "is_favorite",
    "kind",
    "caption",
    "placeholder",
    "meta_source",
    "meta_version",
)

CREATE_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_uploads_uuid ON uploads(uuid);
CREATE INDEX IF NOT EXISTS idx_uploads_status ON uploads(status);
CREATE INDEX IF NOT EXISTS idx_uploads_media_type ON uploads(media_type);
CREATE INDEX IF NOT EXISTS idx_uploads_uploaded_at ON uploads(uploaded_at);
CREATE INDEX IF NOT EXISTS idx_uploads_sync_session ON uploads(sync_session_id);
CREATE INDEX IF NOT EXISTS idx_uploads_live_photo ON uploads(is_live_photo);
CREATE INDEX IF NOT EXISTS idx_uploads_live_photo_id ON uploads(live_photo_id);
CREATE INDEX IF NOT EXISTS idx_uploads_source_provider ON uploads(source_provider);
CREATE INDEX IF NOT EXISTS idx_uploads_source_item ON uploads(source_provider, source_item_id);
CREATE INDEX IF NOT EXISTS idx_uploads_sha256 ON uploads(source_sha256);
CREATE INDEX IF NOT EXISTS idx_uploads_filename ON uploads(original_filename);
CREATE INDEX IF NOT EXISTS idx_source_aliases_canonical ON source_aliases(canonical_uuid);
CREATE INDEX IF NOT EXISTS idx_sync_sessions_started ON sync_sessions(started_at);
CREATE INDEX IF NOT EXISTS idx_sync_sessions_catalog_scan ON sync_sessions(started_at)
    WHERE trigger IN ('manual', 'scheduled', 'usb_plug_in');
CREATE INDEX IF NOT EXISTS idx_sync_sessions_status ON sync_sessions(status);
CREATE INDEX IF NOT EXISTS idx_restores_upload ON restores(upload_id);
CREATE INDEX IF NOT EXISTS idx_restores_started ON restores(started_at);
CREATE INDEX IF NOT EXISTS idx_restores_status ON restores(status);
"""

_MIGRATION_COLUMNS = {
    "upload_mode": "TEXT NOT NULL DEFAULT 'document'",
    "uploaded_at": "TEXT",
    "attempt_count": "INTEGER NOT NULL DEFAULT 1",
    "last_error": "TEXT",
    "sync_session_id": "TEXT",
    "cleanup_verified": "INTEGER",
    "cleanup_timestamp": "TEXT",
    "is_live_photo": "INTEGER NOT NULL DEFAULT 0",
    "live_photo_id": "TEXT",
    "companion_filename": "TEXT",
    "companion_filesize": "INTEGER",
    "companion_sha256": "TEXT",
    "companion_telegram_message_id": "INTEGER",
    "companion_telegram_file_id": "TEXT",
    "source_provider": "TEXT NOT NULL DEFAULT 'icloud'",
    "source_item_id": "TEXT",
}

_RESTORES_MIGRATION_COLUMNS = {
    "is_live_photo": "INTEGER NOT NULL DEFAULT 0",
    "companion_restored_path": "TEXT",
}

_UPLOAD_FILTERS = {
    "all": None,
    "photo": "media_type = 'photo'",
    "photos": "media_type = 'photo'",
    "video": "media_type = 'video'",
    "videos": "media_type = 'video'",
    "live": "is_live_photo = 1",
    "uploaded": "status IN ('uploaded', 'verified', 'verified_preview')",
    "failed": "status IN ('failed', 'interrupted')",
    "verified": "status = 'verified'",
}


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class UploadTracker:
    """Thread-safe SQLite tracker for uploads and synchronization sessions."""

    def __init__(self, db_path: Optional[str | Path] = None):
        self.db_path = Path(db_path or DEFAULT_DB_PATH).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.db_path.parent, 0o700)
        except OSError:
            pass

        self._lock = threading.RLock()
        self.conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=60.0,
        )
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA busy_timeout=60000")
            self.conn.executescript(
                CREATE_UPLOADS_TABLE
                + CREATE_SYNC_SESSIONS_TABLE
                + CREATE_RESTORES_TABLE
                + CREATE_SOURCE_ALIASES_TABLE
                + CREATE_ASSET_META_TABLE
                + CREATE_ASSET_TAGS_TABLE
            )
            self._migrate_schema()
            self.conn.executescript(CREATE_INDEXES + CREATE_GALLERY_INDEXES)
            self.fts5_available = self._create_fts()
            self.conn.commit()
        self._harden_permissions()

    def _create_fts(self) -> bool:
        try:
            self.conn.executescript(CREATE_FTS_TABLE)
            return True
        except sqlite3.OperationalError:
            logger.warning("SQLite FTS5 is unavailable; gallery search falls back to LIKE.")
            return False

    # ------------------------------------------------------------------
    # Schema / permissions
    # ------------------------------------------------------------------
    def _migrate_schema(self) -> None:
        """Add columns introduced after the original schema, preserving data."""
        cols = {row[1] for row in self.conn.execute("PRAGMA table_info(uploads)").fetchall()}
        for name, definition in _MIGRATION_COLUMNS.items():
            if name not in cols:
                try:
                    self.conn.execute(f"ALTER TABLE uploads ADD COLUMN {name} {definition}")
                except sqlite3.OperationalError:
                    # Concurrent migration by another process; re-check.
                    current = {
                        row[1]
                        for row in self.conn.execute("PRAGMA table_info(uploads)").fetchall()
                    }
                    if name not in current:
                        raise

        restore_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(restores)").fetchall()}
        for name, definition in _RESTORES_MIGRATION_COLUMNS.items():
            if name not in restore_cols:
                try:
                    self.conn.execute(f"ALTER TABLE restores ADD COLUMN {name} {definition}")
                except sqlite3.OperationalError:
                    current = {
                        row[1]
                        for row in self.conn.execute("PRAGMA table_info(restores)").fetchall()
                    }
                    if name not in current:
                        raise

    def _harden_permissions(self) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = Path(str(self.db_path) + suffix)
            if path.exists():
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass

    def connection_ok(self) -> bool:
        try:
            with self._lock:
                self.conn.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    # ------------------------------------------------------------------
    # Upload lifecycle
    # ------------------------------------------------------------------
    def record_upload(
        self,
        uuid: str,
        original_filename: str,
        media_type: str,
        format: str,
        capture_date: Optional[str],
        original_filesize: int,
        source_sha256: str,
        exported_path: Optional[str] = None,
        telegram_message_id: Optional[int] = None,
        telegram_file_id: Optional[str] = None,
        telegram_file_size: Optional[int] = None,
        upload_mode: str = "preview",
        status: str = "pending",
        notes: Optional[str] = None,
        sync_session_id: Optional[str] = None,
        attempt_count: int = 1,
        is_live_photo: bool = False,
        live_photo_id: Optional[str] = None,
        companion_filename: Optional[str] = None,
        companion_filesize: Optional[int] = None,
        companion_sha256: Optional[str] = None,
        companion_telegram_message_id: Optional[int] = None,
        companion_telegram_file_id: Optional[str] = None,
        source_provider: str = "icloud",
        source_item_id: Optional[str] = None,
    ) -> int:
        """Insert a new upload record and return its row ID."""
        now = _utc_now()
        with self._lock:
            cursor = self.conn.execute(
                """INSERT INTO uploads (
                    uuid, original_filename, media_type, format, upload_mode, capture_date,
                    original_filesize, source_sha256, exported_path,
                    telegram_message_id, telegram_file_id, telegram_file_size,
                    upload_timestamp, status, notes, sync_session_id, attempt_count,
                    is_live_photo, live_photo_id, companion_filename,
                    companion_filesize, companion_sha256,
                    companion_telegram_message_id, companion_telegram_file_id,
                    source_provider, source_item_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    uuid,
                    original_filename,
                    media_type,
                    format,
                    upload_mode,
                    capture_date,
                    original_filesize,
                    source_sha256,
                    exported_path,
                    telegram_message_id,
                    telegram_file_id,
                    telegram_file_size,
                    now,
                    status,
                    notes,
                    sync_session_id,
                    max(1, int(attempt_count)),
                    1 if is_live_photo else 0,
                    live_photo_id,
                    companion_filename,
                    companion_filesize,
                    companion_sha256,
                    companion_telegram_message_id,
                    companion_telegram_file_id,
                    source_provider or "icloud",
                    source_item_id or uuid,
                ),
            )
            self.conn.commit()
            return int(cursor.lastrowid)

    def update_telegram_delivery(
        self,
        row_id: int,
        telegram_message_id: int,
        telegram_file_id: Optional[str] = None,
        telegram_file_size: Optional[int] = None,
    ) -> None:
        """Update a record after successful Telegram delivery."""
        now = _utc_now()
        with self._lock:
            self.conn.execute(
                """UPDATE uploads SET
                    telegram_message_id = ?,
                    telegram_file_id = ?,
                    telegram_file_size = ?,
                    uploaded_at = ?,
                    status = 'uploaded',
                    last_error = NULL
                WHERE id = ?""",
                (telegram_message_id, telegram_file_id, telegram_file_size, now, row_id),
            )
            self.conn.commit()

    def update_live_photo_delivery(
        self,
        row_id: int,
        telegram_message_id: int,
        companion_telegram_message_id: int,
        telegram_file_id: Optional[str] = None,
        telegram_file_size: Optional[int] = None,
        companion_telegram_file_id: Optional[str] = None,
    ) -> None:
        """Update a Live Photo record after both still and companion delivery."""
        now = _utc_now()
        with self._lock:
            self.conn.execute(
                """UPDATE uploads SET
                    telegram_message_id = ?,
                    companion_telegram_message_id = ?,
                    telegram_file_id = ?,
                    telegram_file_size = ?,
                    companion_telegram_file_id = ?,
                    uploaded_at = ?,
                    status = 'uploaded',
                    last_error = NULL
                WHERE id = ?""",
                (
                    telegram_message_id,
                    companion_telegram_message_id,
                    telegram_file_id,
                    telegram_file_size,
                    companion_telegram_file_id,
                    now,
                    row_id,
                ),
            )
            self.conn.commit()

    def update_verification(
        self,
        row_id: int,
        downloaded_sha256: str,
        integrity_match: bool,
        recompression_detected: bool,
        notes: Optional[str] = None,
        status: Optional[str] = None,
    ) -> None:
        """Update a record with post-upload integrity verification results."""
        now = _utc_now()
        resolved_status = status or ("verified" if integrity_match else "failed")
        with self._lock:
            self.conn.execute(
                """UPDATE uploads SET
                    downloaded_sha256 = ?,
                    integrity_match = ?,
                    recompression_detected = ?,
                    verification_timestamp = ?,
                    status = ?,
                    notes = COALESCE(?, notes)
                WHERE id = ?""",
                (
                    downloaded_sha256,
                    integrity_match,
                    recompression_detected,
                    now,
                    resolved_status,
                    notes,
                    row_id,
                ),
            )
            self.conn.commit()

    def mark_failed(
        self,
        row_id: int,
        error: Any,
        status: str = "failed",
    ) -> None:
        """Record a failed/interrupted attempt without ever marking success."""
        if status not in ("failed", "interrupted"):
            status = "failed"
        safe_error = sanitize_error(error) if isinstance(error, BaseException) else sanitize_error_text(error)
        with self._lock:
            self.conn.execute(
                """UPDATE uploads SET status = ?, last_error = ? WHERE id = ?""",
                (status, safe_error, row_id),
            )
            self.conn.commit()

    def mark_interrupted(self, row_id: int, reason: Any = "Interrupted before completion") -> None:
        self.mark_failed(row_id, reason, status="interrupted")

    def record_cleanup(self, row_id: int, verified: bool, detail: Any = None) -> None:
        """Persist the result of transient-file cleanup verification."""
        note = sanitize_error_text(detail) if detail else None
        with self._lock:
            self.conn.execute(
                """UPDATE uploads SET
                    cleanup_verified = ?,
                    cleanup_timestamp = ?,
                    notes = CASE
                        WHEN ? IS NULL THEN notes
                        ELSE COALESCE(notes || ' | ', '') || ?
                    END
                WHERE id = ?""",
                (1 if verified else 0, _utc_now(), note, note, row_id),
            )
            self.conn.commit()

    def reconcile_pending(self, reason: str = "Interrupted by application restart") -> int:
        """
        Convert stale pending rows to ``interrupted`` on startup.

        A pending row has no Telegram acknowledgement, so it must never be
        treated as successful.
        """
        safe_reason = sanitize_error_text(reason)
        with self._lock:
            cursor = self.conn.execute(
                """UPDATE uploads SET
                    status = 'interrupted',
                    last_error = COALESCE(last_error, ?)
                WHERE status = 'pending' AND telegram_message_id IS NULL""",
                (safe_reason,),
            )
            self.conn.commit()
            return int(cursor.rowcount or 0)

    def prepare_retry(self, row_id: int) -> bool:
        """Move an eligible failed row back to pending and increment attempts."""
        with self._lock:
            row = self.conn.execute(
                "SELECT status, telegram_message_id FROM uploads WHERE id = ?", (row_id,)
            ).fetchone()
            if not row or row["status"] not in FAILED_STATUSES or row["telegram_message_id"] is not None:
                return False
            self.conn.execute(
                """UPDATE uploads SET
                    status = 'pending',
                    attempt_count = attempt_count + 1,
                    last_error = NULL
                WHERE id = ?""",
                (row_id,),
            )
            self.conn.commit()
            return True

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_utc_timestamp(value: Optional[str]) -> Optional[datetime.datetime]:
        if not value or not isinstance(value, str):
            return None
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return parsed.astimezone(datetime.timezone.utc)

    def record_source_alias(
        self,
        source_provider: str,
        source_item_id: str,
        canonical_uuid: str,
        matched_upload_id: Optional[int] = None,
        reason: str = "duplicate_sha256",
    ) -> None:
        """Remember a source item ID that maps to an already-backed-up upload."""
        provider = (source_provider or "icloud").strip() or "icloud"
        item_id = (source_item_id or "").strip()
        canonical = (canonical_uuid or "").strip() or item_id
        if not item_id:
            return
        with self._lock:
            self.conn.execute(
                """INSERT OR REPLACE INTO source_aliases (
                    source_provider, source_item_id, canonical_uuid,
                    matched_upload_id, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    provider,
                    item_id,
                    canonical,
                    matched_upload_id,
                    reason or "duplicate_sha256",
                    _utc_now(),
                ),
            )
            self.conn.commit()

    def find_uploaded_match(
        self,
        source_sha256: Optional[str] = None,
        *,
        filename: Optional[str] = None,
        capture_date: Optional[str] = None,
        media_type: Optional[str] = None,
        exclude_source_provider: Optional[str] = None,
        date_tolerance_seconds: float = 5.0,
    ) -> Optional[Dict[str, Any]]:
        """
        Locate an existing successful backup matching by SHA-256 or cross-source
        ``(filename, capture_date)`` metadata.
        """
        placeholders = ", ".join("?" for _ in SUCCESS_STATUSES)
        with self._lock:
            if source_sha256:
                row = self.conn.execute(
                    f"""SELECT * FROM uploads
                        WHERE source_sha256 = ? AND status IN ({placeholders})
                        ORDER BY id DESC LIMIT 1""",
                    (source_sha256, *SUCCESS_STATUSES),
                ).fetchone()
                if row:
                    return dict(row)

            clean_name = (filename or "").strip()
            target_dt = self._parse_utc_timestamp(capture_date)
            if not clean_name or target_dt is None:
                return None

            clauses = [
                f"status IN ({placeholders})",
                "LOWER(original_filename) = LOWER(?)",
                "capture_date IS NOT NULL",
            ]
            params: List[Any] = [*SUCCESS_STATUSES, clean_name]
            if media_type:
                clauses.append("media_type = ?")
                params.append(media_type)
            if exclude_source_provider:
                clauses.append("COALESCE(source_provider, 'icloud') != ?")
                params.append(exclude_source_provider)

            rows = self.conn.execute(
                f"SELECT * FROM uploads WHERE {' AND '.join(clauses)} ORDER BY id DESC",
                params,
            ).fetchall()
            for row in rows:
                row_dt = self._parse_utc_timestamp(row["capture_date"])
                if row_dt is None:
                    continue
                if abs((row_dt - target_dt).total_seconds()) <= float(date_tolerance_seconds):
                    return dict(row)
        return None

    def is_uploaded(
        self,
        uuid: Optional[str] = None,
        source_sha256: Optional[str] = None,
    ) -> bool:
        """Check if an asset has already been successfully delivered."""
        placeholders = ", ".join("?" for _ in SUCCESS_STATUSES)
        with self._lock:
            if uuid:
                row = self.conn.execute(
                    f"SELECT id FROM uploads WHERE uuid = ? AND status IN ({placeholders})",
                    (uuid, *SUCCESS_STATUSES),
                ).fetchone()
                if row:
                    return True
                alias = self.conn.execute(
                    "SELECT 1 FROM source_aliases WHERE canonical_uuid = ? OR source_item_id = ? LIMIT 1",
                    (uuid, uuid),
                ).fetchone()
                if alias:
                    return True
            if source_sha256:
                row = self.conn.execute(
                    f"SELECT id FROM uploads WHERE source_sha256 = ? AND status IN ({placeholders})",
                    (source_sha256, *SUCCESS_STATUSES),
                ).fetchone()
                if row:
                    return True
            return False

    def get_successful_uuids(self, source_provider: Optional[str] = None) -> set[str]:
        placeholders = ", ".join("?" for _ in SUCCESS_STATUSES)
        with self._lock:
            if source_provider:
                rows = self.conn.execute(
                    f"""SELECT DISTINCT uuid, source_item_id FROM uploads
                        WHERE status IN ({placeholders}) AND source_provider = ?""",
                    (*SUCCESS_STATUSES, source_provider),
                ).fetchall()
                ids = set()
                for row in rows:
                    if row["uuid"]:
                        ids.add(row["uuid"])
                    if row["source_item_id"]:
                        ids.add(row["source_item_id"])
                alias_rows = self.conn.execute(
                    """SELECT canonical_uuid, source_item_id FROM source_aliases
                       WHERE source_provider = ?""",
                    (source_provider,),
                ).fetchall()
                for row in alias_rows:
                    if row["canonical_uuid"]:
                        ids.add(row["canonical_uuid"])
                    if row["source_item_id"]:
                        ids.add(row["source_item_id"])
                return ids
            rows = self.conn.execute(
                f"SELECT DISTINCT uuid FROM uploads WHERE status IN ({placeholders})",
                SUCCESS_STATUSES,
            ).fetchall()
            ids = {row["uuid"] for row in rows if row["uuid"]}
            alias_rows = self.conn.execute(
                "SELECT canonical_uuid, source_item_id FROM source_aliases"
            ).fetchall()
            for row in alias_rows:
                if row["canonical_uuid"]:
                    ids.add(row["canonical_uuid"])
                if row["source_item_id"]:
                    ids.add(row["source_item_id"])
        return ids

    def get_retry_excluded_uuids(
        self, max_attempts: int, source_provider: Optional[str] = None
    ) -> set[str]:
        """UUIDs whose latest attempts exhausted the retry budget."""
        placeholders = ", ".join("?" for _ in SUCCESS_STATUSES)
        failed_holders = ", ".join("?" for _ in FAILED_STATUSES)
        provider_clause = " AND source_provider = ?" if source_provider else ""
        params: List[Any] = [*FAILED_STATUSES]
        if source_provider:
            params.append(source_provider)
        params.extend(SUCCESS_STATUSES)
        params.append(int(max_attempts))
        with self._lock:
            rows = self.conn.execute(
                f"""SELECT uuid FROM uploads
                    WHERE status IN ({failed_holders}){provider_clause}
                      AND uuid NOT IN (
                          SELECT uuid FROM uploads WHERE status IN ({placeholders})
                      )
                    GROUP BY uuid
                    HAVING MAX(attempt_count) >= ?""",
                params,
            ).fetchall()
        return {row["uuid"] for row in rows if row["uuid"]}

    def get_eligible_failed(
        self, max_attempts: int, source_provider: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Return the latest failed/interrupted row per UUID still eligible."""
        success_holders = ", ".join("?" for _ in SUCCESS_STATUSES)
        failed_holders = ", ".join("?" for _ in FAILED_STATUSES)
        provider_clause = " AND u.source_provider = ?" if source_provider else ""
        params: List[Any] = [*FAILED_STATUSES]
        if source_provider:
            params.append(source_provider)
        params.extend([int(max_attempts), *SUCCESS_STATUSES, *FAILED_STATUSES])
        with self._lock:
            rows = self.conn.execute(
                f"""SELECT u.* FROM uploads u
                    WHERE u.status IN ({failed_holders}){provider_clause}
                      AND u.attempt_count < ?
                      AND u.uuid NOT IN (
                          SELECT uuid FROM uploads WHERE status IN ({success_holders})
                      )
                      AND u.id = (
                          SELECT MAX(x.id) FROM uploads x
                          WHERE x.uuid = u.uuid AND x.status IN ({failed_holders})
                      )
                    ORDER BY u.id ASC""",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def get_upload(self, row_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute("SELECT * FROM uploads WHERE id = ?", (row_id,)).fetchone()
        return dict(row) if row else None

    def get_uploads_by_uuid(self, uuid: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM uploads WHERE uuid = ? ORDER BY id", (uuid,)
            ).fetchall()
        return [dict(row) for row in rows]

    def get_all_uploads(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            if status:
                rows = self.conn.execute(
                    "SELECT * FROM uploads WHERE status = ? ORDER BY id", (status,)
                ).fetchall()
            else:
                rows = self.conn.execute("SELECT * FROM uploads ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def list_uploads(
        self,
        page: int = 1,
        limit: int = 50,
        filter_name: str = "all",
        search: str = "",
        sort: str = "newest",
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Return a page of uploads and the total row count."""
        page = max(1, int(page))
        limit = max(1, min(int(limit), 200))
        offset = (page - 1) * limit

        where: List[str] = []
        params: List[Any] = []

        clause = _UPLOAD_FILTERS.get(filter_name)
        if clause:
            where.append(clause)

        search = (search or "").strip()[:200]
        if search:
            pattern = f"%{_escape_like(search)}%"
            where.append(
                """(original_filename LIKE ? ESCAPE '\\'
                    OR capture_date LIKE ? ESCAPE '\\'
                    OR upload_timestamp LIKE ? ESCAPE '\\'
                    OR uploaded_at LIKE ? ESCAPE '\\'
                    OR uuid LIKE ? ESCAPE '\\'
                    OR source_sha256 LIKE ? ESCAPE '\\'
                    OR downloaded_sha256 LIKE ? ESCAPE '\\'
                    OR CAST(telegram_message_id AS TEXT) LIKE ? ESCAPE '\\')"""
            )
            params.extend([pattern] * 8)

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        order_sql = "ASC" if sort == "oldest" else "DESC"

        with self._lock:
            total = int(
                self.conn.execute(
                    f"SELECT COUNT(*) FROM uploads {where_sql}", params
                ).fetchone()[0]
            )
            rows = self.conn.execute(
                f"""SELECT * FROM uploads {where_sql}
                    ORDER BY COALESCE(uploaded_at, upload_timestamp) {order_sql}, id {order_sql}
                    LIMIT ? OFFSET ?""",
                (*params, limit, offset),
            ).fetchall()
        return [dict(row) for row in rows], total

    def get_metrics(self) -> Dict[str, Any]:
        success_holders = ", ".join("?" for _ in SUCCESS_STATUSES)
        failed_holders = ", ".join("?" for _ in FAILED_STATUSES)
        with self._lock:
            success_row = self.conn.execute(
                f"""SELECT
                        COALESCE(SUM(CASE WHEN media_type = 'photo' THEN 1 ELSE 0 END), 0) AS photos,
                        COALESCE(SUM(CASE WHEN media_type = 'video' THEN 1 ELSE 0 END), 0) AS videos,
                        COUNT(*) AS total,
                        COALESCE(SUM(original_filesize), 0) AS bytes
                    FROM uploads WHERE status IN ({success_holders})""",
                SUCCESS_STATUSES,
            ).fetchone()
            failed = int(
                self.conn.execute(
                    f"SELECT COUNT(*) FROM uploads WHERE status IN ({failed_holders})",
                    FAILED_STATUSES,
                ).fetchone()[0]
            )
            pending = int(
                self.conn.execute(
                    "SELECT COUNT(*) FROM uploads WHERE status = 'pending'"
                ).fetchone()[0]
            )
            last_success = self.conn.execute(
                f"""SELECT MAX(COALESCE(uploaded_at, upload_timestamp))
                    FROM uploads WHERE status IN ({success_holders})""",
                SUCCESS_STATUSES,
            ).fetchone()[0]
        return {
            "photos": int(success_row["photos"] or 0),
            "videos": int(success_row["videos"] or 0),
            "total": int(success_row["total"] or 0),
            "bytes": int(success_row["bytes"] or 0),
            "failed": failed,
            "pending": pending,
            "last_success_timestamp": last_success,
        }

    def get_status_counts(self) -> Dict[str, int]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT status, COUNT(*) AS count FROM uploads GROUP BY status"
            ).fetchall()
        return {row["status"]: int(row["count"]) for row in rows}

    # ------------------------------------------------------------------
    # Sync session history
    # ------------------------------------------------------------------
    def create_sync_session(
        self,
        session_id: str,
        trigger: str,
        mode: str,
        media_type: str,
        started_at: Optional[str] = None,
    ) -> None:
        with self._lock:
            self.conn.execute(
                """INSERT OR REPLACE INTO sync_sessions
                    (id, trigger, mode, media_type, started_at, status)
                    VALUES (?, ?, ?, ?, ?, 'running')""",
                (session_id, trigger, mode, media_type, started_at or _utc_now()),
            )
            self.conn.commit()

    def finish_sync_session(
        self,
        session_id: str,
        status: str,
        ended_at: Optional[str] = None,
        items_discovered: int = 0,
        items_uploaded: int = 0,
        items_skipped: int = 0,
        items_failed: int = 0,
        bytes_transferred: int = 0,
        error: Optional[str] = None,
        report_text: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        ended = ended_at or _utc_now()
        with self._lock:
            row = self.conn.execute(
                "SELECT started_at FROM sync_sessions WHERE id = ?", (session_id,)
            ).fetchone()
            duration = None
            if row and row["started_at"]:
                try:
                    started_dt = datetime.datetime.fromisoformat(row["started_at"])
                    ended_dt = datetime.datetime.fromisoformat(ended)
                    duration = max(0.0, (ended_dt - started_dt).total_seconds())
                except ValueError:
                    duration = None
            self.conn.execute(
                """UPDATE sync_sessions SET
                    ended_at = ?, duration_seconds = ?, items_discovered = ?,
                    items_uploaded = ?, items_skipped = ?, items_failed = ?,
                    bytes_transferred = ?, status = ?, error = ?, report_text = ?
                WHERE id = ?""",
                (
                    ended,
                    duration,
                    int(items_discovered),
                    int(items_uploaded),
                    int(items_skipped),
                    int(items_failed),
                    int(bytes_transferred),
                    status,
                    sanitize_error_text(error) if error else None,
                    report_text,
                    session_id,
                ),
            )
            self.conn.commit()
        return self.get_sync_session(session_id)

    def get_sync_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM sync_sessions WHERE id = ?", (session_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_sync_sessions(self, limit: int = 20) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit), 100))
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM sync_sessions ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def get_last_sync_session(self, *, full_scan_only: bool = False) -> Optional[Dict[str, Any]]:
        query = "SELECT * FROM sync_sessions"
        if full_scan_only:
            query += " WHERE trigger IN ('manual', 'scheduled', 'usb_plug_in')"
        with self._lock:
            row = self.conn.execute(query + " ORDER BY started_at DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def get_last_successful_sync(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute(
                """SELECT * FROM sync_sessions
                    WHERE status IN ('completed', 'completed_with_errors')
                    ORDER BY ended_at DESC LIMIT 1"""
            ).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # Restore ledger
    # ------------------------------------------------------------------
    def create_restore(
        self,
        restore_id: str,
        upload_id: int,
        uuid: str,
        filename: str,
        destination_path: str,
        expected_sha256: Optional[str] = None,
        verify_required: bool = False,
        conflict_renamed: bool = False,
        started_at: Optional[str] = None,
        is_live_photo: bool = False,
        companion_restored_path: Optional[str] = None,
    ) -> None:
        with self._lock:
            self.conn.execute(
                """INSERT INTO restores
                    (id, upload_id, uuid, filename, destination_path, expected_sha256,
                     status, verify_required, conflict_renamed, is_live_photo,
                     companion_restored_path, started_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)""",
                (
                    restore_id,
                    int(upload_id),
                    uuid,
                    filename,
                    destination_path,
                    expected_sha256,
                    int(bool(verify_required)),
                    int(bool(conflict_renamed)),
                    1 if is_live_photo else 0,
                    companion_restored_path,
                    started_at or _utc_now(),
                ),
            )
            self.conn.commit()

    def update_restore_target(
        self,
        restore_id: str,
        filename: str,
        destination_path: str,
        conflict_renamed: bool,
    ) -> None:
        with self._lock:
            self.conn.execute(
                """UPDATE restores SET filename = ?, destination_path = ?,
                   conflict_renamed = ? WHERE id = ?""",
                (filename, destination_path, int(bool(conflict_renamed)), restore_id),
            )
            self.conn.commit()

    def update_restore_destination(
        self,
        restore_id: str,
        destination_path: str,
        conflict_renamed: bool,
        filename: Optional[str] = None,
    ) -> None:
        with self._lock:
            if filename:
                self.conn.execute(
                    """UPDATE restores SET filename = ?, destination_path = ?,
                       conflict_renamed = ? WHERE id = ?""",
                    (
                        filename,
                        destination_path,
                        int(bool(conflict_renamed)),
                        restore_id,
                    ),
                )
            else:
                self.conn.execute(
                    "UPDATE restores SET destination_path = ?, conflict_renamed = ? WHERE id = ?",
                    (destination_path, int(bool(conflict_renamed)), restore_id),
                )
            self.conn.commit()

    def finish_restore(
        self,
        restore_id: str,
        status: str,
        *,
        actual_sha256: Optional[str] = None,
        bytes_transferred: int = 0,
        integrity_match: Optional[bool] = None,
        error: Optional[str] = None,
        notes: Optional[str] = None,
        completed_at: Optional[str] = None,
        companion_restored_path: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        completed = completed_at or _utc_now()
        with self._lock:
            if companion_restored_path is not None:
                self.conn.execute(
                    """UPDATE restores SET
                        actual_sha256 = ?, bytes_transferred = ?, status = ?,
                        integrity_match = ?, error = ?, notes = ?, completed_at = ?,
                        companion_restored_path = ?
                    WHERE id = ?""",
                    (
                        actual_sha256,
                        int(bytes_transferred or 0),
                        status,
                        None if integrity_match is None else int(bool(integrity_match)),
                        sanitize_error_text(error) if error else None,
                        notes,
                        completed,
                        companion_restored_path,
                        restore_id,
                    ),
                )
            else:
                self.conn.execute(
                    """UPDATE restores SET
                        actual_sha256 = ?, bytes_transferred = ?, status = ?,
                        integrity_match = ?, error = ?, notes = ?, completed_at = ?
                    WHERE id = ?""",
                    (
                        actual_sha256,
                        int(bytes_transferred or 0),
                        status,
                        None if integrity_match is None else int(bool(integrity_match)),
                        sanitize_error_text(error) if error else None,
                        notes,
                        completed,
                        restore_id,
                    ),
                )
            self.conn.commit()
        return self.get_restore(restore_id)

    def get_restore(self, restore_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM restores WHERE id = ?", (restore_id,)
            ).fetchone()
        return dict(row) if row else None

    def get_restores_for_upload(
        self, upload_id: int, limit: int = 5
    ) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit), 50))
        with self._lock:
            rows = self.conn.execute(
                """SELECT * FROM restores WHERE upload_id = ?
                    ORDER BY started_at DESC LIMIT ?""",
                (int(upload_id), limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_restores(
        self, page: int = 1, limit: int = 50
    ) -> Tuple[List[Dict[str, Any]], int]:
        page = max(1, int(page))
        limit = max(1, min(int(limit), 200))
        offset = (page - 1) * limit
        with self._lock:
            total = int(
                self.conn.execute("SELECT COUNT(*) FROM restores").fetchone()[0]
            )
            rows = self.conn.execute(
                "SELECT * FROM restores ORDER BY started_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [dict(row) for row in rows], total

    # ------------------------------------------------------------------
    # Gallery metadata
    # ------------------------------------------------------------------
    def save_asset_metadata(self, asset_id: int, data: Dict[str, Any]) -> None:
        """Insert or update one ``asset_meta`` row (idempotent)."""
        if not data:
            return
        values: Dict[str, Any] = {}
        for key in META_FIELDS:
            if key in data:
                values[key] = data[key]
        if "taken_at_utc" not in values or values["taken_at_utc"] is None:
            values["taken_at_utc"] = int(datetime.datetime.now().timestamp())
        values.setdefault("meta_version", 1)
        values.setdefault("is_favorite", 0)
        values["is_favorite"] = 1 if values.get("is_favorite") else 0
        values["updated_at"] = _utc_now()

        columns = list(values.keys())
        placeholders = ", ".join("?" for _ in columns)
        assignments = ", ".join(f"{column}=excluded.{column}" for column in columns)
        sql = (
            f"INSERT INTO asset_meta (asset_id, {', '.join(columns)}) "
            f"VALUES (?, {placeholders}) "
            f"ON CONFLICT(asset_id) DO UPDATE SET {assignments}"
        )
        with self._lock:
            self.conn.execute(sql, (int(asset_id), *[values[c] for c in columns]))
            self.conn.commit()

    def save_asset_tags(self, asset_id: int, tags: Sequence[Tuple[str, str]]) -> None:
        """Replace the label/person/album tags for one asset."""
        allowed = {"label", "person", "album"}
        cleaned: List[Tuple[int, str, str]] = []
        seen = set()
        for kind, value in tags:
            kind = str(kind or "").lower()
            text = sanitize_text(value, 200)
            if kind not in allowed or not text:
                continue
            key = (kind, text)
            if key in seen:
                continue
            seen.add(key)
            cleaned.append((int(asset_id), kind, text))
        with self._lock:
            self.conn.execute("DELETE FROM asset_tags WHERE asset_id = ?", (int(asset_id),))
            if cleaned:
                self.conn.executemany(
                    "INSERT OR IGNORE INTO asset_tags (asset_id, kind, value) VALUES (?, ?, ?)",
                    cleaned,
                )
            self.conn.commit()

    def index_asset_search(
        self,
        asset_id: int,
        *,
        place: str = "",
        people: str = "",
        labels: str = "",
        caption: str = "",
        filename: str = "",
    ) -> None:
        """Update the FTS document for one asset (no-op without FTS5)."""
        if not getattr(self, "fts5_available", False):
            return
        with self._lock:
            self.conn.execute("DELETE FROM asset_fts WHERE rowid = ?", (int(asset_id),))
            self.conn.execute(
                """INSERT INTO asset_fts (rowid, place, people, labels, caption, filename)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    int(asset_id),
                    sanitize_text(place, 400),
                    sanitize_text(people, 400),
                    sanitize_text(labels, 400),
                    sanitize_text(caption, 400),
                    sanitize_text(filename, 300),
                ),
            )
            self.conn.commit()

    def get_asset_meta(self, asset_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM asset_meta WHERE asset_id = ?", (int(asset_id),)
            ).fetchone()
        return dict(row) if row else None

    def get_asset_tags(self, asset_id: int) -> List[Dict[str, str]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT kind, value FROM asset_tags WHERE asset_id = ? ORDER BY kind, value",
                (int(asset_id),),
            ).fetchall()
        return [{"kind": row["kind"], "value": row["value"]} for row in rows]

    def gallery_metadata_stats(self) -> Dict[str, Any]:
        with self._lock:
            try:
                count = int(
                    self.conn.execute("SELECT COUNT(*) FROM asset_meta").fetchone()[0]
                )
            except sqlite3.Error:
                count = 0
        return {
            "metadata_count": count,
            "fts5_available": bool(getattr(self, "fts5_available", False)),
        }

    def gallery_backfill_pending(self, *, redownload: bool = False) -> int:
        """Count ledger rows still missing gallery metadata."""
        params: List[Any] = list(SUCCESS_STATUSES)
        stale_clause = ""
        if redownload:
            from dayvault.metadata import META_VERSION

            stale_clause = "OR (m.asset_id IS NOT NULL AND m.meta_version < ?)"
            params.append(META_VERSION)
        with self._lock:
            row = self.conn.execute(
                f"""
                SELECT COUNT(*) AS count FROM uploads u
                LEFT JOIN asset_meta m ON m.asset_id = u.id
                WHERE u.status IN ({", ".join("?" for _ in SUCCESS_STATUSES)})
                  AND (m.asset_id IS NULL {stale_clause})
                """,
                tuple(params),
            ).fetchone()
        return int(row["count"] or 0)

    def gallery_last_backfill_at(self) -> Optional[str]:
        """Most recent metadata write time, used by ``dayvault status``."""
        with self._lock:
            row = self.conn.execute(
                "SELECT MAX(updated_at) AS at FROM asset_meta"
            ).fetchone()
        return row["at"] or None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def checkpoint(self) -> None:
        try:
            with self._lock:
                self.conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.Error:
            pass

    def close(self) -> None:
        with self._lock:
            try:
                self.conn.commit()
                self.conn.close()
            except sqlite3.Error:
                pass


def sanitize_error_text(value: Any) -> str:
    """Sanitise an arbitrary error value for storage in ``last_error``."""
    from dayvault.security import sanitize_text

    return sanitize_text(value, max_length=500)
