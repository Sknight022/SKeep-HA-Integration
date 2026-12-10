"""Actions: skeep.create_note and skeep.create_reminder (they replace the rest_command YAML), and
skeep.complete_reminder / skeep.snooze_reminder for the phone notification's buttons."""

from __future__ import annotations

from datetime import datetime

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import homeassistant.helpers.config_validation as cv
from homeassistant.util import dt as dt_util

from .api import SkeepError, SkeepRequestError
from .const import (
    DOMAIN,
    SERVICE_COMPLETE_REMINDER,
    SERVICE_CREATE_NOTE,
    SERVICE_CREATE_REMINDER,
    SERVICE_SNOOZE_REMINDER,
)
from .reminders import snooze_until

ATTR_ENTRY = "config_entry_id"


def _tags(value) -> list[str]:
    """Tags as a list, or one comma/space separated string ("shopping, home" or "#shopping #home")."""
    if value is None:
        return []
    items = value if isinstance(value, list) else str(value).replace(",", " ").split()
    return [str(t).strip().lstrip("#").lower() for t in items if str(t).strip().lstrip("#")]


def _due(value) -> datetime:
    """A date/time from a template or the UI. Without a time zone, it's HA's own (local) time."""
    parsed = value if isinstance(value, datetime) else dt_util.parse_datetime(str(value).strip())
    if parsed is None:
        raise vol.Invalid(f"'{value}' isn't a date and time")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.get_default_time_zone())
    return parsed


def _truthy(value) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes", "on") if not isinstance(value, bool) else value


NOTE_SCHEMA = vol.Schema(
    {
        vol.Required("text"): cv.string,
        vol.Optional("title"): cv.string,
        vol.Optional("tags"): _tags,
        vol.Optional(ATTR_ENTRY): cv.string,
    }
)

REMINDER_SCHEMA = vol.Schema(
    {
        vol.Required("text"): cv.string,
        vol.Optional("due"): vol.Any(None, "", _due),
        vol.Optional("urgent", default=False): _truthy,
        vol.Optional(ATTR_ENTRY): cv.string,
    }
)


DONE_SCHEMA = vol.Schema({vol.Required("id"): cv.string, vol.Optional(ATTR_ENTRY): cv.string})

SNOOZE_SCHEMA = vol.Schema(
    {
        vol.Required("id"): cv.string,
        vol.Optional("minutes"): vol.All(vol.Coerce(float), vol.Range(min=1, max=7 * 24 * 60)),
        vol.Optional("until"): _due,  # wins over minutes if both are given
        vol.Optional(ATTR_ENTRY): cv.string,
    }
)


def _runtime(hass: HomeAssistant, call: ServiceCall):
    entries = [e for e in hass.config_entries.async_entries(DOMAIN) if e.state is ConfigEntryState.LOADED]
    if wanted := call.data.get(ATTR_ENTRY):
        entries = [e for e in entries if e.entry_id == wanted]
    if not entries:
        raise ServiceValidationError("SKeep isn't set up (or isn't loaded) in Home Assistant")
    return entries[0].runtime_data


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    async def create_note(call: ServiceCall) -> ServiceResponse:
        text = call.data["text"].strip()
        if not text:
            raise ServiceValidationError("text is empty")
        payload = {"title": call.data.get("title", ""), "body": text, "tags": call.data.get("tags", []), "source": "ha"}
        return await _create(hass, call, "note", payload)

    async def create_reminder(call: ServiceCall) -> ServiceResponse:
        text = call.data["text"].strip()
        if not text:
            raise ServiceValidationError("text is empty")
        payload: dict = {"text": text, "urgent": bool(call.data.get("urgent"))}
        if due := call.data.get("due"):
            payload["due"] = due.isoformat()
        return await _create(hass, call, "reminder", payload)

    hass.services.async_register(DOMAIN, SERVICE_CREATE_NOTE, create_note, NOTE_SCHEMA, SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, SERVICE_CREATE_REMINDER, create_reminder, REMINDER_SCHEMA, SupportsResponse.OPTIONAL)

    async def complete_reminder(call: ServiceCall) -> ServiceResponse:
        return await _reminder_action(hass, call, "reminder_done", {"id": _reminder_id(call)})

    async def snooze_reminder(call: ServiceCall) -> ServiceResponse:
        until = snooze_until(dt_util.now(), call.data.get("minutes"), call.data.get("until"))
        return await _reminder_action(hass, call, "reminder_snooze", {"id": _reminder_id(call), "until": until.isoformat()})

    hass.services.async_register(DOMAIN, SERVICE_COMPLETE_REMINDER, complete_reminder, DONE_SCHEMA, SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, SERVICE_SNOOZE_REMINDER, snooze_reminder, SNOOZE_SCHEMA, SupportsResponse.OPTIONAL)


def _reminder_id(call: ServiceCall) -> str:
    note_id = call.data["id"].strip()
    if not note_id or len(note_id) > 100:
        raise ServiceValidationError("id isn't a SKeep reminder id")
    return note_id


async def _reminder_action(hass: HomeAssistant, call: ServiceCall, kind: str, payload: dict) -> ServiceResponse:
    runtime = _runtime(hass, call)
    try:
        return await runtime.reminder_action(kind, payload)
    except SkeepRequestError as err:
        raise ServiceValidationError(f"SKeep refused it: {err}") from err
    except SkeepError as err:
        raise HomeAssistantError(f"Couldn't reach SKeep, and the queue is full: {err}") from err


async def _create(hass: HomeAssistant, call: ServiceCall, kind: str, payload: dict) -> ServiceResponse:
    runtime = _runtime(hass, call)
    try:
        return await runtime.create(kind, payload)
    except SkeepRequestError as err:
        raise ServiceValidationError(f"SKeep refused it: {err}") from err
    except SkeepError as err:
        raise HomeAssistantError(f"Couldn't reach SKeep, and the queue is full: {err}") from err
