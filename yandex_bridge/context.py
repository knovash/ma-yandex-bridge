"""Контекст ma_client: комнаты, id устройств, состояния, команды.

Две реализации:
- YandexBridgeProvider (M2): состояния/команды через mass API (провайдер внутри MA)
- LocalSimContext (scripts/local_run.py): стенд без MA для отработки релея —
  состояния статичны, команды печатаются в лог.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

try:
    from .device_ids import music_device_id
except ImportError:  # standalone-загрузка модуля по файлу (scripts/local_run.py)
    from device_ids import music_device_id  # type: ignore[no-redef]

LOGGER = logging.getLogger(__name__)


@dataclass
class BridgeContext:
    """Базовый контекст: uid, комнаты (room -> player_id), источник состояний."""

    uid: str
    rooms: dict[str, str] = field(default_factory=dict)  # room -> player_id
    mass: object | None = None  # MusicAssistant или None (standalone)

    def device_id(self, room: str) -> str:
        """Детерминированный id «музыка|uid|room» — совпадает с sa_client."""
        return music_device_id(self.uid, room)

    def room_by_device_id(self, dev_id: str) -> str | None:
        """Комната по id устройства (вычислением, без таблицы)."""
        for room in self.rooms:
            if self.device_id(room) == dev_id:
                return room
        return None

    def device_ids(self) -> list[str]:
        """Все id устройств этого клиента."""
        return [self.device_id(room) for room in self.rooms]

    # --- состояния (переопределяется наследниками) ---

    async def get_state(self, room: str) -> dict:
        """Состояние комнаты: volume, playback, available."""
        return {"volume": 0, "playback": "idle", "available": False}

    # --- команды (переопределяется наследниками) ---

    async def do_command(self, room: str, instance: str, value, relative: bool) -> bool:
        """Выполнить команду УДЯ: volume/on/channel(pause)."""
        raise NotImplementedError


class LocalSimContext(BridgeContext):
    """Standalone-контекст для локального теста релея (без MA)."""

    def __init__(self, uid: str, rooms: list[str], default_volume: int = 15) -> None:
        super().__init__(uid=uid, rooms={room: f"sim_{i}" for i, room in enumerate(rooms)})
        self.volume = {room: default_volume for room in rooms}
        self.playback = {room: "paused" for room in rooms}

    async def get_state(self, room: str) -> dict:
        return {
            "volume": self.volume.get(room, 0),
            "playback": self.playback.get(room, "idle"),
            "available": True,
        }

    async def do_command(self, room: str, instance: str, value, relative: bool) -> bool:
        if instance == "volume":
            cur = self.volume.get(room, 0)
            new = max(1, min(100, cur + value if relative else value))
            self.volume[room] = new
            LOGGER.info("SIM [%s] volume: %s -> %s", room, cur, new)
            return True
        if instance == "channel":
            direction = "next" if (value or 0) > 0 else "previous"
            LOGGER.info("SIM [%s] track %s", room, direction)
            return True
        if instance == "on":
            LOGGER.info("SIM [%s] power %s", room, "on" if value else "off(=pause)")
            return True
        LOGGER.warning("SIM [%s] неизвестная команда %s=%s", room, instance, value)
        return False
