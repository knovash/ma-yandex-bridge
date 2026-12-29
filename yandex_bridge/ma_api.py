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
- @api_command("player_queues/shuffle")    → set_shuffle(queue_id, shuffle_enabled)
- @api_command("player_queues/repeat")     → set_repeat(queue_id, repeat_mode: RepeatMode)
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import random
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

LOGGER = logging.getLogger(__name__)

# Пауза перед повтором пустого поиска: Spotify Rate Limiter (429) отдаёт
# пустой результат с первого раза при серии поисков (кейс владельца 17.12,
# 07:42 «включи nine inch nails»), провайдер ретраит сам с бэкоффом ~13 с —
# мост даёт запросу второй шанс одним повтором после этой паузы.
_SEARCH_RETRY_PAUSE_S = 12

# «Время-Громкость»: отметки активности воспроизведения (saveLastTime sa_client —
# условие «играл ≤5 мин назад → включается на текущей громкости»). Опционально:
# харнессы тестов грузят ma_api по файлу без sys.path моста — тогда None.
try:
    from . import timevol as timevol_mod
except ImportError:
    try:
        import timevol as timevol_mod  # type: ignore[no-redef]
    except ImportError:  # standalone-загрузка по файлу (tests/test_channel_radio)
        timevol_mod = None  # type: ignore[no-redef]

try:
    from . import requests_log as _rj
except ImportError:
    try:
        import requests_log as _rj  # type: ignore[no-redef]
    except ImportError:  # standalone-загрузка по файлу (tests/test_channel_radio)
        _rj = None  # type: ignore[no-redef]


def _ma_j(desc: str, result: str = "ok", endpoint: str | None = None,
          payload: dict | None = None, method: str = "POST") -> None:
    """Журнал /requests: команда, отправленная плагином в MA (владелец 22.12).

    Пишется каждая изменяющая команда, ошибки исполнения — в result. Для
    команд с endpoint дополнительно второй строкой пишется запрос к REST
    API MA: METHOD /api/<endpoint> и payload. Журнал не ломает команды.
    """
    if _rj is None:
        return
    try:
        _rj.log_event("ma", desc, result)
    except Exception:  # noqa: BLE001 — журнал не ломает команду
        pass
    if not endpoint:
        return
    try:
        if payload is not None:
            _rj.log_event(
                "ma",
                f"{method} /api/{endpoint} -d "
                + json.dumps(payload, ensure_ascii=False),
            )
        else:
            _rj.log_event("ma", f"{method} /api/{endpoint}")
    except Exception:  # noqa: BLE001 — журнал не ломает команду
        pass


def _note_playing(player_id: str) -> None:
    """Отметить активность плеера для «Время-Громкость» (модуль может отсутствовать)."""
    if timevol_mod is not None:
        timevol_mod.note_playing(player_id)


async def volume_set(mass: MusicAssistant, player_id: str, level: int) -> bool:
    """Громкость плеера (УДЯ: range instance=volume, absolute)."""
    try:
        await mass.players.cmd_volume_set(player_id, int(level))
        _ma_j(
            f"volume {player_id} = {int(level)}",
            endpoint="players/cmd/volume_set",
            payload={"player_id": player_id, "volume_level": int(level)},
        )
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA volume_set(%s, %s) failed: %s", player_id, level, exc)
        _ma_j(f"volume {player_id} = {int(level)}", f"ошибка: {exc}")
        return False


async def volume_step(mass: MusicAssistant, player_id: str, step: int) -> bool:
    """Шаг громкости ±step % (кнопки «Тише»/«Громче»; как ma_vol_up/dn :8888)."""
    try:
        player = mass.players.get_player(player_id)
    except Exception:  # noqa: BLE001
        player = None
    if player is None or not getattr(player, "available", False):
        LOGGER.warning("MA volume_step(%s): плеер недоступен", player_id)
        return False
    cur = int(getattr(player, "volume_level", 0) or 0)
    level = max(0, min(100, cur + int(step)))
    return await volume_set(mass, player_id, level)


async def play_pause(mass: MusicAssistant, player_id: str) -> bool:
    """Пауза/продолжить (УДЯ: toggle instance=pause)."""
    try:
        await mass.players.cmd_play_pause(player_id)
        _note_playing(player_id)  # и пауза, и продолжение = недавняя активность
        _ma_j(f"play_pause {player_id}", endpoint="players/cmd/play_pause",
              payload={"player_id": player_id})
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA play_pause(%s) failed: %s", player_id, exc)
        _ma_j(f"play_pause {player_id}", f"ошибка: {exc}")
        return False


async def group(mass: MusicAssistant, player_id: str, target_player_id: str) -> bool:
    """Присоединить плеер к синхрогруппе/лидеру (players/cmd/group).

    Присоединённый плеер начинает играть тот же поток, что и лидер
    (аналог LMS sync при включении второй колонки).
    """
    try:
        await mass.players.cmd_group(player_id, target_player_id)
        _note_playing(player_id)
        _ma_j(
            f"group {player_id} → {target_player_id}",
            endpoint="players/cmd/group",
            payload={"source_player_id": player_id, "target_player_id": target_player_id},
        )
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA group(%s → %s) failed: %s", player_id, target_player_id, exc)
        _ma_j(f"group {player_id} → {target_player_id}", f"ошибка: {exc}")
        return False


async def ungroup(mass: MusicAssistant, player_id: str) -> bool:
    """Вывести плеер из синхрогруппы (players/cmd/ungroup)."""
    try:
        await mass.players.cmd_ungroup(player_id)
        _ma_j(f"ungroup {player_id}", endpoint="players/cmd/ungroup",
              payload={"player_id": player_id})
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA ungroup(%s) failed: %s", player_id, exc)
        _ma_j(f"ungroup {player_id}", f"ошибка: {exc}")
        return False


# --- лок команд: шедуллер не разбирает группы, пока выполняется команда ------

_cmd_active = 0


def cmd_begin() -> None:
    """Отметить начало команды моста (счётчик активных команд)."""
    global _cmd_active
    _cmd_active += 1


def cmd_end() -> None:
    """Команда моста завершена."""
    global _cmd_active
    _cmd_active = max(0, _cmd_active - 1)


def commands_running() -> bool:
    """Выполняется ли сейчас хотя бы одна команда моста (для шедуллера)."""
    return _cmd_active > 0


BRIDGE_GROUPS_RAW = "bridge_groups"


def _bridge_groups_load(mass: MusicAssistant, provider) -> set:
    """Реестр pids universal-групп, созданных мостом (RAW bridge_groups)."""
    try:
        raw = mass.config.get_raw_provider_config_value(
            provider.instance_id, BRIDGE_GROUPS_RAW
        )
        data = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw or [])
        if isinstance(data, list):
            return {str(x) for x in data}
    except Exception:  # noqa: BLE001
        pass
    return set()


def bridge_groups_save(mass: MusicAssistant, provider, pids: set) -> None:
    """Сохранить реестр групп моста (RAW bridge_groups)."""
    try:
        setter = getattr(mass.config, "set_raw_provider_config_value", None)
        if setter is None:
            return
        res = setter(provider.instance_id, BRIDGE_GROUPS_RAW, json.dumps(sorted(pids)))
        if asyncio.iscoroutine(res):
            # setter корутинный — сохраняем в фоне (мы внутри живого цикла)
            asyncio.create_task(res)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("bridge_groups save failed: %s", exc)


def bridge_group_register(mass: MusicAssistant, provider, grp_pid: str) -> None:
    """Запомнить групповой плеер, созданный мостом (для шедуллера)."""
    pids = _bridge_groups_load(mass, provider)
    pids.add(str(grp_pid))
    bridge_groups_save(mass, provider, pids)


def bridge_group_unregister(mass: MusicAssistant, provider, grp_pid: str) -> None:
    """Группа моста удалена/распалась — убрать из реестра."""
    pids = _bridge_groups_load(mass, provider)
    if str(grp_pid) in pids:
        pids.discard(str(grp_pid))
        bridge_groups_save(mass, provider, pids)


IDLE_TICKS_BEFORE_DISSOLVE = 2  # неиграющих тиков подряд (~2 мин) до разбора
_idle_streak: dict[str, int] = {}


async def dissolve_idle_groups(mass: MusicAssistant, provider=None) -> list[str]:
    """Разобрать ЛЮБЫЕ universal-группы, которые не играют (шедуллер 60 сек,
    решение владельца 22.12): и созданные мостом, и собранные вручную в MA UI.
    Пауза считается «не играет». Группа разбирается только простояв
    IDLE_TICKS_BEFORE_DISSOLVE тиков подряд: защита медленного старта
    AirPlay-сессии и коротких пауз (кейс 22.12 18:03 — «Street + HomePod3»
    убита через 57 с после создания, пока AirPlay пересобирал сессию после
    PTP-сбоя Street). Перед удалением очередь группы возвращается первому
    члену — иначе источник музыки теряется вместе с группой (кейс 22.12:
    очередь Street ушла на группу → «queue Street is empty» → «включи
    музыку» больше нечего было resume-ить)."""
    dissolved: list[str] = []
    seen: set[str] = set()
    for pl in mass.players.all_players():
        if not _is_universal_group(pl):
            continue
        if not getattr(pl, "available", True):
            continue
        grp_pid = str(pl.player_id)
        seen.add(grp_pid)
        members = _group_members_of(pl)
        if _is_effectively_playing(mass, grp_pid) or any(
            _is_effectively_playing(mass, m) for m in members
        ):
            _idle_streak.pop(grp_pid, None)
            continue
        streak = _idle_streak.get(grp_pid, 0) + 1
        _idle_streak[grp_pid] = streak
        if streak < IDLE_TICKS_BEFORE_DISSOLVE:
            continue
        _idle_streak.pop(grp_pid, None)
        name = str(getattr(pl, "name", "") or grp_pid)
        try:
            if members:
                try:
                    q = mass.player_queues.get_active_queue(grp_pid)
                except Exception:  # noqa: BLE001 — нет очереди у группы
                    q = None
                if queue_has_items(q):
                    try:
                        await mass.player_queues.transfer_queue(
                            grp_pid, members[0], None
                        )
                        LOGGER.info(
                            "dissolve_idle: очередь «%s» возвращена плееру %s",
                            name, members[0],
                        )
                        _ma_j(
                            f"dissolve: очередь «{name}» возвращена {members[0]}",
                            endpoint="player_queues/transfer_queue",
                            payload={"source_queue_id": grp_pid, "target_queue_id": members[0]},
                        )
                    except Exception as exc:  # noqa: BLE001
                        LOGGER.warning(
                            "dissolve_idle: возврат очереди «%s» не удался: %s",
                            name, exc,
                        )
            await mass.players.remove_group_player(grp_pid)
            _ma_j(
                f"dissolve: разбор группы «{name}»",
                endpoint="players/remove_group_player",
                payload={"player_id": grp_pid},
            )
            dissolved.append(name)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("dissolve_idle: группа %s не удалась: %s", name, exc)
            continue
        if provider is not None:
            bridge_group_unregister(mass, provider, grp_pid)
    for stale in [p for p in _idle_streak if p not in seen]:
        _idle_streak.pop(stale, None)
    return dissolved


