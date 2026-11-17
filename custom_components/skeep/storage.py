"""What the integration remembers between restarts (HA's .storage/skeep.<entry id>).

- lists:  per mirrored to-do list, the SKeep note id and the last-synced snapshot (see mirror.py)
- outbox: notes and reminders made while SKeep was unreachable, sent when it's back
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN, STORAGE_VERSION


class SkeepData:
    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}")
        self.lists: dict[str, dict[str, Any]] = {}
        self.outbox: list[dict[str, Any]] = []

    async def load(self) -> None:
        raw = await self._store.async_load() or {}
        self.lists = dict(raw.get("lists", {}))
        self.outbox = list(raw.get("outbox", []))

    async def save(self) -> None:
        await self._store.async_save({"lists": self.lists, "outbox": self.outbox})

    async def remove(self) -> None:
        await self._store.async_remove()
