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
- «что играет», «(установи) лимит/ограничение/громкость N»
  (= громкость N), «какой лимит» — ответ;
- «(включи) избранное/канал X» → ma_api.favorite_name_play;
  «(включи) радио X» → ma_api.radio_search_play; «включи альбом/
  трек/плейлист X» → ma_api.search_first_play; «включи X» →
  ma_api.artist_top_tracks_play (топ-треки артиста);
  «(найди | файл | диск) [вид] X» → ma_api.find_media_play
  (поиск только на дисках, фолбэк — глобальная библиотека MA).
- без привязки комнаты: «скажите навыку: это комната и название комнаты».

Имена комнат/колонок — фаззи (difflib.get_close_matches; в sa_client был
Levenstein). Ответ ВСЕГДА текст (ошибка → «произошла ошибка, попробуйте
позже») — None недопустим: облако вернёт Яндексу client timeout.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import re
from typing import Any

try:
    from . import ma_api
    from . import requests_log
    from .config import KNOWN_ROOMS, channel_source
except ImportError:  # standalone-загрузка модуля по файлу (tests, local_run)
    import ma_api  # type: ignore[no-redef]
    import requests_log  # type: ignore[no-redef]
    try:
        from config import KNOWN_ROOMS, channel_source  # type: ignore[no-redef]
    except ImportError:
        KNOWN_ROOMS = ["Душ", "Улица", "Спальня", "Гостиная", "Гараж", "Веранда"]

        def channel_source(value: str | None) -> str:  # type: ignore[misc]
            return "shortcuts" if value == "shortcuts" else "favorite_radios"

LOGGER = logging.getLogger(__name__)

# RAW-ключ конфига провайдера: JSON {"<application_id>": "Комната"}.
# Без ConfigEntry — значение читается/пишется raw-путём (см. докстринг).
ALICE_ROOMS_KEY = "alice_rooms"

# запасной текст, если обработка упала (CloudClient.java:222 sa_client)
FALLBACK_TEXT = "произошла ошибка, попробуйте позже"

# мгновенный ответ на медленные Spotify-ветки (артист/альбом/трек/плейлист,
# найди/файл/диск): Яндекс ждёт ответ вебхука ~5 с, а поиск+старт AirPlay
# шли до 13 с (MORGENSHTERN 15.12: 13.2 с → client timeout, Алиса отвечала
# невпопад). Ответ уходит сразу, поиск/включение — фоновой задачей (владелец:
# «давай сразу отдавать короткий ответ „включаю Spotify“, не дожидаясь»).
BG_SEARCH_TEXT = "включаю Spotify"
# диск/найди/файл — поиск по файлам на дисках: свой мгновенный ответ
# (владелец 15.12: «ответ должен быть „включаю файлы с диска“»)
BG_FIND_TEXT = "включаю файлы с диска"


def _spawn_bg_search(coro) -> None:
    """Запустить поиск/включение в фоне; результат — только в лог."""

    async def _run() -> None:
        ma_api.cmd_begin()
        try:
            res = await coro
            LOGGER.info("alice BG search result: %s", res)
        except Exception as exc:  # noqa: BLE001 — фоновая задача всё логирует
            LOGGER.warning("alice BG search failed: %s", exc)
        finally:
            ma_api.cmd_end()

    asyncio.create_task(_run(), name="alice_bg_search")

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
    """Ближайшее имя: транслит RU→EN + без пунктуации + подстрока/фаззи.

    Как матчинг избранного в ma_api (владелец 15.12: «радиотехника» не
    находила плеер Radiotechnika — кириллица против латиницы). Скор:
    подстрока = 1.0, иначе лучшее скользящее окно difflib; порог 0.8.
    cutoff сохранён в сигнатуре для совместимости, не используется.
    """
    wanted = (target or "").strip().strip('"')
    if not wanted:
        return None
    sq = ma_api._fav_squeeze(wanted)
    if not sq:
        return None
    best_name, best_score = None, 0.0
    seen: set[str] = set()
    for candidate in candidates:
        cand = str(candidate).strip()
        key = cand.lower()
        if key in seen:
            continue
        seen.add(key)
        sn = ma_api._fav_squeeze(cand)
        if not sn:
            continue
        score = 1.0 if sq in sn else 0.0
        if score < 1.0 and len(sq) >= 5:
            best = 0.0
            for w in (len(sq) - 1, len(sq), len(sq) + 1):
                if w < 5:
                    continue
                for i in range(max(1, len(sn) - w + 1)):
                    r = difflib.SequenceMatcher(None, sq, sn[i:i + w]).ratio()
                    if r > best:
                        best = r
            score = best
        if score > best_score:
            best_name, best_score = cand, score
    return best_name if best_score >= 0.8 else None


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


