"""Кнопка «Включить»: поиск исполнителя в Spotify на выбранном плеере."""

from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import MaMusicRuntime
from .const import DOMAIN

LOGGER = logging.getLogger(__package__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Добавить button-сущность воспроизведения."""
    async_add_entities([MaMusicPlayButton(entry, entry.runtime_data)])


class MaMusicPlayButton(ButtonEntity):
    """Нажатие = /cmd?action=spotify_artist&room=<плеер>&value=<исполнитель>."""

    _attr_name = "Play"
    _attr_icon = "mdi:play-circle"
    _attr_has_entity_name = False

    def __init__(self, entry: ConfigEntry, runtime: MaMusicRuntime) -> None:
        """Инициализация: ссылка на runtime и сенсор «что играет»."""
        self._entry = entry
        self._runtime = runtime
        self._attr_unique_id = f"{entry.entry_id}-play"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="MA Music",
            manufacturer="ma_client",
            model="bridge",
        )

    async def async_press(self) -> None:
        """Включить: поиск top tracks и play на плеере (мост /cmd)."""
        result = await self._runtime.play()
        if result.startswith("ERROR"):
            LOGGER.warning("MA Music play failed: %s", result)
            self._attr_extra_state_attributes = {"last_result": result}
            return
        LOGGER.info("MA Music play: %s", result)
        self._attr_extra_state_attributes = {"last_result": result}
        co = self._runtime.coordinator_np
        if co is not None:
            await co.async_request_refresh()
