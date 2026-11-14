"""
dayvault.tracker
~~~~~~~~~~~~~~~~
SQLite database for recording DayVault upload/export operations.

Tables:
- uploads: Records every media upload to Telegram with checksums and verification status.

Schema is auto-created on first use. Database stored in ~/.dayvault/dayvault.db
with restrictive permissions (0600).
"""

import os
import sqlite3
import datetime
from pathlib import Path
from typing import Dict, Any, Optional, List

DEFAULT_DB_PATH = Path.home() / ".dayvault" / "dayvault.db"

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
    upload_timestamp      TEXT NOT NULL,   -- ISO 8601 upload time
    verification_timestamp TEXT,
    status                TEXT NOT NULL DEFAULT 'pending',  -- pending, uploaded, verified, verified_preview, failed
    notes                 TEXT,
    UNIQUE(uuid, telegram_message_id)
);
"""

CREATE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_uploads_uuid ON uploads(uuid);
CREATE INDEX IF NOT EXISTS idx_uploads_status ON uploads(status);
"""


class UploadTracker:
    """
    SQLite-backed tracker for recording and querying DayVault upload operations.
    """

    def __init__(self, db_path: Optional[str | Path] = None):
        self.db_path = Path(db_path or DEFAULT_DB_PATH).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")

        # Create tables
        self.conn.executescript(CREATE_UPLOADS_TABLE + CREATE_INDEX)
        self._migrate_schema()
        self.conn.commit()

        # Enforce restrictive permissions on database file
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def _migrate_schema(self) -> None:
        """Ensure backward compatibility for existing databases."""
        cols = {row[1] for row in self.conn.execute("PRAGMA table_info(uploads)").fetchall()}
        if "upload_mode" not in cols:
            self.conn.execute(
                "ALTER TABLE uploads ADD COLUMN upload_mode TEXT NOT NULL DEFAULT 'document'"
            )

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
    ) -> int:
        """Insert a new upload record and return its row ID."""
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        cursor = self.conn.execute(
            """INSERT INTO uploads (
                uuid, original_filename, media_type, format, upload_mode, capture_date,
                original_filesize, source_sha256, exported_path,
                telegram_message_id, telegram_file_id, telegram_file_size,
                upload_timestamp, status, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                uuid, original_filename, media_type, format, upload_mode, capture_date,
                original_filesize, source_sha256, exported_path,
                telegram_message_id, telegram_file_id, telegram_file_size,
                now, status, notes,
            ),
        )
        self.conn.commit()
        return cursor.lastrowid

    def update_telegram_delivery(
        self,
        row_id: int,
        telegram_message_id: int,
        telegram_file_id: Optional[str] = None,
        telegram_file_size: Optional[int] = None,
    ) -> None:
        """Update a record after successful Telegram delivery."""
        self.conn.execute(
            """UPDATE uploads SET
                telegram_message_id = ?,
                telegram_file_id = ?,
                telegram_file_size = ?,
                status = 'uploaded'
            WHERE id = ?""",
            (telegram_message_id, telegram_file_id, telegram_file_size, row_id),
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
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        resolved_status = status or ("verified" if integrity_match else "failed")
        self.conn.execute(
            """UPDATE uploads SET
                downloaded_sha256 = ?,
                integrity_match = ?,
                recompression_detected = ?,
                verification_timestamp = ?,
                status = ?,
                notes = COALESCE(?, notes)
            WHERE id = ?""",
            (downloaded_sha256, integrity_match, recompression_detected, now, resolved_status, notes, row_id),
        )
        self.conn.commit()

    def is_uploaded(self, uuid: Optional[str] = None, source_sha256: Optional[str] = None) -> bool:
        """Check if an asset has already been successfully uploaded to Telegram."""
        if uuid:
            row = self.conn.execute(
                "SELECT id FROM uploads WHERE uuid = ? AND status IN ('uploaded', 'verified', 'verified_preview')",
                (uuid,),
            ).fetchone()
            if row:
                return True
        if source_sha256:
            row = self.conn.execute(
                "SELECT id FROM uploads WHERE source_sha256 = ? AND status IN ('uploaded', 'verified', 'verified_preview')",
                (source_sha256,),
            ).fetchone()
            if row:
                return True
        return False

    def get_upload(self, row_id: int) -> Optional[Dict[str, Any]]:
        """Retrieve a single upload record by row ID."""
        row = self.conn.execute("SELECT * FROM uploads WHERE id = ?", (row_id,)).fetchone()
        return dict(row) if row else None

    def get_uploads_by_uuid(self, uuid: str) -> List[Dict[str, Any]]:
        """Retrieve all upload records for a given Apple Photos UUID."""
        rows = self.conn.execute("SELECT * FROM uploads WHERE uuid = ? ORDER BY id", (uuid,)).fetchall()
        return [dict(r) for r in rows]

    def get_all_uploads(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        """Retrieve all upload records, optionally filtered by status."""
        if status:
            rows = self.conn.execute("SELECT * FROM uploads WHERE status = ? ORDER BY id", (status,)).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM uploads ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def close(self):
        self.conn.close()
