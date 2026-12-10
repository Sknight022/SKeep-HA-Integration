"""Reminder messages from SKeep → HA events (custom_components/skeep/reminders.py). Plain Python, no HA needed."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import importlib.util
from pathlib import Path
import sys

_spec = importlib.util.spec_from_file_location(
    "skeep_reminders", Path(__file__).resolve().parents[1] / "custom_components" / "skeep" / "reminders.py"
)
rm = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
sys.modules["skeep_reminders"] = rm
_spec.loader.exec_module(rm)  # type: ignore[union-attr]

NOW = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)


def msg(**kw):
    return {"type": "reminder", "seq": 7, "key": "due:abc:2026-12-10T08:00:00.000Z", "event": "due", "id": "abc",
            "text": "bins out", "due": "2026-12-10T08:00:00.000Z", "urgent": True, **kw}


def test_a_message_becomes_the_event_and_is_acked():
    data, ack = rm.ReminderRelay().handle(msg(), NOW)
    assert data == {"event": "due", "id": "abc", "text": "bins out", "due": "2026-12-10T08:00:00.000Z", "urgent": True}
    assert ack == {"type": "reminder_ack", "seq": 7}


def test_a_resent_message_is_acked_again_but_fires_once():
    relay = rm.ReminderRelay()
    assert relay.handle(msg(), NOW)[0] is not None
    data, ack = relay.handle(msg(), NOW + timedelta(minutes=2))
    assert data is None
    assert ack == {"type": "reminder_ack", "seq": 7}
    # The same reminder snoozed and due again is a new key: it fires.
    assert relay.handle(msg(key="due:abc:2026-12-10T09:00:00.000Z", seq=9), NOW)[0] is not None
    # Repeats are only remembered for a few days.
    assert relay.handle(msg(), NOW + timedelta(days=4))[0] is not None


def test_closed_and_test_and_nonsense():
    relay = rm.ReminderRelay()
    assert relay.handle(msg(event="closed", key="closed:abc:x"), NOW)[0]["event"] == "closed"
    data, ack = relay.handle({"type": "reminder", "event": "test", "id": "test", "key": "test:1", "text": "hi", "due": None, "urgent": False}, NOW)
    assert data["event"] == "test" and ack is None  # tests aren't queued in SKeep, so there's nothing to ack
    assert relay.handle(msg(event="explode", key="x"), NOW) == (None, {"type": "reminder_ack", "seq": 7})
    assert relay.handle(msg(id=None, key="y"), NOW)[0] is None
    assert relay.handle(msg(seq=True, key="z"), NOW)[1] is None


def test_snooze_time_is_fixed_when_the_button_is_pressed():
    assert rm.snooze_until(NOW) == NOW + timedelta(hours=1)
    assert rm.snooze_until(NOW, minutes=10) == NOW + timedelta(minutes=10)
    later = NOW + timedelta(days=1)
    assert rm.snooze_until(NOW, minutes=10, until=later) == later
