"""Сенсор «Сейчас играет» на выбранном плеере."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import MaMusicRuntime
from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Добавить сенсор «что играет»."""
    async_add_entities([MaMusicNowPlayingSensor(entry, entry.runtime_data)])


class MaMusicNowPlayingSensor(CoordinatorEntity, SensorEntity):
    """Опрашивает /cmd whats_playing_text для выбранного плеера."""

    _attr_name = "Now Playing"
    _attr_icon = "mdi:music-note"
    _attr_has_entity_name = False

    def __init__(self, entry: ConfigEntry, runtime: MaMusicRuntime) -> None:
        """Инициализация: координатор «что играет» из runtime."""
        super().__init__(runtime.coordinator_np)
        self._entry = entry
        self._runtime = runtime
        self._attr_unique_id = f"{entry.entry_id}-now-playing"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="MA Music",
            manufacturer="ma_client",
            model="bridge",
        )

    @property
    def native_value(self) -> str | None:
        """Текст «что играет» (без префикса MA:), максимум 255 символов."""
        value = (self.coordinator.data if self.coordinator else "") or ""
        value = str(value).strip()
        if value.startswith("MA:"):
            value = value[3:].strip()
        return value[:255] or None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Атрибут: какой плеер опрашивается."""
        return {"player": self._runtime.player or None}
