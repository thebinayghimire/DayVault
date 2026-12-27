"""
dayvault.sources.base
~~~~~~~~~~~~~~~~~~~~~
Shared provider protocol and media item model for DayVault sources.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, runtime_checkable


ProgressCallback = Callable[[Dict[str, Any]], None]
CancelCheck = Callable[[], bool]


class SourceError(Exception):
    """Base exception for media source providers."""


class SourceAuthError(SourceError):
    """Raised when provider authentication fails or expires."""


class SourceCancelled(SourceError):
    """Raised when a cooperative cancellation aborts a transfer."""


@dataclass
class MediaItem:
    """Provider-agnostic media item discovered for append-only backup."""

    id: str
    filename: str
    size: int
    created: Optional[datetime]
    item_type: str  # 'movie' or 'image'
    is_video: bool
    asset: Any
    is_live_photo: bool = False
    companion_filename: Optional[str] = None
    companion_size: Optional[int] = None
    source_provider: str = "icloud"
    source_item_id: Optional[str] = None

    @property
    def extension(self) -> str:
        return Path(self.filename).suffix.upper().lstrip(".")


@runtime_checkable
class MediaSourceProvider(Protocol):
    """Contract implemented by iCloud, Google Photos, and future sources."""

    source_name: str

    @property
    def is_authenticated(self) -> bool:
        ...

    def authenticate(self, interactive: bool = False) -> bool:
        ...

    def discover_media(
        self, media_type: str = "all", limit: Optional[int] = None
    ) -> List[Any]:
        ...

    def discover_new_media(
        self,
        tracker: Any,
        media_type: str = "all",
        limit: Optional[int] = None,
    ) -> List[Any]:
        ...

    def stream_to_file(
        self,
        item: Any,
        dest_path: Path,
        chunk_size: int = 1024 * 1024,
        progress_callback: Optional[ProgressCallback] = None,
        should_cancel: Optional[CancelCheck] = None,
    ) -> str:
        ...

    def close(self) -> None:
        ...
