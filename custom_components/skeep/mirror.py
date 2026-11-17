"""Mirrors one HA to-do list into one SKeep checklist note, both ways (brief section 4.2).

Where item identity lives: here, in HA's storage (.storage/skeep.<entry id>), not in SKeep. Per list it keeps
the note id, the note body last written and one {uid, text, checked} per checklist line of that body. SKeep's
note stays plain Markdown and SKeep needs no HA-specific tables. If this storage is ever lost, the next sync
pairs items up by text again (todo_sync.plan_sync with an empty snapshot), so nothing is duplicated or removed.

Triggers: the list changing in HA (instantly, through the to-do entity's update listener), a `changed` from
SKeep's WebSocket for this note, every (re)connect, and every 5 minutes as a safety net.

Writes to SKeep only go through /api/sync/push with the note as read just before (baseVersion + base), and with
retryOnConflict: if the owner edits the note in the same instant, SKeep refuses this write, and the next sync
reads the note again and merges. Writes to HA go through the todo.* actions.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import logging
from typing import TYPE_CHECKING
from uuid import uuid4

from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval

from .api import SkeepAuthError, SkeepClient, SkeepConnectionError
from .todo_sync import Item, Plan, assign_uids, clean_text, plan_sync

if TYPE_CHECKING:
    from .storage import SkeepData

_LOGGER = logging.getLogger(__name__)

# todo.TodoListEntityFeature values (not imported, so a missing todo integration can't break loading).
CREATE, DELETE, UPDATE = 1, 2, 4

HA_DELAY = 1.0  # after a change in HA
SKEEP_DELAY = 2.0  # after a change in SKeep (lets typing settle)
EMPTY_RECHECK = 20.0  # HA suddenly shows an empty list: look again before removing everything from the note


class TodoMirror:
    def __init__(self, hass: HomeAssistant, client: SkeepClient, data: SkeepData, entity_id: str, *, create_task) -> None:
        self.hass = hass
        self.client = client
        self.data = data
        self.entity_id = entity_id
        self._create_task = create_task
        self._lock = asyncio.Lock()
        self._timer: asyncio.TimerHandle | None = None
        self._timer_at = 0.0
        self._task: asyncio.Task | None = None
        self._again = False
        self._stopped = False
        self._unsubs: list[CALLBACK_TYPE] = []
        self._entity_unsub: CALLBACK_TYPE | None = None
        self._empty_seen = False
        self._warned: set[str] = set()
        self.last_error: str | None = None
        self.last_sync: datetime | None = None

    @property
    def note_id(self) -> str | None:
        snap = self.data.lists.get(self.entity_id)
        return snap["note_id"] if snap else None

    # ---- lifecycle ------------------------------------------------------------------------------------

    @callback
    def start(self) -> None:
        self._unsubs.append(async_track_state_change_event(self.hass, [self.entity_id], self._state_changed))
        self._unsubs.append(async_track_time_interval(self.hass, self._every_5_minutes, timedelta(minutes=5)))
        self._subscribe_entity()

    @callback
    def _every_5_minutes(self, _now: datetime) -> None:
        # @callback matters: without it HA would run this in a worker thread.
        self.schedule(0)

    @callback
    def stop(self) -> None:
        self._stopped = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._entity_unsub:
            self._entity_unsub()
            self._entity_unsub = None
        if self._timer:
            self._timer.cancel()
            self._timer = None

    @callback
    def _subscribe_entity(self) -> None:
        """Listen to the to-do entity's own item updates: they fire on renames too, which don't change its state."""
        if self._entity_unsub is not None:
            return
        component = self.hass.data.get("todo")
        entity = component.get_entity(self.entity_id) if component is not None else None
        if entity is not None and hasattr(entity, "async_subscribe_updates"):
            self._entity_unsub = entity.async_subscribe_updates(self._items_updated)

    @callback
    def _items_updated(self, _items) -> None:
        self.schedule(HA_DELAY)

    @callback
    def _state_changed(self, event: Event[EventStateChangedData]) -> None:
        if event.data["old_state"] is None and self._entity_unsub is not None:
            # The list was re-created (e.g. its integration reloaded): listen to the new entity object.
            self._entity_unsub()
            self._entity_unsub = None
        self._subscribe_entity()
        self.schedule(HA_DELAY)

    @callback
    def schedule(self, delay: float) -> None:
        """Sync after `delay` seconds. Several triggers close together become one sync."""
        if self._stopped:
            return
        loop = self.hass.loop
        at = loop.time() + delay
        if self._timer is not None:
            if self._timer_at <= at:
                return
            self._timer.cancel()
        self._timer_at = at
        self._timer = loop.call_at(at, self._fire)

    @callback
    def _fire(self) -> None:
        self._timer = None
        if self._task is not None and not self._task.done():
            self._again = True
            return
        self._task = self._create_task(self._run(), f"skeep sync {self.entity_id}")

    async def _run(self) -> None:
        while not self._stopped:
            self._again = False
            try:
                async with self._lock:
                    await self.sync()
                self.last_error = None
            except (SkeepConnectionError, SkeepAuthError) as err:
                self.last_error = str(err)
                _LOGGER.debug("SKeep unreachable; %s syncs when it's back: %s", self.entity_id, err)
            except Exception as err:  # noqa: BLE001 - log and carry on; the next trigger tries again
                self.last_error = str(err) or type(err).__name__
                _LOGGER.exception("Syncing %s with SKeep failed", self.entity_id)
            if not self._again:
                break

    # ---- one sync ---------------------------------------------------------------------------------------

    async def _read_ha(self) -> list[Item] | None:
        state = self.hass.states.get(self.entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return None
        resp = await self.hass.services.async_call(
            "todo", "get_items", {"entity_id": self.entity_id}, blocking=True, return_response=True
        )
        raw = (resp or {}).get(self.entity_id, {}).get("items", [])
        return [Item(i["uid"], clean_text(i.get("summary") or ""), i.get("status") == "completed") for i in raw if i.get("uid")]

    def _features(self) -> int:
        state = self.hass.states.get(self.entity_id)
        return int(state.attributes.get("supported_features", 0)) if state else 0

    def _list_name(self) -> str:
        state = self.hass.states.get(self.entity_id)
        return state.name if state else self.entity_id

    async def sync(self) -> None:
        ha_items = await self._read_ha()
        if ha_items is None:
            return  # the list isn't available right now (its integration is loading or offline)

        snap = self.data.lists.get(self.entity_id)
        if snap is None:
            # Remember the note id before creating the note, so a crash in between can't make a second note.
            snap = {"note_id": uuid4().hex, "version": 0, "body": "", "items": []}
            self.data.lists[self.entity_id] = snap
            await self.data.save()

        note = await self.client.get_note(snap["note_id"])
        trashed = bool(note and note.get("deletedAt"))
        if note is None:
            base, body = [], ""  # new note (or gone from SKeep): start from HA's list, remove nothing from HA
        elif trashed:
            base, body = _items(snap), snap["body"]  # put it back with HA's list (untick the list in options to stop)
        else:
            base, body = _items(snap), note["body"]

        if not ha_items and any(b.uid for b in base):
            if not self._empty_seen:
                self._empty_seen = True
                self.schedule(EMPTY_RECHECK)
                return
        self._empty_seen = False

        plan = plan_sync(base, ha_items, body)

        version = note["version"] if note else 0
        if note is None or trashed or plan.body != note["body"]:
            now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            if note is None:
                new = {
                    "id": snap["note_id"], "title": self._list_name(), "body": plan.body, "tags": [], "pinned": False,
                    "archived": False, "colour": None, "dueAt": None, "done": False, "position": None, "source": "ha",
                    "createdAt": now, "updatedAt": now, "deletedAt": None, "version": 0,
                }
                result = await self.client.push(new, 0, None, retry_on_conflict=True)
            else:
                new = {**note, "body": plan.body, "updatedAt": now, "deletedAt": None}
                result = await self.client.push(new, note["version"], {"title": note["title"], "body": note["body"]}, retry_on_conflict=True)
            if result.get("status") == "rejected" or result.get("note", {}).get("body") != plan.body:
                # The note changed under us (the owner typing): read it again and merge.
                self.schedule(SKEEP_DELAY)
                return
            version = result["note"]["version"]

        if plan.ha_changes:
            await self._apply(plan, ha_items)

        snap.update(version=version, body=plan.body, items=[i.as_dict() for i in plan.items])
        await self.data.save()
        self.last_sync = datetime.now(UTC)

    async def _call(self, service: str, data: dict) -> bool:
        try:
            await self.hass.services.async_call("todo", service, {"entity_id": self.entity_id, **data}, blocking=True)
        except (HomeAssistantError, ValueError) as err:  # ValueError covers schema errors on older HA versions
            _LOGGER.warning("SKeep: %s on %s failed: %s", service, self.entity_id, err)
            return False
        return True

    def _can(self, feature: int, what: str) -> bool:
        if self._features() & feature:
            return True
        if what not in self._warned:
            self._warned.add(what)
            _LOGGER.warning("SKeep: %s can't %s items; those edits stay in SKeep only", self.entity_id, what)
        return False

    async def _apply(self, plan: Plan, before: list[Item]) -> None:
        """Make HA match the plan. If a change can't be made, the snapshot keeps HA's real value for it, so the
        SKeep edit isn't undone: it stays in the note and is tried again on the next sync."""
        by_uid = {i.uid: i for i in before}
        snap_by_uid = {i.uid: i for i in plan.items if i.uid}

        if plan.removes and self._can(DELETE, "delete"):
            await self._call("remove_item", {"item": plan.removes})

        for u in plan.updates:
            data: dict = {"item": u.uid}
            if u.rename is not None:
                data["rename"] = u.rename
            if u.checked is not None:
                data["status"] = "completed" if u.checked else "needs_action"
            if self._can(UPDATE, "change") and await self._call("update_item", data):
                continue
            if (item := snap_by_uid.get(u.uid)) and (old := by_uid.get(u.uid)):
                item.text, item.checked = old.text, old.checked

        if plan.adds and self._can(CREATE, "add"):
            for add in plan.adds:
                await self._call("add_item", {"item": add.text})
            after = await self._read_ha() or []
            uids = assign_uids(plan, before, after)
            for add in plan.adds:
                if add.checked and add.key in uids and self._can(UPDATE, "change"):
                    await self._call("update_item", {"item": uids[add.key], "status": "completed"})


def _items(snap: dict) -> list[Item]:
    return [Item.from_dict(d) for d in snap.get("items", [])]
