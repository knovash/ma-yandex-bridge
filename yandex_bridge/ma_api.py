"""Тонкие обёртки над API MA-сервера (реальные вызовы, сверены по исходникам).

Провайдер живёт внутри MA: команды выполняются прямыми python-вызовами
self.mass.players.* (вместо WS-клиента MaClient из sa_client).

Сверено с music_assistant/controllers/players/ (playback.py, volume.py, base.py):
- @api_command("players/cmd/volume_set")  → cmd_volume_set(player_id, volume_level)
- @api_command("players/cmd/play_pause")  → cmd_play_pause(player_id)
- @api_command("players/cmd/next")        → cmd_next_track(player_id)
- @api_command("players/cmd/previous")    → cmd_previous_track(player_id)
- @api_command("players/cmd/play|pause")  → cmd_play / cmd_pause
- mass.players.get_player(player_id) → Player (.state, .volume_level, .available, .name)
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

LOGGER = logging.getLogger(__name__)


async def volume_set(mass: MusicAssistant, player_id: str, level: int) -> bool:
    """Громкость плеера (УДЯ: range instance=volume, absolute)."""
    try:
        await mass.players.cmd_volume_set(player_id, int(level))
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA volume_set(%s, %s) failed: %s", player_id, level, exc)
        return False


async def play_pause(mass: MusicAssistant, player_id: str) -> bool:
    """Пауза/продолжить (УДЯ: toggle instance=pause)."""
    try:
        await mass.players.cmd_play_pause(player_id)
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA play_pause(%s) failed: %s", player_id, exc)
        return False


async def group(mass: MusicAssistant, player_id: str, target_player_id: str) -> bool:
    """Присоединить плеер к синхрогруппе/лидеру (players/cmd/group).

    Присоединённый плеер начинает играть тот же поток, что и лидер
    (аналог LMS sync при включении второй колонки).
    """
    try:
        await mass.players.cmd_group(player_id, target_player_id)
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA group(%s → %s) failed: %s", player_id, target_player_id, exc)
        return False


async def ungroup(mass: MusicAssistant, player_id: str) -> bool:
    """Вывести плеер из синхрогруппы (players/cmd/ungroup)."""
    try:
        await mass.players.cmd_ungroup(player_id)
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA ungroup(%s) failed: %s", player_id, exc)
        return False


async def next_track(mass: MusicAssistant, player_id: str) -> bool:
    """Следующий трек (УДЯ: range instance=channel, relative=+1)."""
    try:
        await mass.players.cmd_next_track(player_id)
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA next(%s) failed: %s", player_id, exc)
        return False


async def previous_track(mass: MusicAssistant, player_id: str) -> bool:
    """Предыдущий трек (УДЯ: range instance=channel, relative=-1)."""
    try:
        await mass.players.cmd_previous_track(player_id)
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA previous(%s) failed: %s", player_id, exc)
        return False


async def play(mass: MusicAssistant, player_id: str) -> bool:
    """Играть (УДЯ: on_off on=true)."""
    try:
        await mass.players.cmd_play(player_id)
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA play(%s) failed: %s", player_id, exc)
        return False


async def pause(mass: MusicAssistant, player_id: str) -> bool:
    """Пауза (УДЯ: on_off on=false)."""
    try:
        await mass.players.cmd_pause(player_id)
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA pause(%s) failed: %s", player_id, exc)
        return False


def player_state(mass: MusicAssistant, player_id: str) -> dict:
    """Текущее состояние плеера: volume, playback, powered, available."""
    player = mass.players.get_player(player_id)
    if player is None:
        return {"volume": 0, "playback": "idle", "available": False, "powered": False}
    try:
        state = getattr(player, "state", None)
        playback = getattr(state, "value", None) or str(state or "idle")
        return {
            "volume": int(getattr(player, "volume_level", 0) or 0),
            "playback": playback,
            "available": bool(getattr(player, "available", False)),
            "powered": getattr(player, "powered", None),
        }
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA player_state(%s) failed: %s", player_id, exc)
        return {"volume": 0, "playback": "idle", "available": False, "powered": False}
