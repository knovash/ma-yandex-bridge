"""Навык «Раз Два» (Яндекс.Диалоги) — порт HandleVoiceAlice sa_client.

Цепочка (прод, релей sa_server на amvera — НЕ меняется):
- станция: «Алиса, навык раз два, …» → Диалоги POST <cloud>/alice
  (тело: request.command, session.application.application_id);
- sa_server резолвит uid (Authorization или session.user.access_token) и шлёт
  WS-конверт {correlationId, request:{method,url,path,query,headers,body}};
- yandex_handler маршрутизирует /alice сюда; ответ — ФОРМАТ ДИАЛОГОВ:
  {"correlationId":…, "response":{"text":…,"end_session":true},"version":"1.0"}.
  Поле response ОБЯЗАТЕЛЬНО: в sa_client текст в payload Яндекс игнорировал
  («навык не отвечает», см. CloudClient.java:214-227); correlationId остаётся
  сверху — облако матчит ответ с запросом (PendingRequests, ждёт 10с).

Команды (порт HandleVoiceAlice.processCommand):
- «это комната X» / «это комната X с колонкой Y» — привязка станции
  (application_id) к комнате; карта в RAW-ключе конфига `alice_rooms`
  (JSON {"<application_id>": "Комната"}); RAW-чтение
  get_raw_provider_config_value переживает рестарт без ConfigEntry
  (правило CLINE.md 2026-12-11; паттерн ya_cookies/stations), запись
  provider._update_config_value(..., immediate=True);
- «выбери колонку Y» — привязка плеера к комнате
  (provider.set_player_room, как POST /rooms :8888);
- «что играет», «какая громкость», «установи лимит/ограничение N»
  (= громкость N), «какой лимит» — ответ;
- «включи избранное/канал X» → ma_api.favorite_name_play; «включи альбом/
  трек/плейлист X» → ma_api.search_first_play; «включи X» и «найди X» →
  ma_api.artist_top_tracks_play (топ-треки артиста, как «спотифай X»);
  «найди файл(ы) (на диске) X» → ma_api.find_file_play (только локальные
  диски).
- без привязки комнаты: «скажите навыку: это комната и название комнаты».

Имена комнат/колонок — фаззи (difflib.get_close_matches; в sa_client был
Levenstein). Ответ ВСЕГДА текст (ошибка → «произошла ошибка, попробуйте
позже») — None недопустим: облако вернёт Яндексу client timeout.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
from typing import Any

try:
    from . import ma_api
    from . import requests_log
    from .config import KNOWN_ROOMS
except ImportError:  # standalone-загрузка модуля по файлу (tests, local_run)
    import ma_api  # type: ignore[no-redef]
    import requests_log  # type: ignore[no-redef]
    try:
        from config import KNOWN_ROOMS  # type: ignore[no-redef]
    except ImportError:
        KNOWN_ROOMS = ["Душ", "Улица", "Спальня", "Гостиная", "Гараж", "Веранда"]

LOGGER = logging.getLogger(__name__)

# RAW-ключ конфига провайдера: JSON {"<application_id>": "Комната"}.
# Без ConfigEntry — значение читается/пишется raw-путём (см. докстринг).
ALICE_ROOMS_KEY = "alice_rooms"

# запасной текст, если обработка упала (CloudClient.java:222 sa_client)
FALLBACK_TEXT = "произошла ошибка, попробуйте позже"

_ROOM_RE = re.compile(r"^.*комната\S*\s*", re.IGNORECASE)
_COLONKA_RE = re.compile(r"^\s*выбери\s+колонку\S*\s*", re.IGNORECASE)
_VKL_RE = re.compile(r"^\s*(?:включи|включить)\s+", re.IGNORECASE)


def _find_value(node: Any, key: str) -> str | None:
    """Рекурсивный поиск значения по ключу (порт JsonUtils.jsonGetValue:
    Jackson findValue находит ПЕРВОЕ вхождение в глубину документа —
    request.command и session.application.application_id в одном теле)."""
    if isinstance(node, dict):
        if key in node:
            value = node[key]
            if value is None:
                return None
            return value if isinstance(value, str) else str(value)
        for child in node.values():
            found = _find_value(child, key)
            if found is not None:
                return found
    elif isinstance(node, list):
        for child in node:
            found = _find_value(child, key)
            if found is not None:
                return found
    return None


def _nearest(target: str | None, candidates: list[str], cutoff: float = 0.55) -> str | None:
    """Ближайшее имя без учёта регистра (difflib; в sa_client — Levenstein)."""
    wanted = (target or "").strip().strip('"').lower()
    if not wanted:
        return None
    by_lower: dict[str, str] = {}
    for candidate in candidates:
        by_lower.setdefault(str(candidate).strip().lower(), str(candidate).strip())
    match = difflib.get_close_matches(wanted, list(by_lower), n=1, cutoff=cutoff)
    return by_lower[match[0]] if match else None


def _player_rows(ctx) -> list[tuple[str, str]]:
    """[(player_id, name)] ДОСТУПНЫХ плееров (для фаззи по колонкам)."""
    try:
        players = list(ctx.mass.players.all_players())
    except Exception:  # noqa: BLE001 — sim/standalone без mass
        return []
    return [
        (str(p.player_id), str(getattr(p, "name", "") or p.player_id))
        for p in players
        if getattr(p, "available", True)
    ]


def _player_name(ctx, player_id: str | None) -> str | None:
    if not player_id:
        return None
    for pid, name in _player_rows(ctx):
        if pid == player_id:
            return name
    return None


# --- карта aliceId → комната (RAW-ключ `alice_rooms`) ------------------------


def _load_alice_rooms(ctx) -> dict[str, str]:
    """Прочитать карту привязок: RAW-ключ конфига провайдера; в standalone/sim
    (провайдера нет) — атрибут `_alice_rooms_raw` контекста."""
    raw: Any = None
    provider = getattr(ctx, "provider", None)
    if provider is not None:
        try:
            raw = ctx.mass.config.get_raw_provider_config_value(
                provider.instance_id, ALICE_ROOMS_KEY
            )
        except Exception as exc:  # noqa: BLE001 — конфиг недоступен
            LOGGER.warning("alice_rooms: чтение не удалось: %s", exc)
            raw = None
    if raw is None:
        raw = getattr(ctx, "_alice_rooms_raw", None)
    try:
        data = json.loads(str(raw or "") or "{}")
    except (TypeError, ValueError):
        LOGGER.warning("alice_rooms: мусор в значении — считаю пустой")
        data = {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if str(v).strip()}


def _save_alice_rooms(ctx, mapping: dict[str, str]) -> None:
    """Сохранить карту привязок (конфиг провайдера, без рестарта)."""
    payload = json.dumps(mapping, ensure_ascii=False)
    provider = getattr(ctx, "provider", None)
    setter = getattr(provider, "_update_config_value", None)
    if callable(setter):
        setter(ALICE_ROOMS_KEY, payload, immediate=True)
        LOGGER.info("alice_rooms: сохранено в конфиг MA: %s", mapping)
    else:  # standalone/sim — персиста нет
        ctx._alice_rooms_raw = payload
        LOGGER.info("alice_rooms (sim): %s", mapping)


def _bind_room(ctx, alice_id: str | None, room: str) -> None:
    if not alice_id:
        return
    mapping = _load_alice_rooms(ctx)
    mapping[alice_id] = room
    _save_alice_rooms(ctx, mapping)


async def _bind_player(ctx, player_name: str, room: str) -> str | None:
    """Привязать плеер (по имени, фаззи) к комнате; вернуть player_id или None."""
    rows = _player_rows(ctx)
    name = _nearest(player_name, [n for _, n in rows], cutoff=0.45)
    if name is None:
        return None
    pid = next(p for p, n in rows if n == name)
    provider = getattr(ctx, "provider", None)
    setter = getattr(provider, "set_player_room", None)
    if callable(setter):
        await setter(pid, room)
    else:  # standalone/sim — прямая правка карты комнат
        for bound in [r for r, p in dict(ctx.rooms).items() if p == pid]:
            del ctx.rooms[bound]
        ctx.rooms[room] = pid
    LOGGER.info("alice: колонка «%s» (%s) привязана к комнате «%s»", name, pid, room)
    return pid


def _voice(text: str | None) -> str:
    """Убрать технический префикс «MA: » — текст пойдёт в уста Алисы."""
    return re.sub(r"^MA:\s*", "", str(text or ""), count=1)


# --- команды (порт HandleVoiceAlice.processCommand) --------------------------


async def process_command(ctx, alice_id: str | None, command: str | None) -> str:
    """Выполнить команду навыка, вернуть ТЕКСТ для Алисы (как в sa_client)."""
    if command is None:
        # поля command нет вообще (мусорное тело) — java: command == null
        return "я не поняла команду"
    cmd = str(command).strip().lower()
    LOGGER.info("alice COMMAND: %r alice_id=%r", cmd, alice_id)

    if not cmd:
        # пустая command (запуск навыка без фразы) — что умеем
        return (
            "Я умею управлять плеерами Music Assistant: скажите «это комната» "
            "и название комнаты, затем «включи» артиста, трек, альбом, плейлист "
            "или канал, «что играет», «какая громкость»."
        )
    if (
        any(word in cmd for word in ("помощь", "помоги", "подскажи"))
        or cmd.startswith(("что ты умеешь", "что ты можешь"))
    ):
        return (
            "Я умею управлять плеерами Music Assistant: «это комната Душ», "
            "«включи Depeche Mode», «что играет», «какая громкость»."
        )

    # --- привязка станции к комнате («это комната X [с колонкой Y]») ---
    if cmd.startswith("это комната"):
        room_target = _ROOM_RE.sub("", cmd, count=1).strip().strip('"')
        candidates = list(dict.fromkeys([*ctx.rooms.keys(), *KNOWN_ROOMS]))
        if "с колонкой" in cmd:
            room_part, _, speaker_part = room_target.partition("с колонкой")
            room = _nearest(room_part, candidates)
            if room is None:
                return "нет такой комнаты"
            speaker = await _bind_player(ctx, speaker_part.strip(), room)
            if speaker is None:
                return "нет такой колонки"
            _bind_room(ctx, alice_id, room)
            return f"это комната {room} с колонкой {_player_name(ctx, speaker)}"
        room = _nearest(room_target, candidates)
        if room is None:
            return "нет такой комнаты"
        _bind_room(ctx, alice_id, room)
        name = _player_name(ctx, ctx.resolve_player_id(room))
        if name:
            return f"это комната {room} с колонкой {name}"
        return "колонка в комнате еще не выбрана"

    # --- дальше нужна привязанная комната ---
    room = _load_alice_rooms(ctx).get(str(alice_id or ""))
    if room is None:
        return "скажите навыку: это комната и название комнаты"

    # «выбери/включи колонку Y» — комната обязательна, плеер ещё может быть
    # не привязан (в java: selectNewPlayerInRoomByCommand до поиска плеера)
    if _COLONKA_RE.match(cmd):
        speaker = await _bind_player(ctx, _COLONKA_RE.sub("", cmd, count=1), room)
        if speaker is None:
            return "нет такой колонки"
        return f"в комнате {room} выбрана колонка {_player_name(ctx, speaker)}"

    pid = ctx.resolve_player_id(room)
    if not pid:
        return (
            f"колонка в комнате {room} недоступна — проверьте привязку плеера "
            "на странице моста"
        )

    mass = ctx.mass
    if "что играет" in cmd:
        return _voice(await ma_api.whats_playing_text(mass, pid))
    if cmd.startswith(("установи лимит", "установи ограничение")):
        # «установи лимит/ограничение N» → громкость N (владелец 2026-12-12;
        # семантика sa_client volumeLimitSet — лимит = громкость)
        digits = re.findall(r"\d{1,3}", cmd)
        if not digits:
            return "скажите: установи лимит — и число"
        level = max(1, min(100, int(digits[0])))
        return (
            f"лимит громкости {level}"
            if await ma_api.volume_set(mass, pid, level)
            else "не получилось установить громкость"
        )
    if "лимит" in cmd or "ограничение" in cmd or "какая громкость" in cmd:
        # «какой лимит/ограничение» и «какая громкость» → текущая громкость
        return f"громкость {ma_api.player_state(mass, pid).get('volume', 0)}"

    # --- транспорт/группа/тумблеры: единый набор со «Своими командами» станции ---
    if cmd in ("дальше", "следующий"):
        return (
            "следующий трек"
            if await ma_api.next_track(mass, pid)
            else "не получилось"
        )
    if cmd in ("назад", "предыдущий"):
        return (
            "предыдущий трек"
            if await ma_api.previous_track(mass, pid)
            else "не получилось"
        )
    if cmd == "отдельно":
        return (
            "отдельно"
            if await ma_api.ungroup(mass, pid)
            else "не получилось вывести из группы"
        )
    if cmd == "вместе":
        target = None
        for p in mass.players.all_players():
            if p.player_id != pid and ma_api.player_state(mass, p.player_id)["playback"] == "playing":
                target = p.player_id
                break
        if not target:
            return "сейчас ничего не играет — вместе не получится"
        return (
            "вместе"
            if await ma_api.group(mass, pid, target)
            else "не получилось собрать группу"
        )
    if cmd == "повтор":
        on = not ma_api.queue_flags(mass, pid)["repeat"]
        await ma_api.repeat_set(mass, pid, on)
        return "повтор включён" if on else "повтор выключен"
    if cmd == "рандом":
        on = not ma_api.queue_flags(mass, pid)["shuffle"]
        await ma_api.shuffle_set(mass, pid, on)
        return "рандом включён" if on else "рандом выключен"
    if cmd in ("переключи сюда", "переключи музыку сюда"):
        source = None
        for p in mass.players.all_players():
            if p.player_id != pid and ma_api.player_state(mass, p.player_id)["playback"] == "playing":
                source = p.player_id
                break
        if not source:
            return "сейчас ничего не играет — переключать нечего"
        await mass.player_queues.transfer_queue(source, pid, True)
        # остановить другие играющие плееры (правила Excel)
        for p in mass.players.all_players():
            if p.player_id == pid:
                continue
            try:
                await mass.players.cmd_stop(p.player_id)
            except Exception:  # noqa: BLE001
                pass
        return "переключаю сюда"
    if cmd.startswith(("переключи музыку в", "переключи музыку на")):
        tail = re.sub(r"^переключи музыку\s+(?:в|на)?\s*", "", cmd, count=1).strip()
        if not tail:
            return "скажите: переключи музыку в — и название комнаты"
        target = None
        room2 = _nearest(tail, list(ctx.rooms.keys()))
        if room2:
            target = ctx.resolve_player_id(room2)
        if not target:
            for p in mass.players.all_players():
                if tail in (p.name or "").lower():
                    target = p.player_id
                    break
        if not target:
            return f"нет такой комнаты или колонки ({tail})"
        source = None
        for p in mass.players.all_players():
            if p.player_id != target and ma_api.player_state(mass, p.player_id)["playback"] == "playing":
                source = p.player_id
                break
        if not source:
            return "сейчас ничего не играет — переносить нечего"
        await mass.player_queues.transfer_queue(source, target, True)
        # остановить другие играющие плееры (правила Excel)
        for p in mass.players.all_players():
            if p.player_id != target:
                try:
                    await mass.players.cmd_stop(p.player_id)
                except Exception:  # noqa: BLE001
                    pass
        return f"переключаю музыку в {tail}"

    if cmd.startswith(("включи избранное", "включить избранное",
                       "включи канал", "включить канал")):
        query = re.sub(
            r"^(?:избранное|канал)\S*\s*",
            "",
            _VKL_RE.sub("", cmd, count=1),
            count=1,
        ).strip()
        if not query:
            return "скажите название канала"
        return _voice(await ma_api.favorite_name_play(mass, pid, query))

    if cmd.startswith(("включи радио", "включить радио")):
        # единый набор со «Своими командами» (/cmd radio_station)
        query = re.sub(r"^(?:включи|включить)\s+радио\s*", "", cmd, count=1).strip()
        if not query:
            return "скажите название радиостанции"
        return _voice(await ma_api.radio_search_play(mass, pid, query))

    if cmd.startswith(("спотифай", "спотифай альбом", "спотифай трек", "спотифай плейлист")):
        # «спотифай X» / «спотифай альбом|трек|плейлист X» — единый набор
        # со «Своими командами» (владелец 2026-12-12)
        tail = re.sub(r"^(?:спотифай)\s*", "", cmd, count=1).strip()
        if not tail:
            return "скажите название для поиска"
        for kind, media_type in (("альбом", "album"), ("трек", "track"),
                                 ("плейлист", "playlist")):
            if tail.startswith(kind + " "):
                tail = tail[len(kind) + 1:].strip()
                return _voice(await ma_api.search_first_play(mass, pid, tail, media_type, kind))
        return _voice(await ma_api.artist_top_tracks_play(mass, pid, tail))

    if cmd.startswith(("включи радио", "включить радио")):
        # единый набор со «Своими командами» (/cmd radio_station)
        query = re.sub(r"^(?:включи|включить)\s+радио\s*", "", cmd, count=1).strip()
        if not query:
            return "скажите название радиостанции"
        return _voice(await ma_api.radio_search_play(mass, pid, query))

    for kind, media_type in (("альбом", "album"), ("трек", "track"),
                             ("плейлист", "playlist")):
        if re.match(rf"^\s*(?:включи|включить)\s+{kind}\S*\s+", cmd):
            query = re.sub(
                rf"^{kind}\S*\s*", "", _VKL_RE.sub("", cmd, count=1), count=1
            ).strip()
            if not query:
                return f"скажите название {kind}а"
            return _voice(
                await ma_api.search_first_play(mass, pid, query, media_type, kind)
            )

    if cmd.startswith(("найди файл", "найти файл")):
        # «найди файл(ы) (на диске) X» (пункт 3 бэклога) — РАНЬШЕ generic «найди»
        query = re.sub(
            r"^\s*(?:найди|найти)\s+(?:файл\w*)(?:\s+(?:на\s+)?диск\w*)?(?:\s+|$)",
            "",
            cmd,
            count=1,
        ).strip()
        if not query:
            return "скажите, какой файл найти"
        return _voice(await ma_api.find_file_play(mass, pid, query))

    if cmd.startswith(("найди", "найти")):
        # «найди X» / «найти X» — тот же артист-флоу, что «включи X»
        # (поиск по всей библиотеке MA; «найди файл» разобран веткой выше)
        query = re.sub(r"^\s*(?:найди|найти)(?:\s+|$)", "", cmd, count=1).strip()
        if not query:
            return "скажите, кого найти"
        return _voice(await ma_api.artist_top_tracks_play(mass, pid, query))

    if cmd.startswith(("включи", "включить")):
        query = _VKL_RE.sub("", cmd, count=1).strip()
        if not query:
            return "скажите, что включить"
        return _voice(await ma_api.artist_top_tracks_play(mass, pid, query))

    return "я не поняла команду"


async def handle_alice(envelope: dict[str, Any], ctx) -> dict[str, Any]:
    """Конверт облака (path=/alice) → ответ в формате Диалогов.

    Отвечает ВСЕГДА (и при исключении — FALLBACK_TEXT): None → облако держит
    future 10с → Яндекс получает client timeout («навык не отвечает»).
    """
    correlation_id = str(envelope.get("correlationId", ""))
    request = envelope.get("request") or {}
    body_text = request.get("body") or ""
    try:
        body = json.loads(body_text) if isinstance(body_text, str) else dict(body_text)
    except (TypeError, ValueError):
        body = {}
    command = _find_value(body, "command")
    alice_id = _find_value(body, "application_id")
    cmd_l = str(command or "").strip().lower()
    # журнал истории запросов — только поисковые фразы навыка («включи …»)
    want_log = bool(re.search(r"(?:включи|включить|избранное|радио|потифай|спотифай)", cmd_l))
    if want_log:
        room = _load_alice_rooms(ctx).get(str(alice_id or ""), "—")
        requests_log.log_request(f"[{room}] {cmd_l}")
    try:
        text = await process_command(ctx, alice_id, command)
    except Exception:  # noqa: BLE001 — релей должен переживать всё
        LOGGER.exception("alice: обработка не удалась")
        text = FALLBACK_TEXT
    if not text:
        text = FALLBACK_TEXT
    if want_log:
        requests_log.log_result(text)
    LOGGER.info("alice ANSWER: %s", text)
    return {
        "correlationId": correlation_id,
        "response": {"text": text, "end_session": True},
        "version": "1.0",
    }


# публичное имя для yandex_handler (кнопка «Что играет» → voice_say станции)
load_alice_rooms = _load_alice_rooms


