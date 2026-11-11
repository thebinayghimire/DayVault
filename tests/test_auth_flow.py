"""
Tests for high-level authentication workflow in dayvault.auth
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from dayvault.auth import run_setup_and_auth, verify_connection


@pytest.mark.asyncio
async def test_run_setup_and_auth_mocked():
    mock_user = MagicMock()
    mock_user.id = 11223344
    mock_user.username = "vault_owner"
    mock_user.first_name = "VaultOwner"
    mock_user.phone = "+12025550199"

    mock_msg = MagicMock()
    mock_msg.id = 999

    mock_client = AsyncMock()
    mock_client.is_authorized.return_value = True
    mock_client.get_saved_messages_destination.return_value = {
        "entity": "mock_input_entity",
        "user_id": 11223344,
        "username": "vault_owner",
        "first_name": "VaultOwner",
        "phone_masked": "****0199",
        "is_self": True,
    }
    mock_client.send_verification_ping.return_value = mock_msg
    mock_client.allow_media_upload = False

    from dayvault.client import MediaUploadBlockedError
    mock_client.send_file.side_effect = MediaUploadBlockedError("BLOCKED")

    with patch("dayvault.auth.get_stored_api_id", return_value=12345678), \
         patch("dayvault.auth.get_stored_api_hash", return_value="abcdef0123456789abcdef0123456789"), \
         patch("dayvault.auth.DayVaultTelegramClient", return_value=mock_client):

        result = await run_setup_and_auth(send_ping=True)

        assert result["user"]["user_id"] == 11223344
        assert result["test"]["saved_messages_verified"] is True
        assert result["test"]["media_uploaded"] is False
        assert result["test"]["media_guard_active"] is True
        assert result["test"]["ping_message_id"] == 999
        assert mock_client.send_verification_ping.called
        assert mock_client.disconnect.called


@pytest.mark.asyncio
async def test_test_connection_only_mocked():
    mock_client = AsyncMock()
    mock_client.is_authorized.return_value = True
    mock_client.get_saved_messages_destination.return_value = {
        "entity": "mock_input_entity",
        "user_id": 11223344,
        "username": "vault_owner",
        "first_name": "VaultOwner",
        "phone_masked": "****0199",
        "is_self": True,
    }

    with patch("dayvault.auth.get_stored_api_id", return_value=12345678), \
         patch("dayvault.auth.get_stored_api_hash", return_value="abcdef0123456789abcdef0123456789"), \
         patch("dayvault.auth.DayVaultTelegramClient", return_value=mock_client):

        res = await verify_connection(send_ping=False)
        assert res["connected"] is True
        assert res["user_id"] == 11223344
        assert res["media_uploaded"] is False
        assert res["ping_message_id"] is None