async def next_track(mass: MusicAssistant, player_id: str) -> bool:
    """Следующий трек (УДЯ: range instance=channel, relative=+1)."""
    try:
        await mass.players.cmd_next_track(player_id)
        _note_playing(player_id)
        _ma_j(f"next {player_id}", endpoint="players/cmd/next",
              payload={"player_id": player_id})
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA next(%s) failed: %s", player_id, exc)
        _ma_j(f"next {player_id}", f"ошибка: {exc}")
        return False


async def previous_track(mass: MusicAssistant, player_id: str) -> bool:
    """Предыдущий трек: ВСЕГДА предыдущий элемент очереди (владелец 15.12).

    Штатный MA prev при elapsed>5с перезапускает текущий трек (возврат в
    начало владельцу не нужен) — поэтому читаем индекс активной очереди и
    играем play_index(current−1). Индекс недоступен (нет очереди) →
    штатный cmd_previous_track как фолбэк.
    (УДЯ: range instance=channel, relative=-1.)
    """
    try:
        q = mass.player_queues.get_active_queue(player_id)
        idx = getattr(q, "current_index", None) if q is not None else None
    except Exception:  # noqa: BLE001
        idx = None
    if idx is not None:
        target = max(int(idx) - 1, 0)
        try:
            await mass.player_queues.play_index(player_id, target)
            _note_playing(player_id)
            _ma_j(
                f"previous {player_id} → index {target}",
                endpoint="player_queues/play_index",
                payload={"queue_id": player_id, "queue_item_index": target},
            )
            return True
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("MA play_index(%s, %s) failed: %s — fallback prev",
                           player_id, target, exc)
    try:
        await mass.players.cmd_previous_track(player_id)
        _note_playing(player_id)
        _ma_j(f"previous {player_id}", endpoint="players/cmd/previous",
              payload={"player_id": player_id})
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA previous(%s) failed: %s", player_id, exc)
        _ma_j(f"previous {player_id}", f"ошибка: {exc}")
        return False


def _repeat_mode_value(on: bool):
    """RepeatMode для set_repeat: вкл = повтор всей очереди (как LMS repeatOn).

    RepeatMode — StrEnum («off»/«one»/«all»); импорт внутри MA всегда удаётся,
    fallback на строку — для standalone-загрузки по файлу (тесты).
    """
    value = "all" if on else "off"
    try:
        from music_assistant_models.enums import RepeatMode

        return RepeatMode(value)
    except Exception:  # noqa: BLE001 — нет моделей MA (tests/standalone)
        return value


async def shuffle_set(mass: MusicAssistant, player_id: str, enabled: bool) -> bool:
    """Перемешивание очереди (кнопка-устройство «Рандом», stateForRun)."""
    try:
        await mass.player_queues.set_shuffle(player_id, bool(enabled))
        _ma_j(
            f"shuffle {player_id} = {bool(enabled)}",
            endpoint="player_queues/shuffle",
            payload={"queue_id": player_id, "shuffle_enabled": bool(enabled)},
        )
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA shuffle_set(%s, %s) failed: %s", player_id, enabled, exc)
        _ma_j(f"shuffle {player_id} = {bool(enabled)}", f"ошибка: {exc}")
        return False


async def repeat_set(mass: MusicAssistant, player_id: str, on: bool) -> bool:
    """Повтор очереди (кнопка-устройство «Повтор», stateForRun): all/off."""
    try:
        await mass.player_queues.set_repeat(player_id, _repeat_mode_value(on))
        _ma_j(
            f"repeat {player_id} = {on}",
            endpoint="player_queues/repeat",
            payload={"queue_id": player_id, "repeat_mode": str(_repeat_mode_value(on))},
        )
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA repeat_set(%s, %s) failed: %s", player_id, on, exc)
        _ma_j(f"repeat {player_id} = {on}", f"ошибка: {exc}")
        return False


def queue_flags(mass: MusicAssistant, player_id: str) -> dict[str, bool]:
    """Состояния кнопок «Повтор»/«Рандом» комнаты (для УДЯ /query).

    get_active_queue СИНХРОННЫЙ (controller.py: def get_active_queue);
    repeat_mode — RepeatMode StrEnum («off»/«one»/«all») → bool = не off.
    """
    try:
        queue = mass.player_queues.get_active_queue(player_id)
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug("get_active_queue(%s) failed: %s", player_id, exc)
        return {"repeat": False, "shuffle": False}
    repeat = str(getattr(queue, "repeat_mode", "off") or "off").rsplit(".", maxsplit=1)[-1]
    return {
        "repeat": repeat not in ("off", "unknown"),
        "shuffle": bool(getattr(queue, "shuffle_enabled", False)),
    }



async def play(mass: MusicAssistant, player_id: str) -> bool:
    """Играть (УДЯ: on_off on=true)."""
    try:
        await mass.players.cmd_play(player_id)
        _note_playing(player_id)
        _ma_j(f"play {player_id}", endpoint="players/cmd/play",
              payload={"player_id": player_id})
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA play(%s) failed: %s", player_id, exc)
        _ma_j(f"play {player_id}", f"ошибка: {exc}")
        return False


def queue_has_items(queue) -> bool:
    """Есть ли в очереди элементы — совместимо с моделями разных версий MA.

    Регрессия 2026-12-14 (прод .131, MA 2.x): PlayerQueue.items стал ЧИСЛОМ
    элементов (music_assistant_models/player_queue.py: items: int), а старый
    код делал list(queue.items) → TypeError «'int' object is not iterable» →
    «включи музыку» молча не работал при НЕпустой очереди (после паузы).
    Старые MA: items — список QueueItem. None/нет атрибута → пусто.
    """
    if queue is None:
        return False
    items = getattr(queue, "items", None)
    if items is None:
        return False
    if isinstance(items, int):
        return items > 0
    try:
        return len(list(items)) > 0
    except TypeError:  # noqa: BLE001 — неизвестный тип трактуем как «пусто»
        return False


async def play_or_first_favorite(
    mass: MusicAssistant, player_id: str,
    source: str = "favorite_radios", order_by: str = "sort_name",
) -> bool:
    """Включить (УДЯ on_off on=true, «включи музыку»): очередь комнаты
    НЕ пуста → cmd_play (продолжить очередь); очередь ПУСТАЯ → ПЕРВАЯ
    запись избранного (избранное радио или shortcuts — тот же источник,
    что каналы УДЯ 1–9). Владелец 2026-12-13: «плейлист пустой —
    включать первое из избранного»."""
    try:
        queue = mass.player_queues.get_active_queue(player_id)
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug("get_active_queue(%s) failed: %s", player_id, exc)
        queue = None
    if queue_has_items(queue):
        return await play(mass, player_id)
    items = await channel_list(mass, source=source, order_by=order_by, limit=1)
    if not items:
        LOGGER.warning(
            "play_or_first_favorite: избранное (%s) пусто — обычный play", source
        )
        return await play(mass, player_id)
    uri = getattr(items[0], "uri", "") or ""
    name = getattr(items[0], "name", uri)
    if not uri:
        LOGGER.warning("play_or_first_favorite: у «%s» нет uri", name)
        return False
    LOGGER.info(
        "queue пуста → первое из избранного [%s]: %s (%s)", source, name, uri
    )
    return await play_media(mass, player_id, uri)


# --- Universal Group Player: правила «включи/выключи музыку» (16.12.2026) ----


def _provider_id_of(pl) -> str:
    """provider_id инстанса-владельца плеера ('universal_group', 'airplay', …).

    Смотрим и атрибут плеера, и его провайдер-инстанс — состав атрибутов
    зависит от версии MA; всё отсутствует → ''.
    """
    prov = getattr(pl, "provider", None)
    return str(
        getattr(pl, "provider_id", "")
        or getattr(prov, "provider_id", "")
        or getattr(prov, "instance_id", "")
        or ""
    )


def _is_universal_group(pl) -> bool:
    """Плеер — универсальная группа (плагин Universal Group Player)."""
    return _provider_id_of(pl) == "universal_group"


def _group_members_of(pl) -> list[str]:
    """Члены группового плеера (group_members; не группа → [])."""
    try:
        return [str(m) for m in (getattr(pl, "group_members", None) or [])]
    except TypeError:  # noqa: BLE001 — group_members не итерируется
        return []


def _player_name(mass: MusicAssistant, player_id: str) -> str:
    """Имя плеера (для имени новой группы и логов); нет — player_id."""
    try:
        pl = mass.players.get_player(player_id)
        return str(getattr(pl, "name", "") or player_id)
    except Exception:  # noqa: BLE001 — standalone/тесты
        return player_id


def channel_target_player(mass: MusicAssistant, player_id: str) -> str:
    """Плеер, к которому применять переключение канала (владелец 22.12).

    Плеер играет (в т.ч. как член universal-группы) → он сам или его
    групповой плеер. Плеер не играет, но играет кто-то другой → первый
    найденный играющий: его universal-группа, если он в группе, иначе он
    сам (иначе MA не даёт запустить ту же радиостанцию вторым потоком —
    «already playing», кейс владельца 22.12 20:55: «Дальше» на Гостиной
    при канале на группе «Street + HomePod2»). Никто не играет → сам
    плеер (обычное включение канала).
    """
    if _is_effectively_playing(mass, player_id):
        grp = find_universal_group_with(mass, player_id)
        return str(grp.player_id) if grp is not None else player_id
    for pl in mass.players.all_players():
        pid = str(pl.player_id)
        if pid == player_id or not getattr(pl, "available", True):
            continue
        if not _is_effectively_playing(mass, pid):
            continue
        grp = find_universal_group_with(mass, pid)
        if grp is not None:
            return str(grp.player_id)
        return pid
    return player_id


def find_universal_group_with(mass: MusicAssistant, member_pid: str):
    """Universal-группа, в которой состоит member_pid (или он сам — группа).

    universal_group-плеер, чьи group_members содержат member_pid, либо сам
    member_pid является universal_group-плеером. Не нашли → None.
    """
    try:
        players = list(mass.players.all_players())
    except Exception:  # noqa: BLE001 — standalone/тесты
        return None
    for pl in players:
        if not getattr(pl, "available", True) or not _is_universal_group(pl):
            continue
        pid = str(pl.player_id)
        if pid == member_pid or member_pid in _group_members_of(pl):
            return pl
    return None


def universal_group_playing_for(mass: MusicAssistant, player_id: str) -> bool:
    """Член ли плеер universal-группы, которая СЕЙЧАС играет.

    Для УДЯ on=true: член группы играет поток группы, а его СОБСТВЕННЫЙ
    плеер/очередь может быть idle (особенно UPnP/DLNA, кейс владельца
    16.12 — Веранда в группе «Гостиная + Душ + Веранда» показывала
    «выключено»).
    """
    grp = find_universal_group_with(mass, player_id)
    if grp is None or str(grp.player_id) == player_id:
        return False
    return _is_effectively_playing(mass, str(grp.player_id))


try:  # ключ статичного состава universal-групп в конфиге плеера
    from music_assistant.constants import (  # noqa: PLC0415
        CONF_GROUP_MEMBERS as _CONF_GROUP_MEMBERS,
    )
