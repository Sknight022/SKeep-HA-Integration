"""Reminder messages from SKeep → the `skeep_reminder` HA event. Plain Python, so it's tested without HA.

SKeep sends {type:"reminder", seq, key, event, id, text, due, urgent} over the WebSocket, where event is
"scheduled" (made in SKeep: add it to the calendar), "due" (notify the phone), "closed" (done, snoozed or deleted:
clear the notification) or "test". We fire one HA event per message and answer {type:"reminder_ack", seq}.
SKeep sends a message again if the ack got lost, so `key` repeats are acked but not fired twice.
The owner's automation (generated in SKeep's Settings → Reminders) does the rest.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

EVENT_REMINDER = "skeep_reminder"
EVENTS = ("scheduled", "due", "closed", "test")
REMEMBER = timedelta(days=3)


class ReminderRelay:
    def __init__(self) -> None:
        self._seen: dict[str, datetime] = {}

    def handle(self, msg: dict[str, Any], now: datetime) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Returns (event data to fire, or None for a repeat or nonsense; the ack to send, or None)."""
        seq = msg.get("seq")
        ack = {"type": "reminder_ack", "seq": seq} if isinstance(seq, int) and not isinstance(seq, bool) else None
        event = msg.get("event")
        if event not in EVENTS or not isinstance(msg.get("id"), str):
            return None, ack
        for k, t in list(self._seen.items()):
            if now - t > REMEMBER:
                del self._seen[k]
        key = str(msg.get("key") or "")
        if key and key in self._seen:
            return None, ack
        if key:
            self._seen[key] = now
        data = {
            "event": event,
            "id": msg["id"],
            "text": str(msg.get("text") or ""),
            "due": msg.get("due"),
            "urgent": bool(msg.get("urgent")),
        }
        return data, ack


def snooze_until(now: datetime, minutes: float | None = None, until: datetime | None = None) -> datetime:
    """When a snoozed reminder is due again. Worked out when the button is pressed, so a press that waits in the
    outbox (SKeep was off) still means "an hour after I pressed it", not after SKeep came back."""
    if until is not None:
        return until
    return now + timedelta(minutes=minutes if minutes and minutes > 0 else 60)
