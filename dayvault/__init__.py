"""
DayVault - Secure Telegram configuration and backup system.
"""

from dayvault.keychain import (
    get_telegram_credentials,
    store_credentials,
    clear_credentials,
    get_stored_api_id,
    get_stored_api_hash,
)
from dayvault.session_manager import (
    enforce_session_permissions,
    audit_session_permissions,
)
from dayvault.client import (
    DayVaultTelegramClient,
    MediaUploadBlockedError,
)
from dayvault.photos import (
    ApplePhotosManager,
    compute_sha256,
)
from dayvault.sample_media import (
    run_discovery_and_export_test,
    generate_sample_mp4_video,
)
from dayvault.icloud import (
    ICloudMediaItem,
    ICloudPhotosManager,
    ICloudZeroStorageUploader,
)

__version__ = "0.3.0"
__all__ = [
    "get_telegram_credentials",
    "store_credentials",
    "clear_credentials",
    "get_stored_api_id",
    "get_stored_api_hash",
    "enforce_session_permissions",
    "audit_session_permissions",
    "DayVaultTelegramClient",
    "MediaUploadBlockedError",
    "ApplePhotosManager",
    "compute_sha256",
    "run_discovery_and_export_test",
    "generate_sample_mp4_video",
]