except Exception:  # noqa: BLE001 — standalone-загрузка вне MA (тесты)
    _CONF_GROUP_MEMBERS = "group_members"


async def _persist_group_members(mass: MusicAssistant, grp_pid: str) -> None:
    """Синхронизировать СТАТИЧНЫЙ состав universal-группы с текущим живым.

    Плагин при idle группы (idle-grace ~10 c) «откатывает» членов к
    статичной конфигурации CONF_GROUP_MEMBERS: изменения только через
    set_members теряются (кейс владельца 16.12 — выключенный в УДЯ Душ
    «вернулся» в группу, динамически добавленная Веранда исчезла).
    Вызывать ПОСЛЕ set_members — пишем актуальный живой состав.
    """
    try:
        grp = mass.players.get_player(grp_pid)
        members = _group_members_of(grp)
        await mass.config.save_player_config(grp_pid, {_CONF_GROUP_MEMBERS: members})
        LOGGER.info(
            "persist group_members «%s»: %s", getattr(grp, "name", grp_pid), members
        )
    except Exception as exc:  # noqa: BLE001 — конфиг не ломает сессию
        LOGGER.warning("persist group_members(%s) failed: %s", grp_pid, exc)


async def _tasker_group_refresh_ping(
    mass: MusicAssistant, provider, player_id: str, ctx=None
) -> None:
    """Полный refresh-пинг Tasker (:1821) после подключения плеера к группе:
    в теле тот же JSON, что get_refresh_json (кейс владельца 27.12 — Tasker
    обновляет виджеты прямо из тела пинга). Ленивый импорт phrases (circular:
    phrases импортирует ma_api); ctx=None — пинг невозможен, молча."""
    if ctx is None:
        return
    try:
        from .phrases import _tasker_ping_after_grouping  # лениво (circular)
        await _tasker_ping_after_grouping(ctx, player_id)
    except Exception as exc:  # noqa: BLE001 — Tasker может быть выключен
        LOGGER.debug("tasker group refresh ping failed: %s", exc)


async def music_on(
    mass: MusicAssistant, player_id: str,
    source: str = "favorite_radios", order_by: str = "sort_name",
    provider=None, ctx=None,
) -> bool:
    """«включи музыку» v3 — Universal Group Player (спецификация 16.12.2026).

    1) другой плеер G уже играет (протокол неважен: airplay, dlna…) → H
       подключается К ИГРАЮЩИМ: universal-группа с G существует — H добавляется
       в члены (set_members), иначе создаётся новая группа (create_group_player
       provider=universal_group, members=[G, H], dynamic=True); G продолжает
       играть. UGP не установлен/ошибка → прежний перенос очереди (transfer);
    2) нет играющих, очередь H пуста → ПЕРВОЕ из избранного (источник
       каналов — настройка, см. play_or_first_favorite);
    3) нет играющих, очередь H не пуста → просто play (продолжить очередь).
    Время-громкость применяет вызывающий (do_command/_room_command) как раньше.
    """
    try:
        g_pid = None
        for pl in mass.players.all_players():
            pid = str(pl.player_id)
            if pid == player_id or not getattr(pl, "available", True):
                continue
            if _is_effectively_playing(mass, pid):
                g_pid = pid
                break
        if g_pid:
            grp = find_universal_group_with(mass, g_pid)
            try:
                if grp is not None:
                    grp_pid = str(grp.player_id)
                    if (
                        player_id not in _group_members_of(grp)
                        and player_id != grp_pid
                    ):
                        # Контроллерный API (cmd_set_members на групповой плеер):
                        # объект из all_players — generic Player без методов
                        # провайдера, прямой grp.set_members падает
                        # (кейс 21.12: 'Player' object has no attribute
                        # 'set_members' → фолбэк вместо подключения к группе)
                        await mass.players.cmd_set_members(
                            grp_pid, player_ids_to_add=[player_id]
                        )
                        _ma_j(
                            f"set_members +{player_id} → группа {grp_pid}",
                            endpoint="players/cmd/set_members",
                            payload={"player_id": grp_pid, "player_ids_to_add": [player_id]},
                        )
                        # статичный состав тоже дополняем: плагин на idle
                        # откатывает членов к статике — иначе подключённый
                        # плеер выпадет из группы через ~10 c
                        await _persist_group_members(mass, grp_pid)
                        # v1.0.6: Tasker-виджеты рефрешат (новый плеер в группе)
                        await _tasker_group_refresh_ping(
                            mass, provider, player_id, ctx=ctx
                        )
                    if not _is_effectively_playing(mass, grp_pid):
                        # группа не играет (G играл СВОИМ плеером) → переносим
                        # текущую очередь G НА ГРУППУ: группа стартует и играет
                        # у всех членов (set_members подключает только к идущей
                        # сессии, кейс владельца 16.12 — Душ молчал)
                        await mass.player_queues.transfer_queue(g_pid, grp_pid, None)
                        _ma_j(
                            f"transfer_queue {g_pid} → {grp_pid} (очередь на группу)",
                            endpoint="player_queues/transfer_queue",
                            payload={"source_queue_id": g_pid, "target_queue_id": grp_pid},
                        )
                    LOGGER.info(
                        "music_on: %s подключён к universal-группе «%s» (играет %s)",
                        player_id, getattr(grp, "name", ""), g_pid,
                    )
                else:
                    # имя группы: group + 4 случайные цифры (владелец 22.12 —
                    # вместо перечисления комнат «A + B», громоздкого в UI)
                    name = f"group{random.randint(1000, 9999)}"
                    grp = await mass.players.create_group_player(
                        "universal_group", name, [g_pid, player_id], dynamic=True
                    )
                    grp_pid = str(getattr(grp, "player_id", "") or "")
                    if provider is not None and grp_pid:
                        bridge_group_register(mass, provider, grp_pid)
                    if not grp_pid:
                        grp = find_universal_group_with(mass, g_pid)
                        grp_pid = str(getattr(grp, "player_id", "") or "")
                    _ma_j(
                        f"create_group «{name}» [{g_pid}, {player_id}]",
                        endpoint="players/create_group_player",
                        payload={
                            "name": name,
                            "player_ids": [g_pid, player_id],
                            "provider": "universal_group",
                            "dynamic": True,
                        },
                    )
                    # новая группа без сессии → перенос очереди G на группу
                    if grp_pid:
                        await mass.player_queues.transfer_queue(g_pid, grp_pid, None)
                        _ma_j(
                            f"transfer_queue {g_pid} → {grp_pid} (очередь на группу)",
                            endpoint="player_queues/transfer_queue",
                            payload={"source_queue_id": g_pid, "target_queue_id": grp_pid},
                        )
                    LOGGER.info(
                        "music_on: universal-группа «%s» создана ([%s, %s]) — "
                        "очередь %s перенесена на группу",
                        name, g_pid, player_id, g_pid,
                    )
                if grp_pid:
                    # v1.0.6: Tasker-виджеты рефрешат (создана новая группа)
                    await _tasker_group_refresh_ping(
                        mass, provider, player_id, ctx=ctx
                    )
                    # fake power: idle-grace плагина не распустит группу на
                    # паузах перезапуска потока (смена канала/трека)
                    await _group_power_on(mass, grp_pid)
                _note_playing(player_id)
                return True
            except Exception as exc:  # noqa: BLE001 — фолбэк без переноса
                LOGGER.warning(
                    "music_on: universal_group не сработал (%s) — автономное "
                    "включение %s, группа не затрагивается",
                    exc, player_id,
                )
                # прежний фолбэк transfer_queue(G → H) убивал играющую группу:
                # подключение НЕРАБОТАЮЩЕГО плеера (кейс 16.12 12:10 — Улица
                # с broken AirPlay) переносило очередь всей группы на него и
                # группа разваливалась. Теперь очередь группы не трогаем.
                return await play_or_first_favorite(
                    mass, player_id, source=source, order_by=order_by
                )
        # нет играющих: своя очередь (play) или первое из избранного
        return await play_or_first_favorite(
            mass, player_id, source=source, order_by=order_by
        )
    except Exception as exc:  # noqa: BLE001 — включение не должно падать
        LOGGER.warning("music_on(%s) failed: %s", player_id, exc)
        return False


