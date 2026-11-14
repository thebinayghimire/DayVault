"""
Tests for dayvault.keychain

All tests that touch Keychain use a mock keyring backend to prevent
wiping real production credentials stored in macOS Keychain.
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
    """Test store/retrieve/clear using a mock keyring to avoid touching real Keychain."""
    fake_store = {}

    def mock_set(service, account, password):
        fake_store[(service, account)] = password

    def mock_get(service, account):
        return fake_store.get((service, account))

    def mock_delete(service, account):
        fake_store.pop((service, account), None)

    with patch("dayvault.keychain.keyring.set_password", side_effect=mock_set), \
         patch("dayvault.keychain.keyring.get_password", side_effect=mock_get), \
         patch("dayvault.keychain.keyring.delete_password", side_effect=mock_delete):

        test_id = 98765432
        test_hash = "abcdef0123456789abcdef0123456789"

        store_credentials(test_id, test_hash)
        assert get_stored_api_id() == test_id
        assert get_stored_api_hash() == test_hash

        clear_credentials()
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
    """Ensure KeychainError is raised when credentials absent and prompting disabled."""
    with patch("dayvault.keychain.keyring.get_password", return_value=None):
        with pytest.raises(KeychainError, match="not found in macOS Keychain"):
            get_telegram_credentials(prompt_if_missing=False)


def test_prompt_credentials_privately_mock():
    """Test the interactive credential prompt with mocked getpass and keyring."""
    fake_store = {}

    def mock_set(service, account, password):
        fake_store[(service, account)] = password

    def mock_get(service, account):
        return fake_store.get((service, account))

    with patch("dayvault.keychain.keyring.get_password", side_effect=mock_get), \
         patch("dayvault.keychain.keyring.set_password", side_effect=mock_set), \
         patch("getpass.getpass") as mock_getpass:
        mock_getpass.side_effect = ["12345678", "abcdef0123456789abcdef0123456789"]

        api_id, api_hash = get_telegram_credentials(prompt_if_missing=True)
        assert api_id == 12345678
        assert api_hash == "abcdef0123456789abcdef0123456789"


def test_store_and_retrieve_apple_credentials():
    """Test store/retrieve/clear of Apple ID credentials using mock keyring."""
    fake_store = {}

    def mock_set(service, account, password):
        fake_store[(service, account)] = password

    def mock_get(service, account):
        return fake_store.get((service, account))

    def mock_delete(service, account):
        fake_store.pop((service, account), None)

    with patch("dayvault.keychain.keyring.set_password", side_effect=mock_set), \
         patch("dayvault.keychain.keyring.get_password", side_effect=mock_get), \
         patch("dayvault.keychain.keyring.delete_password", side_effect=mock_delete):

        from dayvault.keychain import (
            store_apple_credentials,
            get_stored_apple_id,
            get_stored_apple_password,
            clear_apple_credentials,
        )

        test_apple_id = "testuser@icloud.com"
        test_password = "supersecretapplepassword"

        store_apple_credentials(test_apple_id, test_password)
        assert get_stored_apple_id() == test_apple_id
        assert get_stored_apple_password() == test_password

        clear_apple_credentials()
        assert get_stored_apple_id() is None
        assert get_stored_apple_password() is None

