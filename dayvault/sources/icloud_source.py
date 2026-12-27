"""
dayvault.sources.icloud_source
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Adapter wrapping ``dayvault.icloud.ICloudPhotosManager`` as a ``MediaSourceProvider``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, List, Optional

from dayvault.icloud import (
    ICloudMediaItem,
    ICloudPhotosManager,
    stream_icloud_asset_to_file,
)
from dayvault.sources.base import CancelCheck, ProgressCallback


class ICloudSource:
    """Append-only Apple iCloud Photos provider."""

    source_name = "icloud"

    def __init__(self, manager: Optional[ICloudPhotosManager] = None):
        self.manager = manager or ICloudPhotosManager()

    @property
    def is_authenticated(self) -> bool:
        return self.manager.is_authenticated

    def authenticate(self, interactive: bool = False) -> bool:
        return self.manager.authenticate(interactive=interactive)

    def discover_media(
        self, media_type: str = "all", limit: Optional[int] = None
    ) -> List[ICloudMediaItem]:
        return self.manager.discover_media(media_type=media_type, limit=limit)

    def discover_new_media(
        self,
        tracker: Any,
        media_type: str = "all",
        limit: Optional[int] = None,
    ) -> List[ICloudMediaItem]:
        return self.manager.discover_new_media(
            tracker=tracker, media_type=media_type, limit=limit
        )

    def stream_to_file(
        self,
        item: Any,
        dest_path: Path,
        chunk_size: int = 1024 * 1024,
        progress_callback: Optional[ProgressCallback] = None,
        should_cancel: Optional[CancelCheck] = None,
    ) -> str:
        return stream_icloud_asset_to_file(
            item,
            dest_path,
            chunk_size=chunk_size,
            progress_callback=progress_callback,
            should_cancel=should_cancel,
        )

    def close(self) -> None:
        self.manager.close()