async def music_off(mass: MusicAssistant, player_id: str, provider=None) -> bool:
    """«выключи музыку» v2 — Universal Group Player (спецификация 16.12.2026).

    H сначала выходит из группы (остальные продолжают играть): universal-группа
    — set_members(remove); если в группе останется меньше двух членов, группа
    удаляется (remove_group_player); синхрогруппа (airplay и т.п.) —
    cmd_ungroup. Затем stop(H).
    """
    try:
        grp = find_universal_group_with(mass, player_id)
        if grp is not None and str(grp.player_id) != player_id:
            grp_pid = str(grp.player_id)
            rest = [m for m in _group_members_of(grp) if m != player_id]
            try:
                if len(rest) >= 2:
                    # Контроллерный API — см. коммент в music_on (кейс 21.12):
                    # прямой grp.set_members недоступен на generic-объекте.
                    await mass.players.cmd_set_members(
                        grp_pid, player_ids_to_remove=[player_id]
                    )
                    _ma_j(
                        f"set_members -{player_id} из группы {grp_pid}",
                        endpoint="players/cmd/set_members",
                        payload={"player_id": grp_pid, "player_ids_to_remove": [player_id]},
                    )
                    # статичный состав тоже уменьшаем: плагин на idle откатывает
                    # членов к статике — иначе выключенный плеер «вернётся» в
                    # группу (кейс владельца 16.12)
                    await _persist_group_members(mass, grp_pid)
                    # уход члена обрывает общий UGP-поток, а teardown членов
                    # асинхронный (1.4–5.5 с) и PLAY-команды игнорируются
                    # застрявшим «playing» («Ignore PLAY … already playing»,
                    # кейсы 11:26 и 11:47). Надёжный способ пересобрать сессию —
                    # queue-level play_media текущего элемента группы: тот же
                    # путь, что переключение канала на группе (работает всегда),
                    # он отменяет grace, пересобирает членов и пересоздаёт поток.
                    await asyncio.sleep(2)
                    cur_uri = ""
                    try:
                        _q = mass.player_queues.get_active_queue(grp_pid)
                        _cur = getattr(_q, "current_item", None) if _q else None
                        cur_uri = str(getattr(_cur, "uri", "") or "")
                    except Exception:  # noqa: BLE001 — нет очереди → нечего resume
                        cur_uri = ""
                    if cur_uri:
                        await _group_power_on(mass, grp_pid)
                        try:
                            try:
                                from music_assistant_models.enums import (  # noqa: PLC0415
                                    QueueOption,
                                )

                                option = QueueOption.PLAY
                            except ImportError:  # standalone (тесты)
                                option = "play"
                            await mass.player_queues.play_media(
                                grp_pid, cur_uri, option
                            )
                            _ma_j(
                                f"play_media {grp_pid} ← {cur_uri} (resume группы)",
                                endpoint="player_queues/play_media",
                                payload={"queue_id": grp_pid, "uri": cur_uri, "enqueue_mode": "play"},
                            )
                            LOGGER.info(
                                "music_off: сессия группы «%s» пересобрана "
                                "(перезапуск %s) для %s",
                                getattr(grp, "name", grp_pid), cur_uri, rest,
                            )
                        except Exception as exc:  # noqa: BLE001 — resume не критичен
                            LOGGER.warning(
                                "music_off: resume группы %s не удался: %s", grp_pid, exc
                            )
                    LOGGER.info(
                        "music_off: %s исключён из universal-группы «%s» (остались %s)",
                        player_id, getattr(grp, "name", ""), rest,
                    )
                else:
                    # остался один член: вернуть ему очередь группы (продолжит
                    # играть СВОИМ плеером — удаление группы иначе заглушило бы
                    # его) и удалить группу.
                    # v1.0.6 (28.12): перенос ВСЕГДА, когда в очереди группы
                    # есть контент: MA сообщает состояние universal-группы
                    # нестабильно — _is_effectively_playing вернул False для
                    # ИГРАЮЩЕЙ группы (кейсы 22:14 и 06:54: transfer был
                    # пропущен → HomePod1 замолкал при dissolve). Автозапуск
                    # переноса — по фактическому режиму группы: играла →
                    # play, была на паузе → очередь уходит на паузе (плеер
                    # не стартует без команды владельца).
                    grp_mode = ""
                    try:
                        grp_mode = player_state(mass, grp_pid).get("playback") or ""
                    except Exception:  # noqa: BLE001 — нет состояния → не играем
                        pass
                    auto_play = "play" if grp_mode == "playing" else None
                    try:
                        # v1.0.6 (29.12): ПОРЯДОК — сначала СТОП группы: MA
                        # отказывает в transfer_queue, пока источник играет
                        # («DI is already playing on group…» — провайдер DI.FM
                        # держит один поток, кейс 28.12 22:37); после стопа
                        # источника перенос проходит и член продолжает играть.
                        await mass.players.cmd_stop(grp_pid)
                        await mass.player_queues.transfer_queue(
                            grp_pid, rest[0], auto_play
                        )
                        _ma_j(
                            f"transfer_queue {grp_pid} → {rest[0]} "
                            f"(очередь группы последнему, автозапуск={auto_play})",
                            endpoint="player_queues/transfer_queue",
                            payload={"source_queue_id": grp_pid, "target_queue_id": rest[0]},
                        )
                    except Exception as exc:  # noqa: BLE001 — не блокируем выход
                        LOGGER.warning(
                            "music_off: перенос очереди группы на %s не удался: %s",
                            rest[0], exc,
                        )
                    await mass.players.remove_group_player(grp_pid)
                    _ma_j(
                        f"remove_group {grp_pid} (после выхода {player_id})",
                        endpoint="players/remove_group_player",
                        payload={"player_id": grp_pid},
                    )
                    LOGGER.info(
                        "music_off: universal-группа «%s» удалена (после выхода %s)",
                        getattr(grp, "name", ""), player_id,
                    )
            except Exception as exc:  # noqa: BLE001 — деградация до стопа
                LOGGER.warning(
                    "music_off: выход из universal-группы не удался (%s)", exc
                )
        else:
            # не universal-группа: синхрогруппа — выходим (остальные играют);
            # не в группе cmd_ungroup безвреден
            await ungroup(mass, player_id)
        return await stop(mass, player_id)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("music_off(%s) failed: %s", player_id, exc)
        return False


async def switch_here(mass, ctx, target_room: str) -> str:
    """«Переключи сюда»/«переключи музыку в X» v3 (спецификация 2026-12-14):
    ПРОСТО transfer_queue(играющий источник → цель, auto_play=None) —
    MA сам решает: источник играл → продолжить на цели. Время-громкость
    цели применяется перед переносом (окно из настроек). Нет играющего
    источника → «сейчас ничего не играет — переключать нечего».
    target_room — комната ИЛИ имя плеера (колонки).
    """
    target_pid = ctx.resolve_player_id(target_room) if target_room else None
    if not target_pid:
        # Y может быть именем плеера (колонки) или неточной комнатой —
        # матчинг как в избранном: транслит + без пунктуации + фаззи
        wanted = (target_room or "").strip()
        if wanted:
            for room in ctx.rooms:
                if _fav_match(wanted, room):
                    target_pid = ctx.rooms[room]
                    break
        if not target_pid:
            # имена ПЛЕЕРОВ: порог мягче (0.7) — транслит «стрит»->strit vs
            # Street = 0.727; для комнат/избранного остаётся строгий 0.8
            for pl in mass.players.all_players():
                if getattr(pl, "available", True) and _fav_match(wanted, pl.name or "", cutoff=0.7):
                    target_pid = pl.player_id
                    break
    if not target_pid:
        # формулировка с «нет такой…» — скрипт станции её ОЗВУЧИВАЕТ
        # (hook_switch_room: case «нет такой*»)
        return f"нет такой комнаты или плеера: {wanted}"
    # «Переключи сюда» при цели, играющей ВНУТРИ группы (MA 2.11 group player
    # с group_members или синхрогруппа через synced_to): группу разбираем —
    # все члены выходят к своим очередям, цель продолжает играть.
    # Владелец 19.12: Спальня+Улица вместе — «сюда» на Спальню оставляло
    # пару играть вместе, а надо: группу разобрать, Спальня играет.
    target_pid_s = str(target_pid) if target_pid else ""
    target_pl = mass.players.get_player(target_pid) if target_pid else None
    parent_pid = ""
    parent_members: list[str] = []
    t_synced = str(getattr(target_pl, "synced_to", "") or "") if target_pl else ""
    for pl in mass.players.all_players():
        gm = [str(x) for x in (getattr(pl, "group_members", None) or [])]
        if target_pid_s and target_pid_s in gm:
            parent_pid = str(pl.player_id)
            parent_members = gm
            break
    t_has_followers = any(
        str(pl.player_id) != target_pid
        and str(getattr(pl, "synced_to", "") or "") == target_pid
        for pl in mass.players.all_players()
    )
    if target_pl and (parent_members or t_synced or t_has_followers) and _is_effectively_playing(
        mass, target_pid
    ):
        left: list[str] = []
        # MA 2.11 universal-группа: исключение остальных через cmd_set_members
        # ГРУППОВОГО плеера — гранулярно и БЕЗ завершения сессии группы
        # (cmd_ungroup по члену возобновлял его старую очередь и группу
        # не разбирал — кейс 21.12 11:33: все трое продолжали играть)
        others = [m for m in parent_members if m != target_pid_s]
        removed_via_set = False
        if parent_pid and others:
            try:
                await mass.players.cmd_set_members(
                    parent_pid, player_ids_to_remove=others
                )
                _ma_j(
                    f"set_members -{others} из группы {parent_pid}",
                    endpoint="players/cmd/set_members",
                    payload={"player_id": parent_pid, "player_ids_to_remove": others},
                )
                left.extend(others)
                removed_via_set = True
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning(
                    "switch_here: cmd_set_members(%s, remove=%s) failed: %s",
                    parent_pid, others, exc,
                )
        if not removed_via_set:
            for member in others:
                if await ungroup(mass, member):
                    left.append(member)
        else:
            bridge_group_unregister(mass, getattr(ctx, "provider", None), parent_pid)
        # синхрогруппа через synced_to: участники и лидер
        for pl in mass.players.all_players():
            pid2 = str(pl.player_id)
            if pid2 == target_pid or not getattr(pl, "available", True):
                continue
            s2 = str(getattr(pl, "synced_to", "") or "")
            # пустые s2/t_synced не матчатся (иначе под разбор попадают все
            # плееры без synced_to — кейс 18.12: дубль ungroup grp1/ph2)
            hit = (t_synced and (pid2 == t_synced or s2 == t_synced)) or s2 == target_pid
            if hit:
                if await ungroup(mass, pid2):
                    left.append(pid2)
        # ВАЖНО (кейсы 21.12 10:45 и 11:33): вышедшие из universal-группы
        # члены возобновляют СВОИ очереди и продолжают играть; стоп во время
        # async-teardown члена игнорируется — останавливаем ДВАЖДЫ: через 2 с
        # и ещё через 1,5 с
        if left:
            await asyncio.sleep(2)
            for m in left:
                if player_state(mass, m).get("playback") == "playing":
                    await stop(mass, m)
            await asyncio.sleep(1.5)
            for m in left:
                if player_state(mass, m).get("playback") == "playing":
                    await stop(mass, m)
        # финальная чистка (владелец 21.12): если после выхода остальных
        # в группе осталась только ЦЕЛЬ — вернуть ей очередь группы
        # (transfer) и удалить группу: итог — цель играет СВОИМ плеером,
        # группа исчезает из MA
        if removed_via_set and parent_pid:
            parent_pl = mass.players.get_player(parent_pid)
            remaining = [
                m for m in (_group_members_of(parent_pl) if parent_pl else [])
                if m != target_pid_s
            ]
            if parent_pl is not None and not remaining:
                grp_playing = _is_effectively_playing(mass, parent_pid)
                if grp_playing:
                    try:
                        await mass.player_queues.transfer_queue(
                            parent_pid, target_pid, None
                        )
                        grp_playing = False
                    except Exception as exc:  # noqa: BLE001
                        LOGGER.warning(
                            "switch_here: перенос очереди группы «%s» на %s "
                            "не удался: %s — группу оставляю",
                            parent_pid, target_pid, exc,
                        )
                if not grp_playing:
                    try:
                        await mass.players.remove_group_player(parent_pid)
                        LOGGER.info(
                            "switch_here: universal-группа «%s» разобрана "
                            "(очередь играет на %s)",
                            str(getattr(parent_pl, "name", "") or parent_pid),
                            target_pid,
                        )
                    except Exception as exc:  # noqa: BLE001
                        LOGGER.warning(
                            "switch_here: удаление группы %s не удалось: %s",
                            parent_pid, exc,
                        )
        # ЦЕЛЬ не выгоняем: ungroup статического члена ЗАВЕРШАЕТ сессию группы
        # (docs cmd_ungroup) — музыка на цели оборвалась бы, а группа осталась
        # (кейс 21.12 утро: «переключи сюда» в Гостиную выгонял саму Гостиную).
        # Группа сужается до цели и продолжает играть очередь на ней.
        # цель продолжает играть свою очередь
        if player_state(mass, target_pid).get("playback") != "playing":
            try:
                await play(mass, target_pid)
            except Exception:  # noqa: BLE001
                pass
        if left:
            return f"MA: группу разобрал — {target_room or 'цель'} играет свою очередь (вышли: {', '.join(left)})"
        return f"MA: {target_room or 'цель'} уже играет отдельно"
    src_room = src_pid = None
    src_stopped: tuple[str, str] | None = None
    # источник ищется по ВСЕМ доступным плеерам, а не только по комнатам:
    # Smart TV Pro без привязки к комнате (кейс владельца 15.12) выпадал
    # из скана. UPnP/WiiM застревают в idle+idle — при наличии current_item
    # в очереди такой плеер тоже источник (аудио реально идёт).
    parts = []
    seen_names: set[str] = set()
    for pl in mass.players.all_players():
        pid = str(pl.player_id)
        pname = str(getattr(pl, "name", "") or pid)
        if pid == target_pid:
            parts.append(f"{pname}={pid}:target")
            continue
        if not getattr(pl, "available", True):
            parts.append(f"{pname}={pid}:unavailable")
            continue
        name_key = pname.strip().lower()
        if name_key in seen_names:
            continue  # дубль того же устройства (основной + протокол spb_)
        seen_names.add(name_key)
        st = player_state(mass, pid)
        eff = _is_effectively_playing(mass, pid)
        has_cur = False
        try:
            _q = mass.player_queues.get_active_queue(pid)
            has_cur = _q is not None and getattr(_q, "current_item", None) is not None
        except Exception:  # noqa: BLE001
            pass
        parts.append(
            f"{pname}={pid}:{'PLAYING*' if eff else st.get('playback', 'idle')}"
            f"{'+q' if has_cur and not eff else ''}"
        )
        if eff and src_pid is None:
            src_room, src_pid = pname, pid
        elif has_cur and src_stopped is None:
            src_stopped = (pname, pid)
    # очередь universal-группы живёт на ГРУППОВОМ плеере: если выбранный
    # источник — член играющей universal-группы, источником становится сам
    # групповой плеер (кейс 21.12: transfer от члена — «Queue … has no items
    # to transfer», очередь группы не переезжала, музыка не переключалась)
    if src_pid is not None:
        src_grp = find_universal_group_with(mass, src_pid)
        if src_grp is not None:
            src_grp_pid = str(src_grp.player_id)
            if src_grp_pid != src_pid and _is_effectively_playing(mass, src_grp_pid):
                src_room = str(getattr(src_grp, "name", "") or src_room)
                src_pid = src_grp_pid
    LOGGER.info(
        "switch_here scan: target=%r -> %s; players: %s",
        target_room,
        target_pid,
        "; ".join(parts),
    )
    if src_pid is None and src_stopped is not None:
        # состояние застряло, но очередь с музыкой есть — переносим её и
        # ЗАПУСКАЕМ цель (источник не отчитался playing, MA сам не стартует)
        src_room, src_pid = src_stopped
    if src_pid is None:
        return "MA: сейчас ничего не играет — переключать нечего"
    was_playing = src_stopped is None
    # члены universal-группы источника (кроме цели): после переноса очереди
    # исключить их из группы и остановить (спецификация владельца 21.12 —
    # «все остальные исключены из группы и остановлены»)
    uni_members: list[str] = []
    src_grp = find_universal_group_with(mass, src_pid)
    if src_grp is not None:
        uni_members = [m for m in _group_members_of(src_grp) if m != target_pid]
    await timevol_mod.apply_for_player(ctx, target_pid)
    src_pl = mass.players.get_player(src_pid)
    head = str(getattr(src_pl, "synced_to", "") or "") or src_pid
    transferred = False
    try:
        await mass.player_queues.transfer_queue(src_pid, target_pid, None)
        _ma_j(
            f"transfer_queue {src_pid} → {target_pid} (переключи сюда)",
            endpoint="player_queues/transfer_queue",
            payload={"source_queue_id": src_pid, "target_queue_id": target_pid},
        )
        transferred = True
    except Exception as exc:
        # НАТИВНЫЙ источник (вне очередей MA: УДЯ-канал Улицы и т.п.) —
        # переносить нечего («Queue … has no items to transfer»). По спеке
        # владельца 19.12: разобрать группу — все участники, кроме цели,
        # выходят (источник продолжает своё), цель играет свою очередь.
        LOGGER.info(
            "switch_here: transfer %s->%s не удался (%s) — разбираю группу",
            src_pid, target_pid, exc,
        )
        native_left: list[str] = []
        for pl in mass.players.all_players():
            pid2 = str(pl.player_id)
            if pid2 == target_pid or not getattr(pl, "available", True):
                continue
            synced = str(getattr(pl, "synced_to", "") or "")
            if pid2 == head or synced == head or synced == src_pid or pid2 == src_pid:
                if await ungroup(mass, pid2):
                    native_left.append(pid2)
        # вышедшие члены universal-группы возобновляют свои очереди —
        # останавливаем их (см. коммент выше, кейс 21.12 10:45)
        if native_left:
            await asyncio.sleep(1)
            for m in native_left:
                if player_state(mass, m).get("playback") == "playing":
                    await stop(mass, m)
    else:
        if not was_playing:
            try:
                await play(mass, target_pid)
            except Exception:  # noqa: BLE001 — цель может уже играть
                pass
        # бывшие члены группы: исключить и остановить играющих
        for m in uni_members:
            await ungroup(mass, m)
            if player_state(mass, m).get("playback") == "playing":
                await stop(mass, m)
        # опустевшая universal-группа: все члены вышли (очередь уже перенесена
        # на цель) → удалить, чтобы в MA не копились неактивные группы
        # (просьба владельца 21.12)
        if src_grp is not None:
            src_grp_pid = str(src_grp.player_id)
            if not _group_members_of(src_grp) and not _is_effectively_playing(
                mass, src_grp_pid
            ):
                try:
                    await mass.players.remove_group_player(src_grp_pid)
                    LOGGER.info(
                        "switch_here: опустевшая universal-группа «%s» разобрана",
                        getattr(src_grp, "name", src_grp_pid),
                    )
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning(
                        "switch_here: разбор пустой группы %s не удался: %s",
                        src_grp_pid, exc,
                    )
    if not transferred:
        # цель — участник той же группы? вывести её тоже (вернётся к своей
        # очереди) и продолжить играть
        target_pl = mass.players.get_player(target_pid)
        if target_pl and str(getattr(target_pl, "synced_to", "") or ""):
            await ungroup(mass, target_pid)
        if player_state(mass, target_pid).get("playback") != "playing":
            try:
                await play(mass, target_pid)
            except Exception:  # noqa: BLE001
                pass
        text = f"MA: группу разобрал — {target_room or 'цель'} играет свою очередь"
    else:
        text = f"MA: перенёс воспроизведение из «{src_room}» в «{target_room}»"
    # журнал «История запросов» в формате владельца (15.12)
    try:
        try:
            from . import requests_log as _rlog
        except ImportError:  # standalone-загрузка по файлу
            import requests_log as _rlog  # type: ignore[no-redef]
        _rlog.log_request(
            f"[{src_room}] transfer_queue({src_pid}, {target_pid}, auto_play=None)"
        )
        _rlog.log_result(text)
    except Exception:  # noqa: BLE001 — журнал не ломает переключение
        pass
    return text


