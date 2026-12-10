"""End to end: the integration's real list mirror (mirror.py + api.py) against a real SKeep server.

Home Assistant itself is faked (just the to-do list and its todo.* actions), because HA doesn't run on Windows.
The SKeep server is the real one from this repo (node server/src/index.ts) with a throwaway data folder.

Run from the ha/ folder:  python -m pytest tests
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone
import importlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import types
import urllib.request

import aiohttp
import pytest

ROOT = Path(__file__).resolve().parents[2]  # the SKeep repo
COMP = Path(__file__).resolve().parents[1] / "custom_components" / "skeep"


# ---- the smallest possible stand-in for the Home Assistant modules mirror.py imports ----------------------

def _install_ha_stubs() -> None:
    if "homeassistant" in sys.modules:
        return
    ha = types.ModuleType("homeassistant")
    core = types.ModuleType("homeassistant.core")
    core.HomeAssistant = object
    core.Event = dict
    core.EventStateChangedData = dict
    core.CALLBACK_TYPE = object
    core.callback = lambda fn: fn
    exceptions = types.ModuleType("homeassistant.exceptions")

    class HomeAssistantError(Exception):
        pass

    exceptions.HomeAssistantError = HomeAssistantError
    helpers = types.ModuleType("homeassistant.helpers")
    event = types.ModuleType("homeassistant.helpers.event")
    event.async_track_state_change_event = lambda *a, **k: (lambda: None)
    event.async_track_time_interval = lambda *a, **k: (lambda: None)
    for name, mod in {
        "homeassistant": ha, "homeassistant.core": core, "homeassistant.exceptions": exceptions,
        "homeassistant.helpers": helpers, "homeassistant.helpers.event": event,
    }.items():
        sys.modules[name] = mod
    pkg = types.ModuleType("skeep_e2e")
    pkg.__path__ = [str(COMP)]  # import the component's modules without running its __init__.py
    sys.modules["skeep_e2e"] = pkg


_install_ha_stubs()
mirror_mod = importlib.import_module("skeep_e2e.mirror")
api_mod = importlib.import_module("skeep_e2e.api")


class FakeList:
    """An HA to-do list entity plus the todo.* actions, as far as the mirror uses them."""

    def __init__(self, name: str, summaries: list[tuple[str, bool]], features: int = 7) -> None:
        self.name = name
        self.features = features
        self.n = 0
        self.items: list[dict] = []
        self.calls: list[tuple[str, dict]] = []
        for s, done in summaries:
            self._add(s, done)

    def _add(self, summary: str, done: bool = False) -> dict:
        self.n += 1
        item = {"uid": f"h{self.n}", "summary": summary.strip(), "status": "completed" if done else "needs_action"}
        self.items.append(item)
        return item

    def find(self, key: str) -> dict:
        return next(i for i in self.items if key in (i["uid"], i["summary"]))

    def summaries(self) -> list[tuple[str, bool]]:
        return [(i["summary"], i["status"] == "completed") for i in self.items]


class FakeHass:
    def __init__(self, lists: dict[str, FakeList]) -> None:
        self.lists = lists
        self.loop = asyncio.get_running_loop()
        self.data: dict = {}
        hass = self

        class States:
            def get(self, eid):
                todo = hass.lists.get(eid)
                if todo is None:
                    return None
                count = sum(i["status"] == "needs_action" for i in todo.items)
                return types.SimpleNamespace(state=str(count), name=todo.name, attributes={"supported_features": todo.features})

        class Services:
            async def async_call(self, domain, service, data, blocking=False, return_response=False):
                assert domain == "todo"
                todo = hass.lists[data["entity_id"]]
                if service == "get_items":
                    return {data["entity_id"]: {"items": [dict(i) for i in todo.items]}}
                todo.calls.append((service, {k: v for k, v in data.items() if k != "entity_id"}))
                if service == "add_item":
                    todo._add(data["item"])
                elif service == "update_item":
                    item = todo.find(data["item"])
                    if "rename" in data:
                        item["summary"] = data["rename"].strip()
                    if "status" in data:
                        item["status"] = data["status"]
                elif service == "remove_item":
                    todo.items = [i for i in todo.items if i["uid"] not in data["item"]]
                return None

        self.states = States()
        self.services = Services()


class FakeData:
    def __init__(self) -> None:
        self.lists: dict = {}
        self.outbox: list = []

    async def save(self) -> None:
        json.dumps(self.lists)  # must stay JSON-serialisable, like HA's Store


# ---- a real SKeep server ---------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def skeep():
    if not (ROOT / "server" / "src" / "index.ts").exists():
        pytest.skip("needs the SKeep server source (run inside the SKeep project, where this folder is ha/)")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    tmp = tempfile.mkdtemp(prefix="skeep-ha-e2e-")
    env = {**os.environ, "SKEEP_DATA_DIR": tmp, "SKEEP_PORT": str(port), "SKEEP_HOST": "127.0.0.1", "SKEEP_WEB_DIR": os.path.join(tmp, "noweb")}
    proc = subprocess.Popen(
        ["node", "--disable-warning=ExperimentalWarning", "server/src/index.ts"],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(url + "/health", timeout=1)
            break
        except OSError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.skip("SKeep server didn't start (is Node 24 installed?)")
    req = urllib.request.Request(
        url + "/api/auth/setup", data=json.dumps({"password": "correct horse", "deviceName": "HA test"}).encode(),
        headers={"content-type": "application/json"}, method="POST",
    )
    token = json.loads(urllib.request.urlopen(req).read())["token"]
    yield url, token
    proc.kill()
    proc.wait()


def run(coro):
    return asyncio.run(coro)


async def app_edit(client, note_id: str, change) -> dict:
    """An edit made in the SKeep app: read, change, push with the right base (like web/src/sync.ts)."""
    note = await client.get_note(note_id)
    new = {**note, **change(note)}
    return await client.push(new, note["version"], {"title": note["title"], "body": note["body"]})


async def conflict_copies(client) -> list:
    return [n for n in await client.request("GET", "/api/notes") if n["source"] == "conflict"]


def make(hass_lists, url, token, session):
    hass = FakeHass(hass_lists)
    client = api_mod.SkeepClient(session, url, token)
    data = FakeData()
    loop = asyncio.get_running_loop()
    eid = next(iter(hass_lists))
    m = mirror_mod.TodoMirror(hass, client, data, eid, create_task=lambda coro, name: loop.create_task(coro))
    return m, client, data


# ---- the tests -------------------------------------------------------------------------------------------

def test_list_becomes_a_note_and_edits_go_both_ways(skeep):
    url, token = skeep

    async def go():
        async with aiohttp.ClientSession() as session:
            todo = FakeList("Shopping list", [("milk", False), ("eggs", False), ("bread", True)])
            m, client, data = make({"todo.shopping_list": todo}, url, token, session)

            await m.sync()
            note = await client.get_note(m.note_id)
            assert note["title"] == "Shopping list"
            assert note["source"] == "ha"
            assert note["body"] == "- [ ] milk\n- [ ] eggs\n- [x] bread"

            # In SKeep: tick milk (it moves down), add butter, rename eggs.
            await app_edit(client, m.note_id, lambda n: {"body": "- [ ] free-range eggs\n- [ ] butter\n- [x] bread\n- [x] milk"})
            await m.sync()
            assert sorted(todo.summaries()) == sorted([("milk", True), ("free-range eggs", False), ("bread", True), ("butter", False)])
            assert [c[0] for c in todo.calls].count("remove_item") == 0  # the rename wasn't a delete + add

            # In HA (e.g. Assist): add tea, untick bread, delete butter.
            todo._add("tea")
            todo.find("bread")["status"] = "needs_action"
            todo.items = [i for i in todo.items if i["summary"] != "butter"]
            await m.sync()
            note = await client.get_note(m.note_id)
            assert note["body"] == "- [ ] free-range eggs\n- [ ] bread\n- [ ] tea\n- [x] milk"

            # Nothing changed: no writes at all.
            version, calls = note["version"], len(todo.calls)
            await m.sync()
            assert (await client.get_note(m.note_id))["version"] == version
            assert len(todo.calls) == calls
            assert await conflict_copies(client) == []
            m.stop()

    run(go())


def test_simultaneous_edit_never_loses_an_item_or_makes_a_conflict_copy(skeep):
    url, token = skeep

    async def go():
        async with aiohttp.ClientSession() as session:
            todo = FakeList("Groceries", [("apples", False)])
            m, client, data = make({"todo.groceries": todo}, url, token, session)
            await m.sync()

            # HA adds "pears"; at the very moment the mirror writes, the owner adds "plums" in SKeep.
            todo._add("pears")
            real_push = client.push
            raced = False

            async def racing_push(note, base_version, base, **kw):
                nonlocal raced
                if not raced:
                    raced = True
                    await app_edit(client, m.note_id, lambda n: {"body": n["body"] + "\n- [ ] plums"})
                return await real_push(note, base_version, base, **kw)

            client.push = racing_push
            await m.sync()
            assert m._timer is not None  # SKeep said "retry": a new sync is scheduled
            m._timer.cancel()
            m._timer = None
            client.push = real_push
            await m.sync()

            body = (await client.get_note(m.note_id))["body"]
            assert body == "- [ ] apples\n- [ ] plums\n- [ ] pears"
            assert sorted(s for s, _ in todo.summaries()) == ["apples", "pears", "plums"]
            assert await conflict_copies(client) == []
            m.stop()

    run(go())


def test_a_list_trashed_in_skeep_comes_back(skeep):
    url, token = skeep

    async def go():
        async with aiohttp.ClientSession() as session:
            todo = FakeList("Hardware", [("screws", False), ("glue", False)])
            m, client, data = make({"todo.hardware": todo}, url, token, session)
            await m.sync()
            await app_edit(client, m.note_id, lambda n: {"deletedAt": n["updatedAt"]})
            await m.sync()
            note = await client.get_note(m.note_id)
            assert note["deletedAt"] is None
            assert note["body"] == "- [ ] screws\n- [ ] glue"
            assert len(todo.items) == 2  # trashing the note didn't empty the HA list
            m.stop()

    run(go())


def test_a_read_only_list_keeps_skeep_edits_in_skeep(skeep):
    url, token = skeep

    async def go():
        async with aiohttp.ClientSession() as session:
            todo = FakeList("Read only", [("one", False)], features=0)
            m, client, data = make({"todo.read_only": todo}, url, token, session)
            await m.sync()
            await app_edit(client, m.note_id, lambda n: {"body": "- [ ] one\n- [ ] two"})
            await m.sync()
            await m.sync()
            assert (await client.get_note(m.note_id))["body"] == "- [ ] one\n- [ ] two"
            assert todo.calls == []
            m.stop()

    run(go())


def test_hand_written_lines_in_the_note_stay(skeep):
    url, token = skeep

    async def go():
        async with aiohttp.ClientSession() as session:
            todo = FakeList("Party", [("cups", False)])
            m, client, data = make({"todo.party": todo}, url, token, session)
            await m.sync()
            await app_edit(client, m.note_id, lambda n: {"body": "For Saturday\n\n" + n["body"] + "\n\nAsk Jo about chairs"})
            todo._add("ice")
            await m.sync()
            assert (await client.get_note(m.note_id))["body"] == "For Saturday\n\n- [ ] cups\n- [ ] ice\n\nAsk Jo about chairs"
            assert todo.summaries() == [("cups", False), ("ice", False)]
            m.stop()

    run(go())


def test_reminders_with_an_id_are_made_once(skeep):
    url, token = skeep

    async def go():
        async with aiohttp.ClientSession() as session:
            client = api_mod.SkeepClient(session, url, token)
            payload = {"id": "a" * 32, "text": "bins out", "due": "2026-11-18T19:00:00+13:00", "urgent": True}
            first = await client.create_reminder(payload)
            again = await client.create_reminder(payload)
            assert first["id"] == again["id"] == "a" * 32
            assert first["dueAt"] == "2026-11-18T06:00:00.000Z"
            assert first["tags"] == ["reminder", "urgent"]
            notes = await client.request("GET", "/api/notes")
            assert len([n for n in notes if n["body"] == "bins out"]) == 1

    run(go())


def test_wrong_token_and_cloudflare_style_redirect(skeep):
    url, token = skeep

    async def go():
        async with aiohttp.ClientSession() as session:
            # The setup screen's check: the status call answers, but says the token isn't signed in.
            assert (await api_mod.SkeepClient(session, url, "nope").auth_status())["signedIn"] is False
            assert (await api_mod.SkeepClient(session, url, token).auth_status())["signedIn"] is True
            with pytest.raises(api_mod.SkeepAuthError):
                await api_mod.SkeepClient(session, url, "nope").get_note("whatever-id")
            with pytest.raises(api_mod.SkeepConnectionError):
                await api_mod.SkeepClient(session, "http://127.0.0.1:1", token).health()

    run(go())


def test_websocket_carries_ai_requests_both_ways(skeep):
    """The integration's WebSocket client (connection.py) against the real server: SKeep asks, HA answers."""
    url, token = skeep
    const = types.ModuleType("homeassistant.const")
    const.__version__ = "2026.10.4"
    sys.modules.setdefault("homeassistant.const", const)
    conn_mod = importlib.import_module("skeep_e2e.connection")

    async def go():
        async with aiohttp.ClientSession() as session:
            client = api_mod.SkeepClient(session, url, token)
            ready = asyncio.Event()
            got: asyncio.Queue = asyncio.Queue()
            states: list[bool] = []

            async def on_ready(msg):
                ready.set()

            async def on_changed(seq):
                pass

            async def on_message(msg):
                await got.put(msg)

            conn = conn_mod.SkeepConnection(
                None, client, name="Test home", on_ready=on_ready, on_changed=on_changed, on_message=on_message,
                on_state=states.append, on_auth_failed=lambda: None,
            )
            task = asyncio.get_running_loop().create_task(conn.run())
            await asyncio.wait_for(ready.wait(), 5)
            status = (await client.request("GET", "/api/status"))["haIntegration"]
            assert status["connected"] is True
            assert status["name"] == "Test home"

            asking = asyncio.get_running_loop().create_task(
                client.request("POST", "/api/ai/tags?wait=10", {"text": "renew car insurance"}, timeout=20)
            )
            msg = await asyncio.wait_for(got.get(), 5)
            assert msg["type"] == "ai_task"
            assert "renew car insurance" in msg["instructions"]
            assert msg["structure"]["tags"]["selector"]["object"]["multiple"] is True
            assert await conn.send({"type": "ai_task_result", "id": msg["id"], "ok": True, "data": {"tags": [{"name": "Car", "confidence": 0.8}]}})
            answer = await asking
            assert answer["status"] == "done"
            assert answer["result"]["tags"] == [{"name": "car", "confidence": 0.8}]

            await conn.stop()
            await asyncio.wait_for(task, 5)  # run() ends by itself after stop()
            assert states == [True, False]

    run(go())


