"""binary_sensor.skeep_connection: is HA connected to SKeep right now (and what's waiting)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SkeepConfigEntry
from .const import CONF_URL, DOMAIN, SIGNAL_CONNECTION, VERSION


async def async_setup_entry(hass: HomeAssistant, entry: SkeepConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([SkeepConnectionSensor(entry)])


class SkeepConnectionSensor(BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "connection"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, entry: SkeepConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.unique_id or entry.entry_id}_connection"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.unique_id or entry.entry_id)},
            name="SKeep",
            manufacturer="SKeep",
            model="Notes server",
            sw_version=VERSION,
            entry_type=DeviceEntryType.SERVICE,
            configuration_url=entry.data[CONF_URL],
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_CONNECTION + self._entry.entry_id, self.async_write_ha_state)
        )

    @property
    def is_on(self) -> bool:
        return self._entry.runtime_data.connection.connected

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        rt = self._entry.runtime_data
        return {
            "skeep_version": rt.server_version,
            "mirrored_lists": sorted(rt.mirrors),
            "queued_to_send": len(rt.data.outbox),
            "last_error": rt.connection.last_error if not rt.connection.connected else None,
        }