async def pause(mass: MusicAssistant, player_id: str) -> bool:
    """Пауза (УДЯ: on_off on=false)."""
    try:
        await mass.players.cmd_pause(player_id)
        _note_playing(player_id)  # играл до паузы — недавняя активность
        _ma_j(f"pause {player_id}", endpoint="players/cmd/pause",
              payload={"player_id": player_id})
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA pause(%s) failed: %s", player_id, exc)
        _ma_j(f"pause {player_id}", f"ошибка: {exc}")
        return False


def _radios_controller(mass: MusicAssistant):
    """Контроллер радио: MA 2.x (get_controller(MediaType.RADIO)) или legacy .radios."""
    music = getattr(mass, "music", None)
    if music is None:
        return None
    radios = getattr(music, "radios", None)
    if radios is not None:
        return radios
    try:
        from music_assistant_models.enums import MediaType  # noqa: PLC0415

        return music.get_controller(MediaType.RADIO)
    except Exception:  # noqa: BLE001 — standalone/тесты
        return None


async def radio_favorites(mass: MusicAssistant, limit: int = 9, order_by: str = "sort_name") -> list:
    """Избранные радио MA (Discover → Favorite Radio station) в заданном порядке.

    ma_client работает в двух режимах, и «mass» в них разные:
    - standalone: MusicAssistantClient → mass.music.radios.library_items;
    - интегрированный (внутри сервера MA): серверный MusicAssistant, у его
      MusicController НЕТ атрибута .radios (регрессия 10.12: «'MusicController'
      object has no attribute 'radios'») → серверный эквивалент:
      mass.music.get_controller(MediaType.RADIO).library_items.
    order_by — ключ SORT_KEYS сервера MA («sort_name» — по алфавиту,
    «timestamp_added_desc» — «недавно добавленные», как сортировка по умолчанию
    на странице Radio в UI MA; UI передаёт её сам, ma_client — явно).
    """
    try:
        music = getattr(mass, "music", None)
        radios = getattr(music, "radios", None)
        if radios is not None:
            items = await radios.library_items(favorite=True, order_by=order_by)
        elif music is not None:
            from music_assistant_models.enums import MediaType  # noqa: PLC0415

            items = await music.get_controller(MediaType.RADIO).library_items(
                favorite=True, order_by=order_by
            )
        else:
            LOGGER.warning("MA radio_favorites: у mass нет .music")
            return []
        return list(items or [])[:limit]
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA radio_favorites failed: %s", exc)
        return []


# Тогл «Чистить очередь перед включением» (глобальный, дефолт ВКЛ; страница
# «Настройки» :8888 → POST /clear_queue). Синхронизируется из phrases (start
# + сохранение тогла): RAW-ключ CONF_CLEAR_QUEUE провайдера.
CLEAR_QUEUE_ENABLED = True


def clear_queue_before(mass: MusicAssistant, player_id: str) -> None:
    """Очистить очередь плеера, если тогл включён (владелец 15.12).

    QueueController.clear в MA 2.10.16 — СИНХРОННЫЙ метод (не await).
    «Включи музыку» с непустой очередью сюда НЕ попадает (там cmd_play) —
    очередь при простом включении сохраняется по спецификации.
    """
    if not CLEAR_QUEUE_ENABLED:
        return
    try:
        mass.player_queues.clear(player_id)
        _ma_j(f"clear_queue {player_id}", endpoint="player_queues/clear",
              payload={"queue_id": player_id})
    except Exception as exc:  # noqa: BLE001 — чистка не должна ронять включение
        LOGGER.warning("MA clear queue(%s) failed: %s", player_id, exc)


async def _group_power_on(mass: MusicAssistant, grp_pid: str) -> None:
    """Включить fake power у universal-группы.

    Плагин UGP пропускает idle-grace релиз при powered=True: без этого
    любая пауза перезапуска потока (смена канала = PLAYING→IDLE на ~5–9 c
    AirPlay-старта) заставляет таймер ~10 c «распустить» группу
    (кейсы владельца 16.12 10:49 и 10:54 — группа развалилась при
    переключении канала). Лучше всего-effort: power не критичен.
    """
    try:
        await mass.players.cmd_power(grp_pid, True)
        _ma_j(
            f"power {grp_pid} = True",
            endpoint="players/cmd/power",
            payload={"player_id": grp_pid, "powered": True},
        )
    except Exception as exc:  # noqa: BLE001 — power не критичен для сессии
        LOGGER.debug("group power(%s, True) failed: %s", grp_pid, exc)


