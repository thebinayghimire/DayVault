"""
Tests for dayvault.client security guards and credential redaction
"""

import asyncio
import logging
import pytest
from dayvault.client import (
    CredentialSanitizingFilter,
    DayVaultTelegramClient,
    MediaUploadBlockedError,
)


def test_credential_sanitizing_filter():
    secret_id = "12345678"
    secret_hash = "abcdef0123456789abcdef0123456789"
    log_filter = CredentialSanitizingFilter([secret_id, secret_hash])

    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=10,
        msg=f"Connecting with API_ID={secret_id} and API_HASH={secret_hash} for phone +15551234567",
        args=(),
        exc_info=None,
    )

    log_filter.filter(record)
    msg = record.getMessage()

    # Verify secrets were never emitted in full
    assert secret_id not in msg
    assert secret_hash not in msg
    assert "****5678" in msg
    assert "****************************6789" in msg
    assert "+1555" in msg
    assert "1234" not in msg  # middle digits masked


@pytest.mark.asyncio
async def test_media_upload_guard():
    client = DayVaultTelegramClient(
        api_id=12345678,
        api_hash="abcdef0123456789abcdef0123456789",
        allow_media_upload=False,
    )

    with pytest.raises(MediaUploadBlockedError, match="BLOCKED: Uploading media/files is disabled"):
        await client.send_file("personal_photo.jpg")
