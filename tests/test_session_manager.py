"""
Tests for dayvault.session_manager
"""

import os
import stat
import tempfile
from pathlib import Path
from unittest.mock import patch

from dayvault.session_manager import (
    setup_secure_session_directory,
    enforce_session_permissions,
    audit_session_permissions,
    SESSION_NAME,
)


def test_session_directory_permissions(tmp_path):
    with patch.dict(os.environ, {"DAYVAULT_SESSION_DIR": str(tmp_path / "sessions")}):
        session_dir = setup_secure_session_directory()
        assert session_dir.exists()
        mode = stat.S_IMODE(os.stat(session_dir).st_mode)
        assert mode == 0o700


def test_enforce_session_permissions(tmp_path):
    session_dir = tmp_path / "sessions"
    with patch.dict(os.environ, {"DAYVAULT_SESSION_DIR": str(session_dir)}):
        setup_secure_session_directory()

        # Create simulated session file with insecure permissions
        session_file = session_dir / f"{SESSION_NAME}.session"
        session_file.write_text("session-sqlite-data")
        os.chmod(session_file, 0o666)  # insecure

        journal_file = session_dir / f"{SESSION_NAME}.session-journal"
        journal_file.write_text("journal-data")
        os.chmod(journal_file, 0o644)  # insecure

        # Run enforcement
        enforce_session_permissions()

        # Verify hardened permissions
        file_mode = stat.S_IMODE(os.stat(session_file).st_mode)
        assert file_mode == 0o600

        journal_mode = stat.S_IMODE(os.stat(journal_file).st_mode)
        assert journal_mode == 0o600

        # Audit should show all secure
        audit = audit_session_permissions()
        assert audit["session_file_secure"] is True
        assert audit["session_dir_secure"] is True
        assert audit["overall_secure"] is True
