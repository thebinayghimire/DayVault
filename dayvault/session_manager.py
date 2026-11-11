"""
dayvault.session_manager
~~~~~~~~~~~~~~~~~~~~~~~~
Handles secure file storage and restrictive filesystem permissions (0700/0600)
for Telethon SQLite session files.
"""

import os
import stat
from pathlib import Path
from typing import Dict, Any, List

DEFAULT_DAYVAULT_DIR = Path.home() / ".dayvault"
DEFAULT_SESSIONS_DIR = DEFAULT_DAYVAULT_DIR / "sessions"
SESSION_NAME = "telegram_client"


def get_session_dir() -> Path:
    """Return the configured or default session directory."""
    custom_dir = os.environ.get("DAYVAULT_SESSION_DIR")
    if custom_dir:
        return Path(custom_dir).expanduser().resolve()
    return DEFAULT_SESSIONS_DIR


def get_session_base_path() -> Path:
    """
    Return the base path for Telethon (without the .session extension).
    Telethon appends '.session' automatically.
    """
    return get_session_dir() / SESSION_NAME


def get_actual_session_file() -> Path:
    """Return the full path to the primary .session SQLite file."""
    return get_session_dir() / f"{SESSION_NAME}.session"


def setup_secure_session_directory() -> Path:
    """
    Ensure the session directory exists with restrictive permissions (0700).
    Also sets the process umask to 0077 so newly created files default to 0600.
    """
    # Restrict new file creation for this process
    os.umask(0o077)

    # Ensure parent ~/.dayvault directory has 0700 if created
    parent_dir = DEFAULT_DAYVAULT_DIR
    parent_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(parent_dir, 0o700)
    except OSError:
        pass

    session_dir = get_session_dir()
    session_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(session_dir, 0o700)
    except OSError:
        pass

    return session_dir


def enforce_session_permissions() -> List[str]:
    """
    Enforce chmod 0700 on session directories and chmod 0600 on all
    session-related files (.session, journal, wal, shm).
    Returns list of modified or verified files.
    """
    setup_secure_session_directory()
    session_dir = get_session_dir()
    modified: List[str] = []

    # Enforce directory mode 0700
    try:
        current_dir_mode = stat.S_IMODE(os.stat(session_dir).st_mode)
        if current_dir_mode != 0o700:
            os.chmod(session_dir, 0o700)
        modified.append(f"DIR: {session_dir} (mode: 0700)")
    except OSError:
        pass

    # Enforce file mode 0600 on any session files in the directory
    if session_dir.exists():
        for item in session_dir.iterdir():
            if item.is_file() and (item.name.startswith(SESSION_NAME) or item.suffix in [".session", ".journal", ".wal", ".shm"]):
                try:
                    current_file_mode = stat.S_IMODE(os.stat(item).st_mode)
                    if current_file_mode != 0o600:
                        os.chmod(item, 0o600)
                    modified.append(f"FILE: {item.name} (mode: 0600)")
                except OSError:
                    pass

    return modified


def audit_session_permissions() -> Dict[str, Any]:
    """
    Audit and inspect current filesystem permissions for security compliance.
    """
    session_dir = get_session_dir()
    session_file = get_actual_session_file()

    results: Dict[str, Any] = {
        "session_dir": str(session_dir),
        "session_dir_exists": session_dir.exists(),
        "session_dir_mode": None,
        "session_dir_secure": False,
        "session_file": str(session_file),
        "session_file_exists": session_file.exists(),
        "session_file_mode": None,
        "session_file_secure": False,
        "associated_files": [],
        "overall_secure": True,
    }

    if session_dir.exists():
        mode = stat.S_IMODE(os.stat(session_dir).st_mode)
        results["session_dir_mode"] = oct(mode)
        results["session_dir_secure"] = (mode == 0o700)
        if mode != 0o700:
            results["overall_secure"] = False

        for f in session_dir.iterdir():
            if f.is_file():
                f_mode = stat.S_IMODE(os.stat(f).st_mode)
                is_secure = (f_mode == 0o600)
                results["associated_files"].append({
                    "name": f.name,
                    "mode": oct(f_mode),
                    "secure": is_secure,
                })
                if not is_secure:
                    results["overall_secure"] = False

    if session_file.exists():
        f_mode = stat.S_IMODE(os.stat(session_file).st_mode)
        results["session_file_mode"] = oct(f_mode)
        results["session_file_secure"] = (f_mode == 0o600)
    else:
        # If file doesn't exist yet, it will be created securely
        results["session_file_mode"] = "NOT_CREATED_YET"
        results["session_file_secure"] = True

    return results
