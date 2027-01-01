"""
dayvault.sources
~~~~~~~~~~~~~~~~
Pluggable cloud media source providers for DayVault.
"""

from dayvault.sources.base import (
    MediaItem,
    MediaSourceProvider,
    SourceAuthError,
    SourceCancelled,
    SourceError,
)
from dayvault.sources.gphotos_source import (
    GPHOTOS_AUTH_MESSAGE,
    GooglePhotosAuthError,
    GooglePhotosCancelled,
    GooglePhotosError,
    GooglePhotosManager,
    GooglePhotosSource,
)
from dayvault.sources.icloud_source import ICloudSource
from dayvault.sources.usb_source import (
    UsbDeviceLockedError,
    UsbDeviceNotFoundError,
    UsbError,
    UsbPhotosManager,
    UsbSource,
)

__all__ = [
    "GPHOTOS_AUTH_MESSAGE",
    "GooglePhotosAuthError",
    "GooglePhotosCancelled",
    "GooglePhotosError",
    "GooglePhotosManager",
    "GooglePhotosSource",
    "ICloudSource",
    "MediaItem",
    "MediaSourceProvider",
    "SourceAuthError",
    "SourceCancelled",
    "SourceError",
    "UsbDeviceLockedError",
    "UsbDeviceNotFoundError",
    "UsbError",
    "UsbPhotosManager",
    "UsbSource",
]
