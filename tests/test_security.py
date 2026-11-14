"""
Tests for dayvault.security — sanitisation, redaction, and host checks.
"""

import os
import stat
from pathlib import Path

from dayvault.security import (
    chmod_private,
    is_loopback_host,
    mask_account_id,
    redact_secrets,
    safe_int,
    sanitize_error,
    sanitize_filename,
    sanitize_text,
)


def test_sanitize_text_strips_control_characters_and_collapses_whitespace():
    assert sanitize_text("hello\x00\x07  world\n\tagain") == "hello world again"


def test_sanitize_text_replaces_home_directory():
    home = str(Path.home())
    result = sanitize_text(f"failed at {home}/.dayvault/dayvault.db")
    assert home not in result
    assert result == "failed at ~/.dayvault/dayvault.db"


def test_sanitize_text_truncates_with_ellipsis():
    result = sanitize_text("a" * 100, max_length=20)
    assert len(result) == 20
    assert result.endswith("…")


def test_sanitize_text_handles_none_and_empty():
    assert sanitize_text(None) == ""
    assert sanitize_text("") == ""


def test_redact_secrets_masks_key_value_pairs():
    text = "api_hash=deadbeef password: hunter2 token=abc123"
    redacted = redact_secrets(text)
    assert "deadbeef" not in redacted
    assert "hunter2" not in redacted
    assert "abc123" not in redacted
    assert redacted.count("[REDACTED]") == 3


def test_redact_secrets_preserves_sha256_hashes():
    digest = "a" * 64
    assert digest in redact_secrets(f"source {digest} accepted")


def test_redact_secrets_masks_phone_numbers():
    redacted = redact_secrets("contact +15551234567 now")
    assert "+15551234567" not in redacted
    assert "****" in redacted


def test_sanitize_error_includes_type_and_message():
    result = sanitize_error(ValueError("bad api_hash=secret"))
    assert result.startswith("ValueError:")
    assert "secret" not in result


def test_sanitize_error_uses_type_when_message_empty():
    assert sanitize_error(RuntimeError()) == "RuntimeError"


def test_sanitize_filename_strips_directories_and_traversal():
    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename("C:\\Users\\me\\IMG_0001.HEIC") == "IMG_0001.HEIC"
    assert sanitize_filename("..") == "_"
    assert sanitize_filename("") == "unknown"
    assert sanitize_filename(None) == "unknown"


def test_sanitize_filename_truncates_but_keeps_suffix():
    name = "x" * 400 + ".HEIC"
    result = sanitize_filename(name)
    assert len(result) <= 255
    assert result.endswith(".HEIC")


def test_mask_account_id():
    assert mask_account_id("1234567890") == "******7890"
    assert mask_account_id("123") == "***"
    assert mask_account_id(None) is None
    assert mask_account_id("no-digits") is None


def test_is_loopback_host():
    for host in ("127.0.0.1", "localhost", "LOCALHOST", "::1", "[::1]"):
        assert is_loopback_host(host) is True
    for host in ("0.0.0.0", "192.168.1.10", "evil.example.com", "", None):
        assert is_loopback_host(host) is False


def test_safe_int_rejects_bools_and_junk():
    assert safe_int(True, 5) == 5
    assert safe_int(None, 7) == 7
    assert safe_int("12") == 12
    assert safe_int("nope", 3) == 3
    assert safe_int(2.9) == 2


def test_chmod_private_sets_mode(tmp_path):
    target = tmp_path / "secret.txt"
    target.write_text("x")
    chmod_private(target, 0o600)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_chmod_private_is_best_effort(tmp_path):
    # Missing path should not raise.
    chmod_private(tmp_path / "missing.txt", 0o600)
    assert not os.path.exists(tmp_path / "missing.txt")
