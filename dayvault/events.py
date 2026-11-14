"""
dayvault.events
~~~~~~~~~~~~~~~
Thread-safe, bounded event bus used by the scheduler, sync coordinator, HTTP
API and Server-Sent Events (SSE) clients.

The bus is intentionally process-local. Events are never written to disk and
never contain credentials.
"""

from __future__ import annotations

import datetime as _dt
import json
import queue
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional

SCHEMA_VERSION = 1


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class Event:
    """A single structured event."""

    id: int
    type: str
    level: str
    timestamp: str
    data: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        res: Dict[str, Any] = {
            "id": self.id,
            "type": self.type,
            "event_type": self.type,
            "level": self.level,
            "timestamp": self.timestamp,
            "data": self.data,
        }
        for k, v in self.data.items():
            if k not in res:
                res[k] = v
        if self.type in ("sync_item_uploaded", "sync_item_failed"):
            res["event_type"] = "file_complete"
        elif self.type in ("sync_completed", "sync_finished"):
            res["event_type"] = "session_complete"
        elif self.type in ("sync_staging_cleanup", "staging_cleanup"):
            res["event_type"] = "buffer_purged"
            res["buffer_purged"] = True
        elif self.type in ("sync_item_progress", "sync_progress"):
            res["event_type"] = "sync_progress"
        return res

    def to_sse(self) -> str:
        payload = json.dumps(
            self.to_dict(),
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        return f"id: {self.id}\ndata: {payload}\n\n"


class Subscription:
    """A bounded subscriber queue returned by :meth:`EventBus.subscribe`."""

    def __init__(self, bus: "EventBus", queue_obj: "queue.Queue[Optional[Event]]"):
        self._bus = bus
        self.queue = queue_obj
        self.closed = False

    def get(self, timeout: Optional[float] = None) -> Optional[Event]:
        return self.queue.get(timeout=timeout)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._bus.unsubscribe(self)


class EventBus:
    """
    Publish/subscribe event bus with a bounded replay history.

    - ``history_size`` controls reconnection replay.
    - Each subscriber has a bounded queue; when full, the oldest event in that
      subscriber's queue is discarded so a slow browser cannot block uploads.
    """

    def __init__(
        self,
        history_size: int = 500,
        subscriber_queue_size: int = 256,
        clock: Optional[Callable[[], str]] = None,
        id_factory: Optional[Callable[[], str]] = None,
    ):
        self.history_size = max(1, int(history_size))
        self.subscriber_queue_size = max(1, int(subscriber_queue_size))
        self._clock = clock or utc_now_iso
        self._id_factory = id_factory or (lambda: uuid.uuid4().hex)
        self._lock = threading.RLock()
        self._next_id = 1
        self._history: Deque[Event] = deque(maxlen=self.history_size)
        self._subscribers: Dict[str, Subscription] = {}
        self._closed = False

    # ------------------------------------------------------------------
    # Publication
    # ------------------------------------------------------------------
    def publish(
        self,
        event_type: str,
        data: Optional[Dict[str, Any]] = None,
        level: str = "info",
    ) -> Event:
        """Publish an event and fan it out to every subscriber."""
        if not event_type or not isinstance(event_type, str):
            raise ValueError("event_type must be a non-empty string")
        if level not in {"debug", "info", "success", "warning", "error"}:
            level = "info"

        with self._lock:
            event = Event(
                id=self._next_id,
                type=event_type,
                level=level,
                timestamp=self._clock(),
                data=dict(data or {}),
            )
            self._next_id += 1
            self._history.append(event)

            if not self._closed:
                for subscription in list(self._subscribers.values()):
                    self._enqueue(subscription, event)
            return event

    def _enqueue(self, subscription: Subscription, event: Optional[Event]) -> None:
        if subscription.closed:
            return
        try:
            subscription.queue.put_nowait(event)
        except queue.Full:
            # Drop the oldest event for this subscriber, then retry once.
            try:
                subscription.queue.get_nowait()
            except queue.Empty:
                pass
            try:
                subscription.queue.put_nowait(event)
            except queue.Full:
                pass

    # ------------------------------------------------------------------
    # Subscription
    # ------------------------------------------------------------------
    def subscribe(self, last_event_id: Optional[int] = None) -> Subscription:
        """Create a subscriber, optionally replaying missed history."""
        q: "queue.Queue[Optional[Event]]" = queue.Queue(maxsize=self.subscriber_queue_size)
        subscription = Subscription(self, q)
        subscriber_id = self._id_factory()

        with self._lock:
            if self._closed:
                subscription.closed = True
                q.put_nowait(None)
                return subscription
            self._subscribers[subscriber_id] = subscription
            if last_event_id is not None:
                for event in self._history:
                    if event.id > last_event_id:
                        self._enqueue(subscription, event)
        subscription.subscriber_id = subscriber_id  # type: ignore[attr-defined]
        return subscription

    def unsubscribe(self, subscription: Subscription) -> None:
        subscriber_id = getattr(subscription, "subscriber_id", None)
        with self._lock:
            if subscriber_id and self._subscribers.get(subscriber_id) is subscription:
                self._subscribers.pop(subscriber_id, None)
            subscription.closed = True

    # ------------------------------------------------------------------
    # Queries / lifecycle
    # ------------------------------------------------------------------
    def recent(
        self,
        limit: int = 50,
        level: Optional[str] = None,
        event_type: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        limit = max(0, min(int(limit), self.history_size))
        if limit == 0:
            return []
        with self._lock:
            items: Iterable[Event] = reversed(self._history)
            result: List[Dict[str, Any]] = []
            for event in items:
                if level and event.level != level:
                    continue
                if event_type and event.type != event_type:
                    continue
                result.append(event.to_dict())
                if len(result) >= limit:
                    break
            return result

    def close(self) -> None:
        """Close the bus and wake every waiting SSE subscriber."""
        with self._lock:
            self._closed = True
            for subscription in list(self._subscribers.values()):
                try:
                    subscription.queue.put_nowait(None)
                except queue.Full:
                    try:
                        subscription.queue.get_nowait()
                        subscription.queue.put_nowait(None)
                    except (queue.Empty, queue.Full):
                        pass
            self._subscribers.clear()

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def __len__(self) -> int:
        with self._lock:
            return len(self._history)


def format_heartbeat(timestamp: Optional[str] = None) -> str:
    """Return an SSE comment line used as a heartbeat."""
    return f": heartbeat {timestamp or utc_now_iso()}\n\n"


def format_retry(milliseconds: int = 3000) -> str:
    """Return an SSE retry directive."""
    return f"retry: {max(250, int(milliseconds))}\n\n"
