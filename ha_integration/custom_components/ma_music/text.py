"""Поле «Исполнитель»: текстовая сущность HA."""

from __future__ import annotations

from homeassistant.components.text import TextEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import MaMusicRuntime
from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Добавить text-сущность исполнителя."""
    async_add_entities([MaMusicArtistText(entry, entry.runtime_data)])


class MaMusicArtistText(TextEntity):
    """Исполнитель: значение читает кнопка Play (и синк для сенсора)."""

    _attr_name = "Artist"
    _attr_icon = "mdi:artist"
    _attr_max = 60
    _attr_has_entity_name = False

    def __init__(self, entry: ConfigEntry, runtime: MaMusicRuntime) -> None:
        """Инициализация: значение живёт в runtime записи конфига."""
        self._entry = entry
        self._runtime = runtime
        self._attr_unique_id = f"{entry.entry_id}-artist"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="MA Music",
            manufacturer="ma_client",
            model="bridge",
        )
        self._attr_native_value = runtime.artist or None

    async def async_set_value(self, value: str) -> None:
        """Сохранить исполнителя (Enter в карточке)."""
        self._runtime.artist = value.strip()
        self._attr_native_value = self._runtime.artist or None
        self.async_write_ha_state()