async def process_command(ctx, alice_id: str | None, command: str | None,
                          room_override: str | None = None) -> str:
    """Выполнить команду навыка, вернуть ТЕКСТ для Алисы (как в sa_client).
    room_override — явная комната для /cmd voice (Tasker шлёт player=/room=
    в запросе); без неё комната берётся из привязки alice_id."""
    if command is None:
        # поля command нет вообще (мусорное тело) — java: command == null
        return "я не поняла команду"
    cmd = str(command).strip().lower()
    # слитное произношение: Яндекс кладёт активацию в текст команды
    # («скажи раз 2 переключи музыку в душ») — срезаем префикс навыка
    stripped = re.sub(r"^(?:скажи\s+)?раз\s*(?:2|два|две)\s+", "", cmd).strip()
    if stripped:
        cmd = stripped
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
    # v1.0.6: room_override (для /cmd voice от Tasker) перекрывает привязку
    room = room_override or _load_alice_rooms(ctx).get(str(alice_id or ""))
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

    if cmd in ("включи музыку", "включить музыку", "музыку"):
        # паритет turnOnMusic sa_client / УДЯ on=True: группа-если-играет /
        # время-громкость / своя очередь или первое из избранного
        ok = await ctx.do_command(room, "on", True, False)
        return "включаю" if ok else "не получилось включить музыку"
    if cmd in ("выключи музыку", "выключить музыку"):
        # выключение = СТОП (спецификация 2026-12-14)
        ok = await ctx.do_command(room, "on", False, False)
        return "выключаю" if ok else "не получилось выключить музыку"

    mass = ctx.mass
    if "что играет" in cmd:
        # ЕДИНЫЙ текст (владелец 18.12): по привязанной комнате —
        # играет/не играет + громкость + «еще играет …»
        return _voice(await ma_api.whats_playing_report(mass, pid, _player_name(ctx, pid) or room))
    _limit_m = re.match(
        r"^(?:установи\s+)?(?:лимит\w*|ограничени\w*|громкость\w*)\s*(\d{1,3})$",
        cmd,
    )
    if _limit_m:
        # «(установи) лимит/ограничение/громкость N» → громкость N (Excel
        # «лимит N»: варианты «(громкости)» тоже принимаем; лимит = громкость)
        level = max(1, min(100, int(_limit_m.group(1))))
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
    if cmd == "повтор":
        on = not ma_api.queue_flags(mass, pid)["repeat"]
        await ma_api.repeat_set(mass, pid, on)
        return "повтор включён" if on else "повтор выключен"
    if cmd == "рандом":
        on = not ma_api.queue_flags(mass, pid)["shuffle"]
        await ma_api.shuffle_set(mass, pid, on)
        return "рандом включён" if on else "рандом выключен"
    if cmd in ("переключи сюда", "переключи музыку сюда"):
        # transfer на AirPlay идёт 5..9 с — Яндекс не дождётся (как со
        # Spotify, владелец 15.12): отвечаем сразу, переключение в фоне
        _spawn_bg_search(ma_api.switch_here(mass, ctx, room))
        return "Переключаю"
    # «переключи музыку в/на X» + алиасы «переключи в/на X» (без слова
    # «музыку»: Яндекс часто забирает «переключи музыку» своим встроенным
    # интентом next-трека и НЕ запускает навык — владелец 15.12)
    m_sw = re.match(r"^переключи(?:\s+музыку)?\s+(?:в|на)\s+(.+)$", cmd)
    if m_sw:
        tail = m_sw.group(1).strip()
        if not tail:
            return "скажите: переключи музыку в — и название комнаты"
        _spawn_bg_search(ma_api.switch_here(mass, ctx, tail))
        return "Переключаю"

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
        src = channel_source(str(getattr(ctx.provider, "channel_source", None) or ""))
        return _voice(await ma_api.favorite_name_play(mass, pid, query, source=src))

    if cmd.startswith("избранное"):
        # «(включи) избранное X» — «включи» необязательно (Excel таблицы команд)
        query = re.sub(r"^избранное\s*", "", cmd, count=1).strip()
        if not query:
            return "скажите название канала"
        return _voice(await ma_api.favorite_name_play(mass, pid, query))

    if cmd.startswith(("включи радио", "включить радио")):
        # единый набор со «Своими командами» (/cmd radio_station)
        query = re.sub(r"^(?:включи|включить)\s+радио\s*", "", cmd, count=1).strip()
        if not query:
            return "скажите название радиостанции"
        return _voice(await ma_api.radio_search_play(mass, pid, query))

    if cmd.startswith("радио"):
        # «(включи) радио X» — «включи» необязательно (Excel таблицы команд)
        query = re.sub(r"^радио\s*", "", cmd, count=1).strip()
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
            _spawn_bg_search(ma_api.search_first_play(mass, pid, query, media_type, kind))
            return BG_SEARCH_TEXT

    if cmd.startswith(("найди", "найти", "файл", "диск")):
        # «(найди | файл | диск) [вид] X» — единый поиск Excel таблицы:
        # ТОЛЬКО на дисках, фолбэк — глобально в библиотеке MA; вид — слово
        # «альбом/трек/плейлист», bare = исполнитель («файл …» → трек).
        # Триггеры/вид разбирает ma_api.find_media_play (cmd идёт как есть).
        prompt = ma_api.find_media_prompt(
            cmd, default_media="track" if "файл" in cmd else "artist"
        )
        if prompt:
            return prompt
        _spawn_bg_search(ma_api.find_media_play(
            mass, pid, cmd,
            default_media="track" if "файл" in cmd else "artist",
        ))
        return BG_FIND_TEXT

    if cmd.startswith(("включи", "включить")):
        query = _VKL_RE.sub("", cmd, count=1).strip()
        if not query:
            return "скажите, что включить"
        _spawn_bg_search(ma_api.artist_top_tracks_play(mass, pid, query))
        return BG_SEARCH_TEXT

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
    want_log = bool(re.search(
        r"(?:включи|включить|избранное|радио|потифай|спотифай|переключи)", cmd_l
    ))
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
    room = _load_alice_rooms(ctx).get(str(alice_id or ""), "—")
    try:
        requests_log.log_event("razdva", f"[{room}] {cmd_l}", text)
    except Exception:  # noqa: BLE001 — журнал не ломает навык
        pass
    LOGGER.info("alice ANSWER: %s", text)
    return {
        "correlationId": correlation_id,
        # владелец 2026-12-14: удержание диалога НЕ требуется — сессия
        # закрывается после каждой команды (end_session всегда true);
        # каждая команда заново: «Алиса, скажи раз два, …»
        "response": {"text": text, "end_session": True},
        "version": "1.0",
    }


# публичное имя для yandex_handler (кнопка «Что играет» → voice_say станции)
load_alice_rooms = _load_alice_rooms


