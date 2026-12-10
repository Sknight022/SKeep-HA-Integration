"""The one WebSocket HA keeps open to SKeep.

SKeep sends {"type": "changed", seq} whenever any note changes (we then pull what changed), and
{"type": "ai_task", ...} when it wants HA to run an AI task. It reconnects with backoff when SKeep is off,
restarting or unreachable, and pings so a connection that silently died is noticed within a minute.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import json
import logging
from typing import Any

import aiohttp

from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant

from .api import SkeepClient
from .const import VERSION

_LOGGER = logging.getLogger(__name__)

BACKOFF = [1, 2, 5, 10, 30, 60]


class SkeepConnection:
    def __init__(
        self,
        hass: HomeAssistant,
        client: SkeepClient,
        *,
        name: str,
        on_ready: Callable[[dict], Awaitable[None]],
        on_changed: Callable[[int], Awaitable[None]],
        on_message: Callable[[dict], Awaitable[None]],
        on_state: Callable[[bool], None],
        on_auth_failed: Callable[[], None],
    ) -> None:
        self.hass = hass
        self.client = client
        self.name = name
        self._on_ready = on_ready
        self._on_changed = on_changed
        self._on_message = on_message
        self._on_state = on_state
        self._on_auth_failed = on_auth_failed
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._stopped = False
        self.connected = False
        self.server_version: str | None = None
        self.last_error: str | None = None

    async def run(self) -> None:
        """Runs until stop(): connect, listen, reconnect."""
        attempt = 0
        while not self._stopped:
            try:
                await self._session()
                attempt = 0  # it worked for a while; start the backoff again from the bottom
            except asyncio.CancelledError:
                raise
            except _AuthFailed:
                self.last_error = "SKeep refused the token"
                self._on_auth_failed()
                attempt = len(BACKOFF) - 1
            except Exception as err:  # noqa: BLE001 - any failure means "try again later"
                self.last_error = str(err) or type(err).__name__
                _LOGGER.debug("SKeep connection failed: %s", self.last_error)
            finally:
                self._set_connected(False)
            if self._stopped:
                break
            await asyncio.sleep(BACKOFF[min(attempt, len(BACKOFF) - 1)])
            attempt += 1

    async def stop(self) -> None:
        self._stopped = True
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()

    async def send(self, message: dict[str, Any]) -> bool:
        ws = self._ws
        if ws is None or ws.closed or not self.connected:
            return False
        try:
            await ws.send_str(json.dumps(message))
        except (aiohttp.ClientError, ConnectionError, RuntimeError):
            return False
        return True

    def _set_connected(self, value: bool) -> None:
        if self.connected != value:
            self.connected = value
            self._on_state(value)

    async def _session(self) -> None:
        async with self.client.session.ws_connect(self.client.ws_url, heartbeat=30) as ws:
            self._ws = ws
            await ws.send_str(
                json.dumps(
                    {
                        "type": "auth",
                        "token": self.client.token,
                        "client": "home-assistant",
                        "name": self.name,
                        "version": f"HA {HA_VERSION} / skeep {VERSION}",
                        "features": ["ai_task", "reminders"],
                    }
                )
            )
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    if msg.type == aiohttp.WSMsgType.ERROR:
                        raise ConnectionError(str(ws.exception()))
                    continue
                try:
                    data = json.loads(msg.data)
                except ValueError:
                    continue
                kind = data.get("type")
                if kind == "ready":
                    self.last_error = None
                    self._set_connected(True)
                    await self._on_ready(data)
                elif kind == "changed":
                    await self._on_changed(int(data.get("seq", 0)))
                elif kind != "pong":
                    await self._on_message(data)
            if ws.close_code == 4001:
                raise _AuthFailed
            raise ConnectionError(f"SKeep closed the connection ({ws.close_code})")


class _AuthFailed(Exception):
    pass
