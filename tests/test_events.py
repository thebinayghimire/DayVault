"""
Tests for dayvault.events — bounded history, subscriptions, SSE formatting.
"""

import json
import queue

import pytest

from dayvault.events import EventBus, format_heartbeat, format_retry


def make_bus(**kwargs):
    return EventBus(
        history_size=kwargs.pop("history_size", 10),
        subscriber_queue_size=kwargs.pop("subscriber_queue_size", 8),
        clock=lambda: "2026-11-14T12:00:00.000+00:00",
        id_factory=lambda: "sub-1",
        **kwargs,
    )


def test_publish_assigns_incrementing_ids_and_timestamps():
    bus = make_bus()
    first = bus.publish("one", {"a": 1})
    second = bus.publish("two", level="success")
    assert first.id == 1
    assert second.id == 2
    assert first.timestamp == "2026-11-14T12:00:00.000+00:00"
    assert second.level == "success"
    assert len(bus) == 2


def test_publish_rejects_empty_type_and_normalises_level():
    bus = make_bus()
    with pytest.raises(ValueError):
        bus.publish("")
    event = bus.publish("thing", level="bogus")
    assert event.level == "info"


def test_publish_copies_top_level_data():
    bus = make_bus()
    payload = {"value": 1}
    event = bus.publish("thing", payload)
    payload["value"] = 2
    payload["extra"] = True
    assert event.data["value"] == 1
    assert "extra" not in event.data


def test_history_is_bounded():
    bus = make_bus(history_size=3)
    for index in range(5):
        bus.publish("event", {"index": index})
    assert len(bus) == 3
    recent = bus.recent(10)
    assert [item["data"]["index"] for item in recent] == [4, 3, 2]


def test_recent_filters_and_limits():
    bus = make_bus(history_size=20)
    bus.publish("alpha", level="info")
    bus.publish("beta", level="error")
    bus.publish("alpha", level="error")
    assert [item["type"] for item in bus.recent(10, level="error")] == ["alpha", "beta"]
    assert [item["type"] for item in bus.recent(10, event_type="alpha")] == ["alpha", "alpha"]
    assert len(bus.recent(1)) == 1
    assert bus.recent(0) == []


def test_subscription_receives_live_events():
    bus = make_bus()
    subscription = bus.subscribe()
    bus.publish("hello", {"value": 1})
    event = subscription.get(timeout=1)
    assert event is not None
    assert event.type == "hello"
    assert event.data == {"value": 1}
    subscription.close()
    assert subscription.closed is True


def test_subscription_replays_only_missed_history():
    bus = make_bus()
    bus.publish("one")
    bus.publish("two")
    subscription = bus.subscribe(last_event_id=1)
    assert subscription.get(timeout=1).type == "two"
    with pytest.raises(queue.Empty):
        subscription.get(timeout=0.05)
    subscription.close()


def test_subscription_without_last_id_gets_no_replay():
    bus = make_bus()
    bus.publish("one")
    subscription = bus.subscribe()
    with pytest.raises(queue.Empty):
        subscription.get(timeout=0.05)
    subscription.close()


def test_unsubscribe_stops_delivery():
    bus = make_bus()
    subscription = bus.subscribe()
    bus.publish("one")
    assert subscription.get(timeout=1).type == "one"
    subscription.close()
    bus.publish("two")
    with pytest.raises(queue.Empty):
        subscription.get(timeout=0.05)


def test_slow_subscriber_drops_oldest_events():
    bus = make_bus(history_size=20, subscriber_queue_size=2)
    subscription = bus.subscribe()
    for index in range(1, 6):
        bus.publish("event", {"index": index})
    first = subscription.get(timeout=1)
    second = subscription.get(timeout=1)
    assert first.data["index"] == 4
    assert second.data["index"] == 5
    subscription.close()


def test_close_wakes_subscribers_and_marks_closed():
    bus = make_bus()
    subscription = bus.subscribe()
    bus.close()
    assert bus.closed is True
    assert subscription.get(timeout=1) is None
    # Publishing after close continues to record history but wakes nobody.
    event = bus.publish("after")
    assert event.id == 1
    assert len(bus) == 1


def test_subscribe_after_close_returns_closed_subscription():
    bus = make_bus()
    bus.close()
    subscription = bus.subscribe()
    assert subscription.closed is True
    assert subscription.get(timeout=1) is None


def test_event_to_sse_roundtrip():
    bus = make_bus()
    event = bus.publish("sync_progress", {"percent": 42.5})
    text = event.to_sse()
    assert text.startswith("id: 1\n")
    assert text.endswith("\n\n")
    data_line = [line for line in text.splitlines() if line.startswith("data: ")][0]
    parsed = json.loads(data_line[len("data: "):])
    assert parsed["type"] == "sync_progress"
    assert parsed["data"]["percent"] == 42.5


def test_format_heartbeat_and_retry():
    heartbeat = format_heartbeat("2026-11-14T12:00:00Z")
    assert heartbeat.startswith(": heartbeat ")
    assert heartbeat.endswith("\n\n")
    assert format_retry(1200) == "retry: 1200\n\n"
    assert format_retry(1) == "retry: 250\n\n"
