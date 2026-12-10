"""Everything one SKeep config entry runs: the WebSocket, the to-do mirrors, the outbox and the AI task handler."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
import json
import logging
from typing import Any
from uuid import uuid4

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval

from .api import SkeepAuthError, SkeepClient, SkeepConnectionError, SkeepRequestError
from .connection import SkeepConnection
from .const import CONF_AI_ENTITY, CONF_ANSWER_AI, CONF_TODO_LISTS, SIGNAL_CONNECTION
from .mirror import TodoMirror
from .reminders import EVENT_REMINDER, ReminderRelay
from .storage import SkeepData

_LOGGER = logging.getLogger(__name__)

AI_TIMEOUT = 120
OUTBOX_MAX = 500


class SkeepRuntime:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: SkeepClient) -> None:
        self.hass = hass
        self.entry = entry
        self.client = client
        self.data = SkeepData(hass, entry.entry_id)
        self.mirrors: dict[str, TodoMirror] = {}
        self.server_version: str | None = None
        self._cursor: int | None = None
        self._pulling = False
        self._pull_again = False
        self._flushing = False
        self._ai_running: set[str] = set()
        self._reauth_started = False
        self.reminders = ReminderRelay()
        self.connection = SkeepConnection(
            hass,
            client,
            name=hass.config.location_name or "Home Assistant",
            on_ready=self._on_ready,
            on_changed=self._on_changed,
            on_message=self._on_message,
            on_state=self._on_state,
            on_auth_failed=self._on_auth_failed,
        )

    def _task(self, coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task:
        return self.entry.async_create_background_task(self.hass, coro, name)

    # ---- start / stop ---------------------------------------------------------------------------------

    async def async_start(self) -> None:
        await self.data.load()
        selected = list(self.entry.options.get(CONF_TODO_LISTS, []))
        # Lists that were unticked in the options: forget them (their SKeep notes stay as ordinary notes).
        dropped = [eid for eid in self.data.lists if eid not in selected]
        for eid in dropped:
            del self.data.lists[eid]
        if dropped:
            await self.data.save()
        for eid in selected:
            mirror = TodoMirror(self.hass, self.client, self.data, eid, create_task=self._task)
            self.mirrors[eid] = mirror
            mirror.start()
        self._task(self.connection.run(), "skeep websocket")
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._every_minute, timedelta(minutes=1)))

    @callback
    def _every_minute(self, _now: datetime) -> None:
        # @callback matters: without it HA would run this in a worker thread.
        self._kick_outbox()

    async def async_stop(self) -> None:
        for mirror in self.mirrors.values():
            mirror.stop()
        await self.connection.stop()

    # ---- from the WebSocket ---------------------------------------------------------------------------

    async def _on_ready(self, msg: dict) -> None:
        self._cursor = int(msg.get("seq", 0))
        try:
            self.server_version = (await self.client.health()).get("version")
        except Exception:  # noqa: BLE001 - only used for display
            pass
        for mirror in self.mirrors.values():
            mirror.schedule(0)
        self._kick_outbox()

    async def _on_changed(self, seq: int) -> None:
        if self._cursor is None or seq <= self._cursor:
            return
        if self._pulling:
            self._pull_again = True
            return
        self._pulling = True
        self._task(self._pull(), "skeep pull")

    async def _pull(self) -> None:
        """Find out which notes changed; sync the lists whose note is one of them."""
        try:
            while True:
                self._pull_again = False
                changed: set[str] = set()
                more = True
                while more and self._cursor is not None:
                    page = await self.client.pull(self._cursor)
                    changed.update(n["id"] for n in page.get("notes", []))
                    self._cursor = int(page.get("seq", self._cursor))
                    more = bool(page.get("more"))
                for mirror in self.mirrors.values():
                    if mirror.note_id in changed:
                        mirror.schedule(2.0)
                if not self._pull_again:
                    break
        except (SkeepConnectionError, SkeepAuthError) as err:
            _LOGGER.debug("SKeep pull failed: %s", err)
        finally:
            self._pulling = False

    async def _on_message(self, msg: dict) -> None:
        if msg.get("type") == "reminder":
            data, ack = self.reminders.handle(msg, datetime.now(UTC))
            if data is not None:
                self.hass.bus.async_fire(EVENT_REMINDER, {**data, "config_entry_id": self.entry.entry_id})
            if ack is not None:
                await self.connection.send(ack)
            return
        if msg.get("type") == "ai_task" and isinstance(msg.get("id"), str):
            if msg["id"] not in self._ai_running:  # SKeep re-sends if an answer is slow; run it once
                self._ai_running.add(msg["id"])
                self._task(self._run_ai_task(msg), "skeep ai_task")

    @callback
    def _on_state(self, connected: bool) -> None:
        if connected:
            self._reauth_started = False
        async_dispatcher_send(self.hass, SIGNAL_CONNECTION + self.entry.entry_id)

    @callback
    def _on_auth_failed(self) -> None:
        if not self._reauth_started:
            self._reauth_started = True
            self.entry.async_start_reauth(self.hass)

    # ---- AI tasks (SPEC section 8) ---------------------------------------------------------------------

    async def _run_ai_task(self, msg: dict) -> None:
        """Run HA's ai_task.generate_data for SKeep and send the answer back. SKeep chooses the prompt and the
        answer's shape; HA chooses which AI entity runs it. No tools or device control are involved."""
        req_id = msg["id"]
        try:
            if not self.entry.options.get(CONF_ANSWER_AI, True):
                raise RuntimeError("AI requests are turned off in the SKeep integration's options")
            if not self.hass.services.has_service("ai_task", "generate_data"):
                raise RuntimeError("AI Task isn't set up in Home Assistant")
            data: dict[str, Any] = {"task_name": str(msg.get("task_name") or "SKeep"), "instructions": str(msg.get("instructions") or "")}
            if isinstance(msg.get("structure"), dict):
                data["structure"] = msg["structure"]
            if entity := self.entry.options.get(CONF_AI_ENTITY):
                data["entity_id"] = entity
            resp = await asyncio.wait_for(
                self.hass.services.async_call("ai_task", "generate_data", data, blocking=True, return_response=True),
                AI_TIMEOUT,
            )
            out = {"type": "ai_task_result", "id": req_id, "ok": True, "data": json.loads(json.dumps((resp or {}).get("data"), default=str))}
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - every failure is reported back to SKeep
            msg_text = str(err) or type(err).__name__
            if isinstance(err, TimeoutError | asyncio.TimeoutError):
                msg_text = f"The AI didn't answer within {AI_TIMEOUT} s"
            _LOGGER.info("SKeep AI request failed: %s", msg_text)
            out = {"type": "ai_task_result", "id": req_id, "ok": False, "error": msg_text}
        finally:
            self._ai_running.discard(req_id)
        await self.connection.send(out)

    # ---- notes and reminders from HA (skeep.create_note / skeep.create_reminder) -----------------------

    async def reminder_action(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Done / Snooze from the phone: tell SKeep now, or keep it and send it when SKeep is back.
        Sending one twice does no harm (done stays done; a snooze sets the same time)."""
        try:
            await self._send(kind, payload)
        except SkeepRequestError:
            raise
        except (SkeepConnectionError, SkeepAuthError) as err:
            if len(self.data.outbox) >= OUTBOX_MAX:
                raise
            self.data.outbox.append({"kind": kind, "payload": payload, "queued_at": datetime.now(UTC).isoformat()})
            await self.data.save()
            async_dispatcher_send(self.hass, SIGNAL_CONNECTION + self.entry.entry_id)
            _LOGGER.warning("SKeep is unreachable (%s); the reminder's %s is saved and will be sent when it's back", err, kind)
            return {"queued": True}
        return {"queued": False}

    async def create(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Send a note/reminder to SKeep now; if SKeep can't be reached, keep it and send it later.
        Each one carries its own id, so a retry after a lost reply can never make it twice."""
        payload = {**payload, "id": uuid4().hex}
        try:
            note = await self._send(kind, payload)
        except SkeepRequestError:
            raise
        except (SkeepConnectionError, SkeepAuthError) as err:
            if len(self.data.outbox) >= OUTBOX_MAX:
                raise
            self.data.outbox.append({"kind": kind, "payload": payload, "queued_at": datetime.now(UTC).isoformat()})
            await self.data.save()
            async_dispatcher_send(self.hass, SIGNAL_CONNECTION + self.entry.entry_id)
            _LOGGER.warning("SKeep is unreachable (%s); the %s is saved and will be sent when it's back", err, kind)
            return {"id": payload["id"], "queued": True}
        return {"id": note.get("id", payload["id"]), "queued": False}

    async def _send(self, kind: str, payload: dict[str, Any]) -> dict:
        if kind == "reminder_done":
            return await self.client.complete_reminder(payload["id"])
        if kind == "reminder_snooze":
            return await self.client.snooze_reminder(payload["id"], payload["until"])
        if kind == "reminder":
            return await self.client.create_reminder(payload)
        return await self.client.create_note(payload)

    @callback
    def _kick_outbox(self) -> None:
        if self.data.outbox and not self._flushing:
            self._flushing = True
            self._task(self._flush_outbox(), "skeep outbox")

    async def _flush_outbox(self) -> None:
        try:
            while self.data.outbox:
                item = self.data.outbox[0]
                try:
                    await self._send(item["kind"], item["payload"])
                except SkeepRequestError as err:
                    _LOGGER.error("SKeep refused a queued %s (%s); dropping it: %s", item["kind"], err, item["payload"])
                except (SkeepConnectionError, SkeepAuthError):
                    return  # still unreachable; try again later
                self.data.outbox.pop(0)
                await self.data.save()
        finally:
            self._flushing = False
            async_dispatcher_send(self.hass, SIGNAL_CONNECTION + self.entry.entry_id)
