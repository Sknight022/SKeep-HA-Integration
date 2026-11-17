"""Setting SKeep up in HA: its home-network address and a SKeep API token. Options: which to-do lists to mirror,
and which AI entity answers SKeep's requests."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlowWithReload
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import SkeepAuthError, SkeepClient, SkeepConnectionError, SkeepRedirectError
from .const import CONF_AI_ENTITY, CONF_ANSWER_AI, CONF_TODO_LISTS, CONF_TOKEN, CONF_URL, DEFAULT_AI_ENTITY, DOMAIN

_LOGGER = logging.getLogger(__name__)


def _clean_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if url and "://" not in url:
        url = "http://" + url
    return url


class SkeepConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def _check(self, url: str, token: str) -> tuple[dict[str, str], dict | None]:
        """Returns (errors, auth status)."""
        client = SkeepClient(async_get_clientsession(self.hass), url, token)
        try:
            health = await client.health()
            if not health.get("ok"):
                return {"base": "cannot_connect"}, None
            status = await client.auth_status()
        except SkeepRedirectError:
            return {"base": "redirect"}, None
        except SkeepConnectionError:
            return {"base": "cannot_connect"}, None
        except SkeepAuthError:
            return {"base": "invalid_auth"}, None
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unexpected error checking SKeep")
            return {"base": "unknown"}, None
        if not status.get("signedIn"):
            return {"base": "invalid_auth"}, None
        return {}, status

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            url = _clean_url(user_input[CONF_URL])
            token = user_input[CONF_TOKEN].strip()
            errors, status = await self._check(url, token)
            if not errors and status:
                await self.async_set_unique_id(status.get("serverId") or url)
                self._abort_if_unique_id_configured(updates={CONF_URL: url, CONF_TOKEN: token})
                return self.async_create_entry(
                    title="SKeep",
                    data={CONF_URL: url, CONF_TOKEN: token},
                    options={CONF_TODO_LISTS: [], CONF_ANSWER_AI: True, CONF_AI_ENTITY: self._default_ai()},
                )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Required(CONF_URL): str, vol.Required(CONF_TOKEN): str}), user_input or {}
            ),
            errors=errors,
        )

    def _default_ai(self) -> str | None:
        return DEFAULT_AI_ENTITY if self.hass.states.get(DEFAULT_AI_ENTITY) else None

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            token = user_input[CONF_TOKEN].strip()
            errors, _ = await self._check(entry.data[CONF_URL], token)
            if not errors:
                return self.async_update_reload_and_abort(entry, data_updates={CONF_TOKEN: token})
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_TOKEN): str}),
            description_placeholders={"url": entry.data[CONF_URL]},
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            url = _clean_url(user_input[CONF_URL])
            token = (user_input.get(CONF_TOKEN) or "").strip() or entry.data[CONF_TOKEN]
            errors, status = await self._check(url, token)
            if not errors and status:
                await self.async_set_unique_id(status.get("serverId") or url)
                self._abort_if_unique_id_mismatch(reason="wrong_server")
                return self.async_update_reload_and_abort(entry, data_updates={CONF_URL: url, CONF_TOKEN: token})
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Required(CONF_URL): str, vol.Optional(CONF_TOKEN): str}),
                {CONF_URL: entry.data[CONF_URL]},
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> SkeepOptionsFlow:
        return SkeepOptionsFlow()


class SkeepOptionsFlow(OptionsFlowWithReload):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                data={
                    CONF_TODO_LISTS: user_input.get(CONF_TODO_LISTS, []),
                    CONF_ANSWER_AI: user_input.get(CONF_ANSWER_AI, True),
                    CONF_AI_ENTITY: user_input.get(CONF_AI_ENTITY) or None,
                }
            )
        opts = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Optional(CONF_TODO_LISTS): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="todo", multiple=True)
                ),
                vol.Optional(CONF_ANSWER_AI): selector.BooleanSelector(),
                vol.Optional(CONF_AI_ENTITY): selector.EntitySelector(selector.EntitySelectorConfig(domain="ai_task")),
            }
        )
        suggested = {
            CONF_TODO_LISTS: opts.get(CONF_TODO_LISTS, []),
            CONF_ANSWER_AI: opts.get(CONF_ANSWER_AI, True),
        }
        if opts.get(CONF_AI_ENTITY):
            suggested[CONF_AI_ENTITY] = opts[CONF_AI_ENTITY]
        return self.async_show_form(step_id="init", data_schema=self.add_suggested_values_to_schema(schema, suggested))
