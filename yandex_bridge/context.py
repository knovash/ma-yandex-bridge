"""Контекст ma_client: комнаты, id устройств, состояния, команды.

Реализации:
- MassBridgeContext: провайдер ВНУТРИ MA — комнаты собираются ДИНАМИЧЕСКИ
  при каждом запросе УДЯ (provider._collect_rooms()), чтобы привязки
  переживали включение/выключение плееров без рестарта MA
- LocalSimContext (scripts/local_run.py): стенд без MA для отработки релея
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

try:
    from . import ma_api
except ImportError:  # standalone-загрузка модуля по файлу (scripts/local_run.py)
    import ma_api  # type: ignore[no-redef]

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
        uid = getattr(getattr(self, "provider", None), "id_gen_uid", None) or self.uid
        return music_device_id(uid, room)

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


class MassBridgeContext(BridgeContext):
    """Контекст с РЕАЛЬНЫМ MA: комнаты/состояния/команды через mass API.

    rooms — динамическое свойство: при каждом обращении пересобирается
    через provider._collect_rooms() (плееры включаются/выключаются —
    привязки следуют за доступностью без рестарта MA).
    """

    def __init__(self, provider) -> None:
        super().__init__(uid=provider.id_gen_uid, rooms={}, mass=provider.mass)
        self.provider = provider

    @property
    def rooms(self) -> dict[str, str]:
        """room -> player_id, пересобирается при каждом обращении."""
        try:
            return self.provider._collect_rooms()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("rooms collection failed: %s", exc)
            return {}

    @rooms.setter
    def rooms(self, value: dict[str, str]) -> None:
        """No-op: rooms динамические (родительский __init__ присваивает {})."""

    async def get_state(self, room: str) -> dict:
        player_id = self.rooms.get(room)
        if not player_id or self.mass is None:
            return {"volume": 0, "playback": "idle", "available": False}
        return ma_api.player_state(self.mass, player_id)

    async def do_command(self, room: str, instance: str, value, relative: bool) -> bool:
        player_id = self.rooms.get(room)
        if not player_id or self.mass is None:
            return False
        try:
            if instance == "volume":
                if relative:
                    player = self.mass.players.get_player(player_id)
                    cur = int(getattr(player, "volume_level", 0) or 0) if player else 0
                    value = max(1, min(100, cur + int(value or 0)))
                return await ma_api.volume_set(self.mass, player_id, int(value))
            if instance == "channel":
                if (value or 0) > 0:
                    return await ma_api.next_track(self.mass, player_id)
                return await ma_api.previous_track(self.mass, player_id)
            if instance == "on":
                return (
                    await ma_api.play(self.mass, player_id)
                    if value
                    else await ma_api.pause(self.mass, player_id)
                )
            if instance == "pause":
                return await ma_api.play_pause(self.mass, player_id)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("do_command(%s, %s=%s) failed: %s", room, instance, value, exc)
            return False
        LOGGER.warning("do_command: неизвестная команда %s=%s (%s)", instance, value, room)
        return False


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
