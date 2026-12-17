"""Config flow: настройка адреса моста ma_client."""

from __future__ import annotations

import asyncio

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_HOST, DEFAULT_HOST, DOMAIN, TIMEOUT_ROOMS


async def _validate_bridge(hass: HomeAssistant, host: str) -> bool:
    """Мост отвечает и отдаёт непустой список комнат/плееров?"""
    session = async_get_clientsession(hass)
    try:
        async with asyncio.timeout(TIMEOUT_ROOMS):
            resp = await session.get(f"http://{host}/rooms.json")
            resp.raise_for_status()
            data = await resp.json()
    except Exception:  # noqa: BLE001 — любая сетевая ошибка = не подключились
        return False
    return bool(data.get("rooms") or data.get("players"))


class MaMusicConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Настройка интеграции через UI HA."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict | None = None
    ) -> FlowResult:
        """Шаг «user»: адрес моста (host:port)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = str(user_input[CONF_HOST]).strip()
            await self.async_set_unique_id(host)
            self._abort_if_unique_id_configured()
            if await _validate_bridge(self.hass, host):
                return self.async_create_entry(
                    title=f"MA Music ({host})", data={CONF_HOST: host}
                )
            errors["base"] = "cannot_connect"
        schema = vol.Schema(
            {vol.Required(CONF_HOST, default=DEFAULT_HOST): str}
        )
        return self.async_show_form(
            step_id="user", data_schema=schema, errors=errors
        )
