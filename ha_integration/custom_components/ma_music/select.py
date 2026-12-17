"""Плеер / комната: SelectEntity с живыми опциями из /rooms.json моста."""

from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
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
    """Добавить select-сущность плеера."""
    async_add_entities([MaMusicPlayerSelect(entry, entry.runtime_data)])


class MaMusicPlayerSelect(CoordinatorEntity, SelectEntity):
    """Выбор плеера/комнаты: опции = комнаты + плееры из /rooms.json."""

    _attr_name = "Player"
    _attr_icon = "mdi:speaker"
    _attr_has_entity_name = False

    def __init__(
        self,
        entry: ConfigEntry,
        runtime: MaMusicRuntime,
    ) -> None:
        """Инициализация: координатор комнат, уникальный id, привязка к устройству."""
        super().__init__(runtime.coordinator_rooms)
        self._entry = entry
        self._runtime = runtime
        self._attr_unique_id = f"{entry.entry_id}-player"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="MA Music",
            manufacturer="ma_client",
            model="bridge",
        )
        self._attr_current_option = runtime.player or None

    @property
    def options(self) -> list[str]:
        """Доступные плееры/комнаты (из последнего /rooms.json)."""
        return self._runtime.options

    @property
    def current_option(self) -> str | None:
        """Выбранный плеер."""
        return self._runtime.player or None

    def _handle_coordinator_update(self) -> None:
        """После синка списка: если текущий плеер пропал — берём первый."""
        options = self._runtime.options
        if self._runtime.player not in options and options:
            self._runtime.player = options[0]
        self._attr_current_option = self._runtime.player or None
        self.async_write_ha_state()

    async def async_select_option(self, option: str) -> None:
        """Выбрать плеера (значение уйдёт в room= при нажатии кнопки)."""
        self._runtime.player = option
        self._attr_current_option = option
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """При добавлении обновить опции сразу, не дожидаясь синка."""
        await super().async_added_to_hass()
        if self.coordinator:
            await self.coordinator.async_request_refresh()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Атрибут: полный список источников опций."""
        return {"rooms_json": self._runtime.options}
