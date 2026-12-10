"""SKeep: the owner's self-hosted notes app, in Home Assistant.

- Mirrors chosen HA to-do lists into SKeep checklist notes, both ways (mirror.py).
- Actions skeep.create_note and skeep.create_reminder (services.py), queued if SKeep is unreachable.
- Answers SKeep's AI requests with HA's ai_task.generate_data, over the WebSocket HA keeps open (runtime.py).
- Reminders: fires the `skeep_reminder` event when SKeep says one is due (reminders.py), and the actions
  skeep.complete_reminder / skeep.snooze_reminder for the phone's buttons (queued if SKeep is unreachable).

Trust goes one way: HA holds a SKeep API token; SKeep never gets an HA token.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType
import homeassistant.helpers.config_validation as cv

from .api import SkeepClient
from .const import CONF_TOKEN, CONF_URL, DOMAIN
from .runtime import SkeepRuntime
from .services import async_setup_services

PLATFORMS = [Platform.BINARY_SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type SkeepConfigEntry = ConfigEntry[SkeepRuntime]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SkeepConfigEntry) -> bool:
    client = SkeepClient(async_get_clientsession(hass), entry.data[CONF_URL], entry.data[CONF_TOKEN])
    runtime = SkeepRuntime(hass, entry, client)
    entry.runtime_data = runtime
    # Don't wait for SKeep to answer: if it's off, HA still starts, and everything catches up when it's back.
    await runtime.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SkeepConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        await entry.runtime_data.async_stop()
    return ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The integration was deleted: forget the list snapshots and queue (SKeep's notes are untouched)."""
    from .storage import SkeepData

    await SkeepData(hass, entry.entry_id).remove()
