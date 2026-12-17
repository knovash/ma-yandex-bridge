"""Общее состояние записи конфига MA Music (мост, выбор, координаторы)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from aiohttp.client import ClientSession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import TIMEOUT_PLAY


@dataclass
class MaMusicRuntime:
    """Сессия к мосту, выбор пользователя, координаторы опроса."""

    session: ClientSession
    host: str
    player: str = ""
    artist: str = ""
    coordinator_rooms: DataUpdateCoordinator | None = None
    coordinator_np: DataUpdateCoordinator | None = None

    @property
    def options(self) -> list[str]:
        """Комнаты + плееры из последнего /rooms.json (без пустых и дублей)."""
        co = self.coordinator_rooms
        data = co.data if co else None
        rooms = list((data or {}).get("rooms") or [])
        players = list((data or {}).get("players") or [])
        merged: list[str] = []
        for opt in rooms + players:
            if opt and opt not in merged:
                merged.append(opt)
        return merged

    async def play(self) -> str:
        """Включить исполнителя (top tracks) на выбранном плеере.

        Возвращает текст ответа моста (имя артиста или ERROR …).
        """
        if not self.player or not self.artist.strip():
            return "ERROR: не выбран плеер или пустой исполнитель"
        async with asyncio.timeout(TIMEOUT_PLAY):
            resp = await self.session.get(
                f"http://{self.host}/cmd",
                params={
                    "action": "spotify_artist",
                    "room": self.player,
                    "value": self.artist.strip(),
                },
            )
            return (await resp.text()).strip()
