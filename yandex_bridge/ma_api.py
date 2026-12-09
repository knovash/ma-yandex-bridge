"""Тонкие обёртки над API MA-сервера (M2/M3).

Провайдер живёт внутри MA: команды выполняются прямыми python-вызовами
self.mass.players / self.mass.player_queues (вместо WS-клиента MaClient
из sa_client). Точные сигнатуры сверить при реализации M2 по
music_assistant/controllers/players и player_queues (register_api_command).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

LOGGER = logging.getLogger(__name__)


async def volume_set(mass: MusicAssistant, player_id: str, level: int) -> bool:
    """Громкость плеера (аналог ma_volume sa_client)."""
    # TODO(M2): await mass.players.volume_set(player_id, level) — сверить сигнатуру
    raise NotImplementedError("M2")


async def play_pause(mass: MusicAssistant, player_id: str) -> bool:
    """Пауза/продолжить (аналог ma_play_pause)."""
    raise NotImplementedError("M2")


async def next_track(mass: MusicAssistant, player_id: str) -> bool:
    """Следующий трек (аналог ma_next)."""
    raise NotImplementedError("M2")


async def previous_track(mass: MusicAssistant, player_id: str) -> bool:
    """Предыдущий трек (аналог ma_prev)."""
    raise NotImplementedError("M2")