def test_reminders_over_the_websocket_and_the_phone_buttons(skeep):
    """SKeep → HA: a reminder message arrives, becomes one event (reminders.py) and is acked, so SKeep stops
    re-sending it. HA → SKeep: Done and Snooze (until a time) through the REST calls the actions use."""
    url, token = skeep
    const = types.ModuleType("homeassistant.const")
    const.__version__ = "2026.10.4"
    sys.modules.setdefault("homeassistant.const", const)
    conn_mod = importlib.import_module("skeep_e2e.connection")
    rem_mod = importlib.import_module("skeep_e2e.reminders")

    async def go():
        async with aiohttp.ClientSession() as session:
            client = api_mod.SkeepClient(session, url, token)
            settings = await client.request("PUT", "/api/settings/ha", {"enabled": True, "via": "integration"})
            assert settings["via"] == "integration"
            # A reminder made in SKeep: SKeep queues "scheduled" (HA adds it to the calendar).
            note_id = "r" * 32
            note = {"id": note_id, "title": "", "body": "dentist", "tags": [], "pinned": False, "archived": False,
                    "colour": None, "dueAt": "2030-01-01T09:00:00.000Z", "done": False, "position": None, "source": "web",
                    "createdAt": "2026-12-10T08:00:00.000Z", "updatedAt": "2026-12-10T08:00:00.000Z", "deletedAt": None, "version": 0}
            await client.push(note, 0, None)
            assert (await client.request("GET", "/api/settings/ha"))["pending"] == 1

            relay = rem_mod.ReminderRelay()
            fired: list[dict] = []
            conn = None

            async def on_message(msg):
                if msg.get("type") == "reminder":
                    data, ack = relay.handle(msg, datetime.now(UTC))
                    if data:
                        fired.append(data)
                    if ack:
                        await conn.send(ack)

            async def nothing(*_):
                pass

            conn = conn_mod.SkeepConnection(
                None, client, name="Test home", on_ready=nothing, on_changed=nothing, on_message=on_message,
                on_state=lambda _: None, on_auth_failed=lambda: None,
            )
            task = asyncio.get_running_loop().create_task(conn.run())
            for _ in range(50):
                if fired and (await client.request("GET", "/api/settings/ha"))["pending"] == 0:
                    break
                await asyncio.sleep(0.1)
            assert fired == [{"event": "scheduled", "id": note_id, "text": "dentist", "due": "2030-01-01T09:00:00.000Z", "urgent": False}]
            assert (await client.request("GET", "/api/settings/ha"))["pending"] == 0  # acked

            until = (datetime.now(UTC) + timedelta(days=2)).replace(microsecond=0)
            snoozed = await client.snooze_reminder(note_id, until.astimezone(timezone(timedelta(hours=13))).isoformat())
            assert snoozed["dueAt"] == until.strftime("%Y-%m-%dT%H:%M:%S.000Z")
            done = await client.complete_reminder(note_id)
            assert done["done"] is True
            with pytest.raises(api_mod.SkeepRequestError):
                await client.complete_reminder("no-such-reminder")

            await conn.stop()
            await asyncio.wait_for(task, 5)

    run(go())
