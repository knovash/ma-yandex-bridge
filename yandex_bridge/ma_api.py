"""Тонкие обёртки над API MA-сервера (реальные вызовы, сверены по исходникам).

Провайдер живёт внутри MA: команды выполняются прямыми python-вызовами
self.mass.players.* (вместо WS-клиента MaClient из sa_client).

Сверено с music_assistant/controllers/players/ (playback.py, volume.py, base.py):
- @api_command("players/cmd/volume_set")  → cmd_volume_set(player_id, volume_level)
- @api_command("players/cmd/play_pause")  → cmd_play_pause(player_id)
- @api_command("players/cmd/next")        → cmd_next_track(player_id)
- @api_command("players/cmd/previous")    → cmd_previous_track(player_id)
- @api_command("players/cmd/play|pause")  → cmd_play / cmd_pause
- mass.players.get_player(player_id) → Player (.playback_state, .volume_level, .available, .name)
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


async def radio_favorites(mass: MusicAssistant, limit: int = 9) -> list:
    """Избранные радио MA (Discover → Favorite Radio station), порядок как в списке UI."""
    try:
        items = await mass.music.radios.library_items(favorite=True)
        return list(items or [])[:limit]
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA radio_favorites failed: %s", exc)
        return []


async def play_media(mass: MusicAssistant, player_id: str, uri: str) -> bool:
    """Играть медиа по uri на плеере (queue_id плеера == player_id)."""
    try:
        try:
            from music_assistant_models.enums import QueueOption  # noqa: PLC0415

            option = QueueOption.PLAY
        except ImportError:  # standalone-загрузка вне MA (тесты)
            option = "play"
        await mass.player_queues.play_media(player_id, uri, option)
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA play_media(%s, %s) failed: %s", player_id, uri, exc)
        return False


async def play_radio_channel(mass: MusicAssistant, player_id: str, channel: int) -> bool:
    """Цифровой канал УДЯ → N-е радио из Избранного MA (Discover → Favorite Radio station).

    Каналы 1..9 соответствуют первым 9 позициям списка; если избранных меньше,
    чем номер канала, играется последнее доступное.
    """
    channel = int(channel or 0)
    if channel < 1:
        LOGGER.warning("radio channel %s < 1 — игнор", channel)
        return False
    favorites = await radio_favorites(mass, limit=max(channel, 9))
    if not favorites:
        LOGGER.warning("radio channel %s: избранных радио нет", channel)
        return False
    radio = favorites[min(channel, len(favorites)) - 1]
    uri = getattr(radio, "uri", None)
    name = getattr(radio, "name", uri)
    LOGGER.info("radio channel %s → %s (%s)", channel, name, uri)
    if not uri:
        LOGGER.warning("radio channel %s: у «%s» нет uri", channel, name)
        return False
    return await play_media(mass, player_id, uri)


def player_state(mass: MusicAssistant, player_id: str) -> dict:
    """Текущее состояние плеера: volume, playback, powered, available.

    ВАЖНО: состояние читается через player.playback_state (УДЯ on = «играет
    ли сейчас»). Устаревший player.state возвращает repr Player-объекта —
    та же ловушка, что в _find_playing_other (см. план 2026-12-10).
    Плеер в синхрогруппе (synced_to) считается играющим, если играет лидер:
    после group() follower может ещё не получить собственный PLAYING.
    """
    player = mass.players.get_player(player_id)
    if player is None:
        return {"volume": 0, "playback": "idle", "available": False, "powered": False}
    try:
        playback_state = getattr(player, "playback_state", None)
        playback = playback_state.value if playback_state is not None else "idle"
        if playback != "playing":
            synced_to = getattr(player, "synced_to", None)
            if synced_to:
                leader = mass.players.get_player(synced_to)
                leader_state = getattr(leader, "playback_state", None) if leader else None
                leader_playing = bool(
                    leader_state is not None and leader_state.value == "playing"
                )
                LOGGER.info(
                    "player_state(%s): playback=%s synced_to=%s leader_playing=%s",
                    player_id, playback, synced_to, leader_playing,
                )
                if leader_playing:
                    playback = "playing"
        playing = playback == "playing"
        return {
            "volume": int(getattr(player, "volume_level", 0) or 0),
            "playback": playback,
            "available": bool(getattr(player, "available", False)),
            "powered": playing,
        }
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA player_state(%s) failed: %s", player_id, exc)
        return {"volume": 0, "playback": "idle", "available": False, "powered": False}