async def play_media(mass: MusicAssistant, player_id: str, uri: str | list[str]) -> bool:
    """Играть медиа по uri на плеере (queue_id плеера == player_id).

    uri может быть списком — player_queues/play_media принимает массив:
    очередь заменяется целиком, воспроизведение стартует с первого
    (используется «спотифай <артист>» → все топ-треки, как в java-версии).
    Перед включением НОВОЙ музыки очередь очищается, если включён тогл
    «Чистить очередь перед включением» (глобальный, дефолт ВКЛ).

    Если плеер — член ИГРАЮЩЕЙ universal-группы, медиа включается на
    ГРУППОВОМ плеере: канал/артист/радио услышат все члены группы
    (кейс владельца 16.12 — «канал 2» включился только на Гостиной).
    У группы очередь НЕ чистится (clear стопит сессию → idle-grace
    распускает группу) и включается fake power (см. _group_power_on).
    """
    try:
        try:
            from music_assistant_models.enums import QueueOption  # noqa: PLC0415

            option = QueueOption.PLAY
        except ImportError:  # standalone-загрузка вне MA (тесты)
            option = "play"
        target = player_id
        if universal_group_playing_for(mass, player_id):
            grp = find_universal_group_with(mass, player_id)
            if grp is not None:
                target = str(grp.player_id)
                LOGGER.info(
                    "play_media: %s член играющей universal-группы — играю на группе %s",
                    player_id, target,
                )
        if target != player_id:
            await _group_power_on(mass, target)
        else:
            clear_queue_before(mass, target)
        await mass.player_queues.play_media(target, uri, option)
        _note_playing(target)
        _ma_j(
            f"play_media {target} ← {uri}",
            endpoint="player_queues/play_media",
            payload={"queue_id": target, "uri": uri, "enqueue_mode": "play"},
        )
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA play_media(%s, %s) failed: %s", player_id, uri, exc)
        _ma_j(f"play_media {target} ← {uri}", f"ошибка: {exc}")
        return False


PREF_SIDEBAR_SHORTCUTS = "sidebar.shortcuts"  # ключ в preferences auth-пользователя MA


async def sidebar_shortcuts(mass: MusicAssistant, limit: int = 9) -> list:
    """Закладки пользователя MA (UI: Home → Shortcuts), в порядке как в UI.

    Сервер MA хранит их в preferences auth-пользователей (список URI вида
    «library://radio/<item_id>», auth-контроллер: PREF_SIDEBAR_SHORTCUTS).
    Брётся первый пользователь с непустым списком (admin проверяется первым —
    закладки обычно у владельца). Каждый URI разрешается через
    mass.music.get_item_by_uri → медиа-объект (name + игропригодный uri);
    несерсолвившийся URI оставляет «дыру» (None), чтобы не сдвигать номера
    остальных каналов.
    """
    try:
        auth = getattr(getattr(mass, "webserver", None), "auth", None)
        if auth is None or not hasattr(auth, "list_users"):
            LOGGER.warning("MA shortcuts: у mass нет webserver.auth.list_users")
            return []
        users = list(await auth.list_users())
        users.sort(
            key=lambda u: str(getattr(getattr(u, "role", ""), "value", u.role)) != "admin"
        )
        uris: list = []
        for user in users:
            prefs = getattr(user, "preferences", None) or {}
            uris = list(prefs.get(PREF_SIDEBAR_SHORTCUTS) or [])
            if uris:
                break
        if not uris:
            LOGGER.warning("MA shortcuts: ни у одного пользователя нет sidebar.shortcuts")
            return []
        items: list = []
        for uri in uris[:limit]:
            try:
                items.append(await mass.music.get_item_by_uri(uri))
            except Exception as exc:  # noqa: BLE001 — дыра вместо сдвига каналов
                LOGGER.warning("MA shortcut %s не разрешился: %s", uri, exc)
                items.append(None)
        return items
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA sidebar_shortcuts failed: %s", exc)
        return []


async def channel_list(
    mass: MusicAssistant,
    source: str = "favorite_radios",
    order_by: str = "sort_name",
    limit: int = 9,
) -> list:
    """Записи выбранного источника каналов БЕЗ воспроизведения.

    source = favorite_radios → Избранное радио MA (порядок order_by);
    source = shortcuts → закладки пользователя MA в порядке UI.
    Используется в context.do_command для клампа относительного
    листания каналов ±1 и подсчёта доступных каналов.
    """
    if source == "shortcuts":
        return await sidebar_shortcuts(mass, limit=limit)
    return await radio_favorites(mass, limit=limit, order_by=order_by)


async def play_radio_channel(
    mass: MusicAssistant,
    player_id: str,
    channel: int,
    order_by: str = "sort_name",
    source: str = "favorite_radios",
) -> bool:
    """Цифровой канал УДЯ → N-я запись выбранного источника (source).

    source = favorite_radios (по умолчанию): Избранное радио MA
    (Discover → Favorite Radio station), порядок — order_by;
    source = shortcuts: закладки пользователя MA (Home → Shortcuts),
    порядок — как в UI (prefs sidebar.shortcuts).

    Каналы 1..9 соответствуют первым 9 позициям списка; если записей
    меньше, чем номер канала, играется последняя доступная.
    """
    channel = int(channel or 0)
    if channel < 1:
        LOGGER.warning("radio channel %s < 1 — игнор", channel)
        return False
    items = await channel_list(mass, source=source, order_by=order_by, limit=max(channel, 9))
    if not items:
        LOGGER.warning("radio channel %s: источник %s пуст", channel, source)
        return False
    item = items[min(channel, len(items)) - 1]
    uri = getattr(item, "uri", None)
    name = getattr(item, "name", uri)
    if item is None or not uri:
        LOGGER.warning(
            "radio channel %s (%s): запись не разрешилась (%r)", channel, source, name
        )
        return False
    LOGGER.info("radio channel %s [%s] → %s (%s)", channel, source, name, uri)
    ok = await play_media(mass, player_id, uri)
    _ma_j(
        f"канал {channel} [{source}] → {name} на {player_id}",
        "ok" if ok else "ошибка",
    )
    return ok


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


# --- фразы станций /cmd (порт MaCommands.java, веха P1) -----------------------


def _media_types(types: list[str]) -> list:
    """Строковые имена → MediaType enum; вне MA-окружения (тесты) — строки как есть."""
    try:
        from music_assistant_models.enums import MediaType  # noqa: PLC0415

        return [getattr(MediaType, t) for t in types]
    except ImportError:  # standalone-загрузка вне MA (тесты)
        return types


def _item_text(item, fallback: str = "") -> str:
    """name медиа-объекта (Artist/Track/ItemMapping) с fallback."""
    return getattr(item, "name", None) or fallback


def _artist_names(item) -> str:
    """Имя(на) артиста медиа-объекта для короткой озвучки (владелец 2026-12-13:
    «включи Kraftwerk» → отвечать только названием исполнителя). artist бывает
    str / объект с .name / список — берём первое-второе имя."""
    a = getattr(item, "artist", None)
    if not a:
        a = getattr(item, "artists", None)
    if not a:
        return ""
    if isinstance(a, str):
        return a.strip()
    if isinstance(a, (list, tuple)):
        names = []
        for x in a:
            nm = (x if isinstance(x, str) else getattr(x, "name", "") or "").strip()
            if nm and nm not in names:
                names.append(nm)
        return " & ".join(names[:2])
    return (getattr(a, "name", "") or "").strip()


def _artist_playable(mass: MusicAssistant, artist) -> bool:
    """Играбельность артиста: есть ЖИВОЙ провайдер-маппинг (пункт 1 бэклога).

    Мёртвый маппинг = ProviderMapping.available=False ИЛИ провайдер инстанса
    недоступен (mass.get_provider вернул None/available=False).
    Маппингов нет вовсе → True (не знаем — пробуем, как раньше).
    """
    mappings = list(getattr(artist, "provider_mappings", []) or [])
    if not mappings:
        return True
    getter = getattr(mass, "get_provider", None)
    for pm in mappings:
        if not bool(getattr(pm, "available", True)):
            continue
        inst = getattr(pm, "provider_instance", "") or ""
        if callable(getter) and inst:
            try:
                prov = getter(inst)
            except Exception:  # noqa: BLE001
                continue
            if prov is None or getattr(prov, "available", True) is False:
                continue
        return True
    return False


