"""Button to trigger a manual Mi Fitness sync."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import MiFitnessConfigEntry, WeightSyncController
from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MiFitnessConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    controller = entry.runtime_data
    async_add_entities([MiFitnessSyncButton(entry, controller)])


class MiFitnessSyncButton(ButtonEntity):
    """Pressing this button uploads the current weight immediately."""

    _attr_has_entity_name = True
    _attr_translation_key = "sync_now"

    def __init__(self, entry: ConfigEntry, controller: WeightSyncController) -> None:
        self._entry = entry
        self._controller = controller
        self._attr_unique_id = f"{entry.entry_id}_sync_button"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=f"Mi Fitness ({entry.data.get('email', 'Mi account')})",
            model="Weight Sync",
        )

    async def async_press(self) -> None:
        await self._controller.async_manual_sync()
