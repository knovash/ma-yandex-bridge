"""Интеграция MA Music: дашборд «Музыка» через мост ma_client.

Сущности:
- select.player      — плеер/комната (опции из /rooms.json моста);
- text.artist        — исполнитель;
- button.play        — включить: /cmd?action=spotify_artist&room=…&value=…;
- sensor.now_playing — «что играет» на выбранном плеере.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    DOMAIN,
    TIMEOUT_NOW_PLAYING,
    TIMEOUT_ROOMS,
    UPDATE_NOW_PLAYING_SEC,
    UPDATE_ROOMS_MIN,
)
from .runtime import MaMusicRuntime

PLATFORMS = ["button", "select", "sensor", "text"]

LOGGER = logging.getLogger(__package__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Настройка интеграции: сессия, координаторы, платформы."""
    host = str(entry.data["host"]).strip()
    session = async_get_clientsession(hass)
    runtime = MaMusicRuntime(session=session, host=host)

    async def _fetch_rooms() -> dict:
        async with asyncio.timeout(TIMEOUT_ROOMS):
            resp = await session.get(f"http://{host}/rooms.json")
            resp.raise_for_status()
            return await resp.json()

    runtime.coordinator_rooms = DataUpdateCoordinator(
        hass,
        LOGGER,
        name=f"{DOMAIN} rooms ({host})",
        update_interval=timedelta(minutes=UPDATE_ROOMS_MIN),
        update_method=_fetch_rooms,
    )
    await runtime.coordinator_rooms.async_config_entry_first_refresh()

    options = runtime.options
    if runtime.player not in options and options:
        runtime.player = options[0]

    async def _fetch_now_playing() -> str:
        if not runtime.player:
            return ""
        async with asyncio.timeout(TIMEOUT_NOW_PLAYING):
            resp = await session.get(
                f"http://{host}/cmd",
                params={"action": "whats_playing_text", "room": runtime.player},
            )
            return (await resp.text()).strip()

    runtime.coordinator_np = DataUpdateCoordinator(
        hass,
        LOGGER,
        name=f"{DOMAIN} now playing ({host})",
        update_interval=timedelta(seconds=UPDATE_NOW_PLAYING_SEC),
        update_method=_fetch_now_playing,
    )
    await runtime.coordinator_np.async_refresh()

    entry.runtime_data = runtime
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Выгрузка: снять платформы."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
