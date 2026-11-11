"""
Tests for dayvault.keychain
"""

import pytest
from unittest.mock import patch, MagicMock
from dayvault.keychain import (
    KEYCHAIN_SERVICE,
    ACCOUNT_API_ID,
    ACCOUNT_API_HASH,
    store_credentials,
    get_stored_api_id,
    get_stored_api_hash,
    mask_secret,
    clear_credentials,
    get_telegram_credentials,
    KeychainError,
)


def test_mask_secret():
    assert mask_secret(None) == "[NOT CONFIGURED]"
    assert mask_secret("") == "[NOT CONFIGURED]"
    assert mask_secret("1234") == "****"
    assert mask_secret("12345678") == "****5678"
    assert mask_secret("abcdef0123456789abcdef0123456789") == "****************************6789"


def test_store_and_retrieve_credentials():
    test_id = 98765432
    test_hash = "abcdef0123456789abcdef0123456789"

    try:
        store_credentials(test_id, test_hash)
        assert get_stored_api_id() == test_id
        assert get_stored_api_hash() == test_hash
    finally:
        clear_credentials()

    # After clear
    assert get_stored_api_id() is None
    assert get_stored_api_hash() is None


def test_store_invalid_credentials():
    with pytest.raises(ValueError, match="positive integer"):
        store_credentials("not_a_number", "abcdef0123456789abcdef0123456789")

    with pytest.raises(ValueError, match="positive integer"):
        store_credentials(-5, "abcdef0123456789abcdef0123456789")

    with pytest.raises(ValueError, match="unexpectedly short"):
        store_credentials(12345, "short")


def test_get_telegram_credentials_no_prompt_when_missing():
    clear_credentials()
    with pytest.raises(KeychainError, match="not found in macOS Keychain"):
        get_telegram_credentials(prompt_if_missing=False)


def test_prompt_credentials_privately_mock():
    with patch("getpass.getpass") as mock_getpass:
        mock_getpass.side_effect = ["12345678", "abcdef0123456789abcdef0123456789"]
        try:
            api_id, api_hash = get_telegram_credentials(prompt_if_missing=True)
            assert api_id == 12345678
            assert api_hash == "abcdef0123456789abcdef0123456789"
        finally:
            clear_credentials()