async def artist_top_tracks_play(mass: MusicAssistant, player_id: str, query: str) -> str:
    """«спотифай <артист>»: search(ARTIST) → top_tracks → play_media МАССИВОМ uri.

    Как «Top Tracks» на странице артиста в UI MA: очередь заменяется, старт
    с трека №1. Фолбэк владельца 2026-12-12 (пункт 1 бэклога): спотифай может
    быть выключен — поиск (вся библиотека + все провайдеры) перебирается до
    ПЕРВОГО ИГРАБЕЛЬНОГО артиста: кандидаты, чьи маппинги указывают только на
    выключенные провайдеры, пропускаются (раньше брали artists[0] и «молча»
    не играли). Дальше как в java-порте: топ пуст/без uri → артист целиком.
    Возврат — текст для озвучки станцией.
    """
    artist = None
    for attempt in (1, 2):
        try:
            results = await mass.music.search(
                query, media_types=_media_types(["ARTIST"]), limit=5
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("ma search(%s) failed: %s", query, exc)
            return f"ERROR ma search: {exc}"
        for candidate in list(getattr(results, "artists", []) or []):
            if _artist_playable(mass, candidate):
                artist = candidate
                break
            LOGGER.info(
                "MA artist «%s» пропущен: нет живого провайдер-маппинга (провайдер выключен?)",
                _item_text(candidate, query),
            )
        if artist is not None or attempt == 2:
            break
        # пусто с первого раза — ретрай (Spotify Rate Limiter, кейс NIN 17.12)
        LOGGER.info(
            "ma search(%s): пусто — повтор через %s с (rate limit?)",
            query, _SEARCH_RETRY_PAUSE_S,
        )
        await asyncio.sleep(_SEARCH_RETRY_PAUSE_S)
    if artist is None:
        return f"не нашла артиста «{query}»"
    name = _item_text(artist, query)
    artist_uri = getattr(artist, "uri", "") or ""
    item_id = getattr(artist, "item_id", None)
    provider = getattr(artist, "provider", None)
    tracks: list = []
    if item_id and provider:
        try:
            tracks = await mass.music.artists.top_tracks(item_id, provider) or []
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("ma top_tracks(%s/%s) failed: %s", item_id, provider, exc)
            tracks = []
    uris = [getattr(t, "uri", "") or "" for t in tracks]
    uris = [u for u in uris if u]
    first = ""
    for t in tracks:
        if getattr(t, "uri", ""):
            first = _item_text(t)
            break
    if not uris:
        LOGGER.info(
            "MA artist toptracks: «%s» пусто → играю артиста целиком (%s)", name, artist_uri
        )
        media = artist_uri
    else:
        LOGGER.info(
            "MA artist toptracks: %s → %d трек(ов), первый: %s", name, len(uris), first
        )
        media = uris
    ok = await play_media(mass, player_id, media)
    LOGGER.info("MA play_media %s: %s «%s»", "SENT" if ok else "FAILED", player_id, name)
    if not ok:
        return "ERROR ma play_media (MA недоступен)"
    # короткий ответ (владелец 2026-12-13): только имя артиста
    return name


async def search_first_play(
    mass: MusicAssistant, player_id: str, query: str, media_type: str, type_label: str = ""
) -> str:
    """spotify_track/spotify_album/spotify_playlist: первый результат поиска → play_media.

    media_type: «track» | «album» | «playlist» | «radio» — имя поля SearchResults
    в ед. числе (для radio поле тоже «radio», без «s»: media_items/__init__.py).
    """
    field = "radio" if media_type == "radio" else f"{media_type}s"
    items: list = []
    for attempt in (1, 2):
        try:
            results = await mass.music.search(
                query, media_types=_media_types([media_type.upper()]), limit=5
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("ma search(%s, %s) failed: %s", query, media_type, exc)
            return f"ERROR ma search: {exc}"
        items = list(getattr(results, field, []) or [])
        if items or attempt == 2:
            break
        # пусто с первого раза — ретрай (Spotify Rate Limiter, кейс NIN 17.12)
        LOGGER.info(
            "ma search(%s, %s): пусто — повтор через %s с (rate limit?)",
            query, media_type, _SEARCH_RETRY_PAUSE_S,
        )
        await asyncio.sleep(_SEARCH_RETRY_PAUSE_S)
    if not items:
        return f"ERROR ma search: «{query}» не найдено"
    item = items[0]
    name = _item_text(item, query)
    uri = getattr(item, "uri", "") or ""
    if not uri:
        return "ERROR ma search: у результата нет uri"
    ok = await play_media(mass, player_id, uri)
    LOGGER.info("MA search play %s: %s «%s» (%s)", media_type, player_id, name, uri)
    if not ok:
        return "ERROR ma play_media (MA недоступен)"
    # короткие ответы (владелец 2026-12-13): альбом/трек — «исполнитель — название»,
    # плейлист/радио — только название
    artist = _artist_names(item)
    if media_type in ("album", "track") and artist and artist != name:
        return f"{artist} — {name}"
    return name


_FILE_PROVIDER_DOMAINS = ("filesystem_local", "filesystem_smb", "filesystem_nfs")

# триггерные слова «(найди | файл | диск)» (+ необязательное «включи», «на диске»);
# \s* — чтобы срезалось и голое «найди» без хвоста (останется пусто → подсказка)
_FIND_TRIGGER_RE = re.compile(
    r"^(?:включи\w*|найди|найти|файл\w*|на\s+диск\w*|диск\w*)\s*", re.IGNORECASE
)
# вид поиска: «альбом/трек/плейлист(плэйлист)» после триггера
_FIND_KIND_RE = re.compile(r"^(альбом\w*|трек\w*|пл[еэ]йлист\w*)\s*", re.IGNORECASE)
_FIND_LABELS = {
    "artist": "артиста", "album": "альбом", "playlist": "плейлист", "track": "трек",
}


def find_media_prompt(query: str, default_media: str = "artist") -> str | None:
    """Синхронная валидация «найди…» ДО фоновой задачи: текст-подсказка,
    если запрос пуст («скажите, кого/какой файл найти»); None → есть что
    искать. Парсинг зеркалит find_media_play (триггеры + вид)."""
    q = (query or "").strip()
    while True:
        m = _FIND_TRIGGER_RE.match(q)
        if not m:
            break
        q = q[m.end():].strip()
    kind = _FIND_KIND_RE.match(q)
    media_type = default_media
    if kind:
        word = kind.group(1).lower()
        q = q[kind.end():].strip()
        media_type = ("album" if word.startswith("альбом")
                      else "playlist" if word.startswith("пл")
                      else "track")
    if not q:
        if media_type == "track":
            return "скажите, какой файл найти"
        if media_type == "artist":
            return "скажите, кого найти"
        return "скажите, что искать"
    return None


async def find_media_play(
    mass: MusicAssistant, player_id: str, query: str, default_media: str = "artist"
) -> str:
    """«(найди | файл | диск) [вид] X»: ТОЛЬКО на дисках, фолбэк — глобально.

    Excel-таблица команд (владелец 2026-12-13, все 4 строки «найди»):
    триггеры «найди/файл/диск» синонимичны, вид — слово «альбом/трек/плейлист»
    после триггера, bare = исполнитель (default_media; «найди файл …» → track).
    Реализация: 1) search(media_type, providers=filesystem_*) → если пусто →
    2) search глобально в библиотеке MA. Первый результат → play_media(uri).
    Артисты с мёртвым провайдер-маппингом пропускаются (как в
    artist_top_tracks_play). Возврат — текст для озвучки станцией.
    """
    q = (query or "").strip()
    while True:
        m = _FIND_TRIGGER_RE.match(q)
        if not m:
            break
        q = q[m.end():].strip()
    kind = _FIND_KIND_RE.match(q)
    if kind:
        word = kind.group(1).lower()
        q = q[kind.end():].strip()
        media_type = ("album" if word.startswith("альбом")
                      else "playlist" if word.startswith("пл")
                      else "track")
        label = _FIND_LABELS[media_type]
    else:
        media_type = default_media
        label = _FIND_LABELS.get(media_type, media_type)
        if media_type == "track":
            label = "файл"  # «найди файл …» без вида: ответ в терминах файла
    if not q:
        if media_type == "track":
            return "скажите, какой файл найти"
        if media_type == "artist":
            return "скажите, кого найти"
        return "скажите, что искать"
    field = f"{media_type}s"

    def _pick(results) -> tuple[object, str]:
        """Первый играбельный результат (артист — с живым маппингом)."""
        for item in list(getattr(results, field, []) or []):
            if media_type == "artist" and not _artist_playable(mass, item):
                LOGGER.info(
                    "MA find: артист «%s» пропущен — мёртвый провайдер-маппинг",
                    _item_text(item, q),
                )
                continue
            uri = getattr(item, "uri", "") or ""
            if uri:
                return item, uri
        return None, ""

    # шаг 1: поиск только на дисках (filesystem провайдеры)
    try:
        results = await mass.music.search(
            q,
            media_types=_media_types([media_type.upper()]),
            limit=5,
            providers=list(_FILE_PROVIDER_DOMAINS),
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("ma search find(%s) disk failed: %s", q, exc)
        results = None
    item, uri = _pick(results) if results is not None else (None, "")
    if item is not None:
        name = _item_text(item, q)
        ok = await play_media(mass, player_id, uri)
        LOGGER.info("MA find disk %s: %s «%s» (%s)", media_type, player_id, name, uri)
        if ok:
            return name
    # шаг 2: фолбэк — глобальный поиск по всей библиотеке MA
    LOGGER.info("find: диск пуст/нет совпадений → глобальный поиск «%s»", q)
    try:
        results = await mass.music.search(
            q, media_types=_media_types([media_type.upper()]), limit=5
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("ma search find global(%s) failed: %s", q, exc)
        return f"не нашла {label} «{q}»"
    item, uri = _pick(results)
    if item is None:
        return f"не нашла {label} «{q}»"
    name = _item_text(item, q)
    ok = await play_media(mass, player_id, uri)
    LOGGER.info("MA find global %s: %s «%s» (%s)", media_type, player_id, name, uri)
    if not ok:
        return "ERROR ma play_media (MA недоступен)"
    return name


async def stop(mass: MusicAssistant, player_id: str) -> bool:
    """Стоп воспроизведения («выключи музыку», спецификация 2026-12-14)."""
    try:
        await mass.players.cmd_stop(player_id)
        _ma_j(f"stop {player_id}", endpoint="players/cmd/stop",
              payload={"player_id": player_id})
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("MA stop(%s) failed: %s", player_id, exc)
        _ma_j(f"stop {player_id}", f"ошибка: {exc}")
        return False


async def radio_search_play(mass: MusicAssistant, player_id: str, query: str) -> str:
    """«(включи) радио <станция>»: MA-поиск MediaType.RADIO → первый результат → play_media.

    mass.music.search идёт сначала по библиотеке (раздел Radio в UI MA: избранные
    и добавленные станции), затем по radio-провайдерам; результат лежит в
    SearchResults.radio (ед. ч.). Тексты возврата — под озвучку станцией
    (commandslistener: announce на «Включаю*» / «не нашла*»).
    """
    try:
        results = await mass.music.search(query, media_types=_media_types(["RADIO"]), limit=5)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("ma search radio(%s) failed: %s", query, exc)
        return f"ERROR ma search: {exc}"
    items = list(getattr(results, "radio", []) or [])
    if not items:
        return f"не нашла радио «{query}»"
    item = items[0]
    name = _item_text(item, query)
    uri = getattr(item, "uri", "") or ""
    if not uri:
        return "ERROR ma search: у результата нет uri"
    ok = await play_media(mass, player_id, uri)
    LOGGER.info("MA search play radio: %s «%s» (%s)", player_id, name, uri)
    if not ok:
        return "ERROR ma play_media (MA недоступен)"
    return f"Включаю радио «{name}»"


# транслит RU→EN для матчинга имён («дабстеп» → dubstep)
_RU_TRANS = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
})


def _fav_squeeze(s: str) -> str:
    """lower + транслит + только латинские буквы/цифры («SF 10-33» → sf1033)."""
    return re.sub(r"[^a-z0-9]", "", s.lower().translate(_RU_TRANS))


def _fav_match(query: str, name: str, cutoff: float = 0.8) -> bool:
    """Матч запроса с именем избранного (владелец 15.12: не по всем названиям).

    1) точная подстрока нормализованных строк (пробелы/дефисы выброшены,
       кириллица транслитом): «vapor waves»→vaporwaves, «10 33»→1033 ⊂ sf1033;
    2) иначе фаззи: скользящее окно ±1 символ по имени, difflib ≥0.8 —
       оговорки («groovy salad» → groove salad; «дабстеп» → dub step).
    Короткие запросы (<5 симв.) — только подстрока, без фаззи.
    """
    sq, sn = _fav_squeeze(query), _fav_squeeze(name)
    if not sq:
        return False
    if sq in sn:
        return True
    if len(sq) < 5:
        return False
    best = 0.0
    for w in (len(sq) - 1, len(sq), len(sq) + 1):
        if w < 5:
            continue
        for i in range(max(1, len(sn) - w + 1)):
            r = difflib.SequenceMatcher(None, sq, sn[i:i + w]).ratio()
            if r > best:
                best = r
    return best >= cutoff


def _queue_state(mass: MusicAssistant, player_id: str) -> str:
    """Состояние активной очереди плеера ('playing'/'paused'/'idle', '')."""
    try:
        q = mass.player_queues.get_active_queue(player_id)
        qs = getattr(q, "state", None)
        return str(getattr(qs, "value", qs) or "").lower()
    except Exception:  # noqa: BLE001 — standalone/тесты
        return ""


def _is_effectively_playing(mass: MusicAssistant, player_id: str) -> bool:
    """Играет ли плеер РЕАЛЬНО: playback_state ИЛИ состояние очереди.

    DLNA/UPnP/WiiM (Radiotechnika, Smart TV Pro) при реальном стриме
    держат playback_state=idle (кейс владельца 15.12: музыка играла,
    все плееры idle) — состояние активной очереди надёжнее.
    """
    try:
        if player_state(mass, player_id).get("playback") == "playing":
            return True
    except Exception:  # noqa: BLE001
        pass
    return _queue_state(mass, player_id) == "playing"


def _bg_play_media(mass: MusicAssistant, player_id: str, uri: str, nm: str) -> None:
    """Включение в фоне: ответ (имя из избранного) уходит СРАЗУ, не дожидаясь
    старта потока — AirPlay-старт занимает 5..9 с, Яндекс/навык не ждут
    (владелец 2026-12-15, кейс «избранное deep space»)."""

    async def _run() -> None:
        try:
            ok = await play_media(mass, player_id, uri)
            LOGGER.info("MA favorites bg play: %s ok=%s", nm, ok)
        except Exception as exc:  # noqa: BLE001 — фоновая задача всё логирует
            LOGGER.warning("MA favorites bg play failed: %s", exc)

    asyncio.create_task(_run(), name="ma_favorites_bg_play")


async def favorite_name_play(
    mass: MusicAssistant, player_id: str, query: str, source: str = "favorite_radios"
) -> str:
    """favorite_name: поиск по Избранному MA (favorite=true), первое совпадение по имени.

    Порядок проверки (как в java): playlists, radios, tracks, albums.
    source — настройка «Источник каналов» (владелец 2026-12-15):
    shortcuts → сначала закладки Home→Shortcuts (там SomaFM-станции;
    кейс владельца: «избранное deep space» — в библиотечном Избранном
    на .112 пусто, станции заведены в Shortcuts);
    favorite_radios → библиотечное Избранное радио (radios favorite=true).
    """
    q = (query or "").lower().strip()
    if not q:
        return "ERROR ma favorites: пустой запрос"
    if source == "shortcuts":
        try:
            # НЕ limit=9 (это лимит каналов УДЯ): в закладках пользователя
            # может быть 15+ станций, «deep space» была #11 и не находилась
            for it in await sidebar_shortcuts(mass, limit=99):
                if it is None:
                    continue  # дыра от несолвшегося URI
                nm = _item_text(it)
                if nm and _fav_match(query, nm):
                    uri = getattr(it, "uri", "") or ""
                    if not uri:
                        continue
                    LOGGER.info(
                        "MA favorites[shortcuts]: «%s» → %s (%s) — включаю в фоне",
                        query, nm, uri,
                    )
                    _bg_play_media(mass, player_id, uri, nm)
                    return nm
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("ma favorites shortcuts failed: %s", exc)
    for attr, label in (
        ("playlists", "плейлист"),
        ("radios", "радио"),
        ("tracks", "трек"),
        ("albums", "альбом"),
    ):
        try:
            if attr == "radios":
                # MA 2.x: у MusicController НЕТ .radios (регрессия 10.12) —
                # радио-избранное через get_controller(MediaType.RADIO),
                # иначе ветка молча пропускается и радиостанции не находятся
                controller = _radios_controller(mass)
            else:
                controller = getattr(mass.music, attr)
            if controller is None:
                raise AttributeError(attr)
            items = await controller.library_items(favorite=True, limit=200) or []
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("ma favorites %s failed: %s", attr, exc)
            continue
        for it in items:
            nm = _item_text(it)
            if nm and _fav_match(query, nm):
                uri = getattr(it, "uri", "") or ""
                if not uri:
                    continue
                LOGGER.info("MA favorites: «%s» → %s (%s) — включаю в фоне", query, nm, uri)
                _bg_play_media(mass, player_id, uri, nm)
                # короткий ответ (владелец 2026-12-13); альбом — «исполнитель — название»
                artist = _artist_names(it)
                if label == "альбом" and artist and artist != nm:
                    return f"{artist} — {nm}"
                return nm
    return f"ERROR ma favorites: «{query}» не найдено в Избранном"


_NOISE_WORDS = (
    "19\\d{2}|20\\d{2}|ремастер\\w*|ремикс\\w*|remaster\\w*|remix\\w*|"
    "re-?issue|versi\\w*|верси\\w*|edit(?:ion)?|deluxe|bonus|single|"
    "extended|original|feat\\.?\\w*|featuring|instrumental|инструментал\\w*|"
    "karaoke|караоке|mono|stereo|моно|стерео|cover|кавер|hq|hd|4k|промо|promo|"
    "mix|live|концерт"
)


def _clean_title(name: str) -> str:
    """Название для озвучки (владелец 18.12): убрать «служебный» шум —
    скобки с ремастер/ремикс/год/feat/версия и т.п., голый год, хвосты
    после тире вида «— Remaster 2011». Всё осмысленное сохраняется."""
    if not name:
        return name
    out = re.sub(r"\s*[(\[][^)\]]*?(?:" + _NOISE_WORDS + r")[^)\]]*[)\]]", " ", name, flags=re.I)
    out = re.sub(r"\s*\b(?:" + _NOISE_WORDS + r")\b\s*$", " ", out, flags=re.I)
    out = re.sub(r"\s*\b(?:19\d{2}|20\d{2})\b\s*", " ", out)
    for _ in range(3):
        trimmed = re.sub(r"[\s\-–—]+$", "", out)
        if trimmed == out:
            break
        out = trimmed
    out = re.sub(r"\s{2,}", " ", out).strip(" \t-–—,;·")
    return out or name.strip()


async def _queue_label(mass: MusicAssistant, pid: str) -> tuple[str, bool, bool]:
    """(очищенное название играющего, флаг «играет») по очереди плеера.
    Подписчик синхрогруппы играет поток лидера — берём очередь лидера."""
    try:
        player = mass.players.get_player(pid)
    except Exception:  # noqa: BLE001
        return "", False
    if player is None or not getattr(player, "available", False):
        return "", False
    st = player_state(mass, pid).get("playback", "idle")
    eff = _is_effectively_playing(mass, pid)
    q_state = _queue_state(mass, pid)

    def _cur(p: str):
        try:
            q = mass.player_queues.get_active_queue(p)
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("get_active_queue(%s) failed: %s", p, exc)
            return None
        return getattr(q, "current_item", None) if q is not None else None

    item = _cur(pid)
    synced_to = getattr(player, "synced_to", None)
    if synced_to and _is_effectively_playing(mass, str(synced_to)):
        litem = _cur(str(synced_to))
        if litem is not None:
            item = litem
    # член universal-группы играет поток ГРУППЫ: своей очереди у него нет —
    # берём очередь группы (владелец 22.12 21:50: HomePod2 выпадал из
    # «еще играет», хотя играл в группе с HomePod1)
    grp = find_universal_group_with(mass, pid)
    grp_pid = str(grp.player_id) if grp is not None else ""
    grp_state = _queue_state(mass, grp_pid) if grp_pid else ""
    if item is None and grp_pid and _is_effectively_playing(mass, grp_pid):
        gitem = _cur(grp_pid)
        if gitem is not None:
            item = gitem
    if not q_state and grp_state:
        q_state = grp_state
    name = _item_text(item) if item is not None else ""
    if not name or (st not in ("playing", "paused") and q_state not in ("playing", "paused")):
        return "", False, False
    artist = getattr(item, "artist", None) if item is not None else None
    raw = f"{name} — {artist}" if artist else name
    return _clean_title(raw), bool(eff or st == "playing" or q_state == "playing"), st == "playing"


async def whats_playing_report(
    mass: MusicAssistant, player_id: str | None, player_name: str = ""
) -> str:
    """ЕДИНЫЙ текст «что играет» (владелец 18.12): станция, BT-пульт,
    навык «Раз Два», кнопка УДЯ «Что играет» — один построитель вместо трёх.

    Играет запрошенный плеер:
      «Сейчас играет <Название>, громкость <N>»
      + играют другие: «, еще играет <имена плееров через запятую>»
    Не играет (в т.ч. на паузе):
      «Сейчас <Плеер> не играет»
      + играют другие: «, играет <имена>»
    Название чистится от скобочного шума (_clean_title). Синхрогруппа:
    лидер/подписчики играют ОДИН поток — в «еще играет» не дублируются.
    """
    target = str(player_id) if player_id else ""
    target_name = (player_name or "").strip() or (target or "плеер")
    try:
        players = list(mass.players.all_players())
    except Exception:  # noqa: BLE001
        players = []
    target_leader = ""
    for pl in players:
        if str(pl.player_id) == target:
            target_leader = str(getattr(pl, "synced_to", "") or "")
            break
    seen = {s for s in (target, target_leader) if s}
    t_grp = find_universal_group_with(mass, target)
    t_grp_pid = str(t_grp.player_id) if t_grp is not None else ""
    others: list[str] = []
    playing = False
    label = ""
    volume = 0
    # состояния всех доступных плееров: (pid, имя, label, очередь-играет, плеер-играет)
    states: list[tuple[str, str, str, bool, bool]] = []
    for pl in players:
        if not getattr(pl, "available", True):
            continue
        pid = str(pl.player_id)
        pname = str(getattr(pl, "name", "") or pid).strip()
        lbl, q_play, pb_play = await _queue_label(mass, pid)
        vol = int(getattr(pl, "volume_level", 0) or 0)
        states.append((pid, pname, lbl, q_play, pb_play, vol))
    target_lbl = ""
    target_q = target_pb = False
    for pid, pname, lbl, q_play, pb_play, vol in states:
        if pid == target:
            label, playing, volume = lbl, q_play, vol
            target_lbl, target_q, target_pb = lbl, q_play, pb_play
    # ЭХО ПЕРЕНОСА (кейс Веранды 18.12): очередь залипшей UPnP-колонки держит
    # трек, который РЕАЛЬНО играет другой плеер (тот же label) — запрошенный
    # считается не играющим, а «еще играет» без этого дубля
    same_label_elsewhere = [
        st for st in states
        if st[0] != target and st[3] and target_lbl
        and st[2].casefold() == target_lbl.casefold()
    ]
    playing = bool(target_q and (target_pb or not same_label_elsewhere))
    for pid, pname, lbl, q_play, pb_play, vol in states:
        if pid == target or pid in seen:
            continue
        pl_obj = next((pl for pl in players if str(pl.player_id) == pid), None)
        if _is_universal_group(pl_obj):
            # universal-группа: в списке её ЧЛЕНЫ по отдельности (они играют
            # тот же поток) — само имя группы («group9468») в озвучке лишнее
            # (владелец 22.12)
            continue
        c_grp = find_universal_group_with(mass, pid)
        in_target_grp = (
            bool(t_grp_pid) and c_grp is not None
            and str(c_grp.player_id) == t_grp_pid
        )
        if str(getattr(pl_obj, "synced_to", "") or "") == target:
            continue
        if q_play or pb_play:
            # соигрок той же universal-группы — всегда в «еще играет» (он
            # реально играет общий поток); дедуп «залипшей очереди» касается
            # только сторонних плееров (владелец 22.12 21:50: HomePod2 в
            # группе с HomePod1 не должен пропадать из ответа)
            if (playing and not in_target_grp and lbl
                    and lbl.casefold() == target_lbl.casefold()):
                continue  # тот же трек на другом плеере — уже отражён целевым
            others.append(pname)
    if playing:
        out = f"Сейчас играет {label}, громкость {volume}"
        if others:
            out += ", еще играет " + ", ".join(others)
        return out
    out = f"Сейчас {target_name} не играет"
    if others:
        out += ", играет " + ", ".join(others)
    return out
