"""Talking to SKeep's REST API (the same API the SKeep web app uses).

HA calls SKeep at its home-network address with a SKeep API token. SKeep never gets an HA token.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import aiohttp

TIMEOUT = 15


class SkeepError(Exception):
    """Something went wrong talking to SKeep."""


class SkeepConnectionError(SkeepError):
    """SKeep can't be reached (off, wrong address, network down), or it had a server error. Worth retrying."""


class SkeepAuthError(SkeepError):
    """The token was refused (revoked or mistyped)."""


class SkeepRedirectError(SkeepConnectionError):
    """The address redirected somewhere else: usually the Cloudflare address instead of the home-network one."""


class SkeepRequestError(SkeepError):
    """SKeep refused the request itself (bad input). Retrying won't help."""


class SkeepClient:
    """A thin wrapper over SKeep's REST API."""

    def __init__(self, session: aiohttp.ClientSession, url: str, token: str) -> None:
        self.session = session
        self.url = url.rstrip("/")
        self.token = token

    @property
    def ws_url(self) -> str:
        return ("ws" + self.url[4:] if self.url.startswith("http") else self.url) + "/api/ws"

    async def request(self, method: str, path: str, json: Any = None, *, auth: bool = True, timeout: float = TIMEOUT) -> Any:
        headers = {"Authorization": f"Bearer {self.token}"} if auth else {}
        try:
            async with self.session.request(
                method,
                self.url + path,
                json=json,
                headers=headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                if 300 <= resp.status < 400:
                    raise SkeepRedirectError(f"{self.url} redirects to {resp.headers.get('Location', 'another address')}")
                if resp.status == 401:
                    raise SkeepAuthError("SKeep refused the token")
                if resp.status == 404 and method == "GET" and path.startswith("/api/notes/"):
                    return None
                if resp.status >= 500:
                    raise SkeepConnectionError(f"SKeep error {resp.status}")
                if resp.status >= 400:
                    try:
                        msg = (await resp.json()).get("error")
                    except (aiohttp.ContentTypeError, ValueError):
                        msg = None
                    raise SkeepRequestError(msg or f"SKeep said {resp.status}")
                return await resp.json()
        except (TimeoutError, aiohttp.ClientError, OSError) as err:
            raise SkeepConnectionError(f"Can't reach SKeep at {self.url}: {err or type(err).__name__}") from err

    async def health(self) -> dict:
        return await self.request("GET", "/health", auth=False)

    async def auth_status(self) -> dict:
        return await self.request("GET", "/api/auth/status")

    async def get_note(self, note_id: str) -> dict | None:
        return await self.request("GET", f"/api/notes/{note_id}")

    async def pull(self, since: int) -> dict:
        return await self.request("GET", f"/api/sync/pull?since={int(since)}")

    async def push(self, note: dict, base_version: int, base: dict | None, *, retry_on_conflict: bool = False) -> dict:
        """The merge-safe write path: SKeep merges against `base`. If both sides changed the text it keeps a
        conflict copy, or with retry_on_conflict stores nothing and answers "rejected" (we read again and retry).
        Older SKeep servers ignore retry_on_conflict and make a conflict copy, which is also safe."""
        change = {"note": note, "baseVersion": base_version, "base": base}
        if retry_on_conflict:
            change["retryOnConflict"] = True
        out = await self.request("POST", "/api/sync/push", {"changes": [change]})
        return out["results"][0]

    async def create_note(self, payload: dict) -> dict:
        return await self.request("POST", "/api/notes", payload)

    async def create_reminder(self, payload: dict) -> dict:
        return await self.request("POST", "/api/reminders", payload)

    async def complete_reminder(self, note_id: str) -> dict:
        return await self.request("POST", f"/api/reminders/{quote(note_id, safe='')}/done", {})

    async def snooze_reminder(self, note_id: str, until: str) -> dict:
        return await self.request("POST", f"/api/reminders/{quote(note_id, safe='')}/snooze", {"until": until})
