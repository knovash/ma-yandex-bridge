"""Обработка УДЯ-запросов Яндекса (M2) + навык «Раз Два» (/alice).

Пути из облака (sa_server пересылает as-is):
- POST /alice, /alice/**          → навык «Раз Два» (alice_handler): текст команды
  → действие на MA, ответ в формате Диалогов {"response":{"text",…}}, порт
  HandleVoiceAlice sa_client
- GET  /v1.0/user/devices        → список устройств ma_client (его комнаты):
  устройства «музыка» + кнопки-действия rooms с включённым флагом «Действия»
  (паритет ProviderUserDevices.createButtonsInAllRooms sa_client)
- POST /v1.0/user/devices/query  → состояния (volume, on; кнопки: on, у
  Повтор/Рандом — из очереди MA) ТОЛЬКО объявленные capabilities (паритет с
  прод-sa_client), request_id — эхо X-Request-Id (релей шлёт заголовки
  строкой-дампом «name=[v]» — чистим скобки, иначе Яндекс может отбросить
  ответ целиком и состояния в УДЯ не обновятся)
- POST /v1.0/user/devices/action → команды (volume_set, channel next/prev,
  on_off) и кнопки-действия (паритет ProviderAction.RunOtherDevice:
  Переключи сюда/Дальше/Назад/Отдельно/Вместе/Повтор/Рандом исполняются,
  Что играет — NOT_SUPPORTED_IN_CURRENT_MODE)
- DELETE/POST /v1.0/user/unlink  → сброс состояния ma_client

Структура устройства «музыка» повторяет sa_client (прод .131):
devices.types.media_device.receiver + range(volume 1-100) + range(channel
1-200: «канал N» — N-я запись источника (Shortcuts/Favorite), relative ±1 —
листание источника) + on_off. /query возвращает последний сыгранный канал
комнаты (ctx.current_channel, дефолт 1).
Кнопка = devices.types.other + on_off с детерминированным id (device_ids.
action_device_id: seed «действие|uid|room|имя») — sa_client плодил randomUUID
в devices.json, ma_client вычисляет id без таблицы и без дублей.
Ответ: {"correlationId": ..., "request_id": ..., "payload": {...}} —
correlationId сверху нужен облаку для матчинга, Яндекс остальные поля
игнорирует/берёт свои.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import TYPE_CHECKING, Any

try:
    from .context import BridgeContext
except ImportError:  # standalone-загрузка модуля по файлу (scripts/local_run.py)
    from context import BridgeContext  # type: ignore[no-redef]

try:
    from .config import BUTTONS_UNSUPPORTED
except ImportError:  # standalone-загрузка по файлу
    try:
        from config import BUTTONS_UNSUPPORTED  # type: ignore[no-redef]
    except ImportError:  # пофайловая загрузка без sys.path (tests)
        import importlib.util
        import sys as _sys
        from pathlib import Path as _Path

        _cfg_mod = _sys.modules.get("bridge_config")
        if _cfg_mod is None:
            _cfg_spec = importlib.util.spec_from_file_location(
                "bridge_config_yh", _Path(__file__).with_name("config.py")
            )
            _cfg_mod = importlib.util.module_from_spec(_cfg_spec)
            _sys.modules["bridge_config_yh"] = _cfg_mod
            _cfg_spec.loader.exec_module(_cfg_mod)
        BUTTONS_UNSUPPORTED = _cfg_mod.BUTTONS_UNSUPPORTED  # type: ignore[attr-defined]

def _load_bridge_module(short: str, mod_key: str):
    """Соседний модуль bridge: пакет → plain import → пофайлово (без sys.path,
    как грузится config выше — tests/test_yandex_handler.py грузит файл по пути)."""
    import importlib.util
    import sys as _sys
    from pathlib import Path as _Path

    mod = _sys.modules.get(mod_key)
    if mod is not None:
        return mod
    spec = importlib.util.spec_from_file_location(
        mod_key, _Path(__file__).with_name(f"{short}.py")
    )
    mod = importlib.util.module_from_spec(spec)
    _sys.modules[mod_key] = mod
    spec.loader.exec_module(mod)
    return mod


try:
    from . import ma_api as ma_api  # type: ignore[no-redef]
    from . import alice_say as alice_say  # type: ignore[no-redef]
except ImportError:  # standalone-загрузка по файлу
    try:
        import ma_api as ma_api  # type: ignore[no-redef]
        import alice_say as alice_say  # type: ignore[no-redef]
    except ImportError:  # пофайловая загрузка без sys.path (tests)
        ma_api = _load_bridge_module("ma_api", "bridge_ma_api_yh")
        alice_say = _load_bridge_module("alice_say", "bridge_alice_say_yh")

LOGGER = logging.getLogger(__name__)

# журнал действий (УДЯ-события); харнессы без sys.path — None
try:
    from . import requests_log as _requests_log
except ImportError:
    try:
        import requests_log as _requests_log  # type: ignore[no-redef]
    except ImportError:
        _requests_log = None  # type: ignore[no-redef]


def _alice_id_for_room(ctx, room: str) -> str | None:
    """alice-id станции, привязанной к комнате (RAW-ключ alice_rooms — карта
    «это комната …» навыка «раз два»; формат/чтение как в alice_handler)."""
    raw: Any = None
    provider = getattr(ctx, "provider", None)
    if provider is not None:
        try:
            raw = ctx.mass.config.get_raw_provider_config_value(
                provider.instance_id, "alice_rooms"
            )
        except Exception:  # noqa: BLE001 — конфиг недоступен
            raw = None
    if raw is None:
        raw = getattr(ctx, "_alice_rooms_raw", None)
    try:
        mapping = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:  # noqa: BLE001 — битый json
        mapping = {}
    return next((a for a, r in dict(mapping).items() if r == room), None)


async def _whats_say_prepare(ctx, room: str) -> tuple[str, str] | None:
    """Локальная (быстрая) подготовка кнопки «Что играет»: ЕДИНЫЙ текст
    «что играет» (whats_playing_report, владелец 18.12) по привязанной
    комнате → текст статуса → станция с aliceId.
    None = нет привязанной станции → NOT_SUPPORTED сразу.
    «Ничего не играет» — тоже озвучивается (кнопка отвечает всегда).

    Сеть (сам voice_say) сюда не входит — она уходит в фон (пункт 1 анализа
    2026-12-12: ответ УДЯ не ждёт озвучку)."""
    resolver = getattr(ctx, "resolve_player_id", None)
    pid = None
    if callable(resolver):
        try:
            pid = resolver(room)
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("whats_say: resolve %s failed: %s", room, exc)
    pname = ""
    if pid and getattr(ctx, "mass", None):
        try:
            pl = ctx.mass.players.get_player(pid)
            pname = str(getattr(pl, "name", "") or "") if pl else ""
        except Exception:  # noqa: BLE001
            pname = ""
    text = str(
        await ma_api.whats_playing_report(getattr(ctx, "mass", None), pid, pname or room)
        or ""
    ).strip()
    if text.startswith("MA: "):
        text = text[len("MA: "):]
    if not text or text.startswith(("ERROR", "плеер недоступен")):
        return None
    alice = None
    try:
        cookies = alice_say._cookies(ctx)
        alice = await alice_say.station_device_id_for_room(cookies, room)
    except Exception:  # noqa: BLE001 — cookies/сеть: фолбэк на старый alice_id
        alice = None
    if not alice:
        # резолв УДЯ-id станции: RAW voice_map (комнаты пользователя)
        # → дефолт (комнаты владельца)
        alice = alice_say.voice_room_id(ctx, room)
    if not alice:
        alice = _alice_id_for_room(ctx, room)
    if not alice:
        return None
    return alice, text

DEVICE_TYPE = "devices.types.media_device.receiver"
DEVICE_NAME = "музыка"
ACTION_DEVICE_TYPE = "devices.types.other"
# кнопки, чей on_off отражает реальное состояние (sa_client setResultDoneAndState
# device, stateForRun); остальные одноразовые — всегда возвращают false
STATEFUL_BUTTONS = ("Повтор", "Рандом")

# Фон /action (паттерн ProviderAction sa_client: «асинхронное выполнение
# действий с устройствами. ответ в Алису уже отправлен» — CompletableFuture.
# runAsync). Ссылки на задачи держим, чтобы GC не прибил до выполнения.
_DEFERRED_TASKS: set = set()


def drain_deferred() -> list:
    """Забрать фоновые задачи /action (тесты: дождаться их в том же loop)."""
    tasks = list(_DEFERRED_TASKS)
    _DEFERRED_TASKS.clear()
    return tasks


async def _run_deferred(ctx, cmds: list) -> None:
    """Фоновое ПОСЛЕДОВАТЕЛЬНОЕ выполнение команд /action (порядок сохранён)."""
    ma_api.cmd_begin()
    try:
        for cmd in cmds:
            try:
                res = await cmd
                LOGGER.info("УДЯ action (фон): %s", res)
            except Exception as exc:  # noqa: BLE001 — фон переживает всё
                LOGGER.warning("УДЯ action (фон): команда не выполнена: %s", exc)
    finally:
        ma_api.cmd_end()


async def handle_envelope(envelope: dict[str, Any], ctx: BridgeContext) -> dict[str, Any] | None:
    """Маршрут запроса Яндекса → ответ (или None — облако вернёт Яндексу таймаут)."""
    request = envelope.get("request") or {}
    method = str(request.get("method", "")).upper()
    path = str(request.get("path", ""))
    body_text = request.get("body") or "{}"
    try:
        body = json.loads(body_text) if isinstance(body_text, str) else dict(body_text)
    except (ValueError, TypeError):
        body = {}
    request_id = _request_id(request.get("headers"))
    correlation_id = str(envelope.get("correlationId", ""))

    LOGGER.info("УДЯ %s %s (request_id=%s)", method, path, request_id)

    if path.startswith("/alice"):
        # Навык «Раз Два» (Яндекс.Диалоги, вебхук sa_server /alice → релей в WS):
        # ответ в ФОРМАТЕ ДИАЛОГОВ с correlationId сверху (не УДЯ request_id),
        # см. alice_handler.handle_alice (порт HandleVoiceAlice sa_client).
        try:
            from .alice_handler import handle_alice
        except ImportError:  # standalone-загрузка по файлу (tests, local_run)
            from alice_handler import handle_alice  # type: ignore[no-redef]
        return await handle_alice(envelope, ctx)

    if path == "/v1.0/user/devices":
        response = await _user_devices(ctx, request_id)
    elif path == "/v1.0/user/devices/query":
        response = await _query(request_id, body, ctx)
    elif path == "/v1.0/user/devices/action":
        response = await _action(request_id, body, ctx)
    elif "/unlink" in path:
        LOGGER.info("УДЯ unlink: сброс состояния ma_client")
        return None
    else:
        LOGGER.debug("УДЯ путь вне маршрута: %s %s", method, path)
        return None

    response["correlationId"] = correlation_id
    return response


# --- /user/devices: список устройств ma_client -------------------------------


def _device_json(ctx: BridgeContext, room: str) -> dict[str, Any]:
    """Устройство «Музыка» комнаты — структура идентична sa_client (прод)."""
    return {
        "id": ctx.device_id(room),
        "name": DEVICE_NAME,
        "room": room,
        "type": DEVICE_TYPE,
        "capabilities": [
            {
                "type": "devices.capabilities.range",
                "retrievable": True,
                "reportable": True,
                "parameters": {
                    "instance": "volume",
                    "range": {"max": 100, "min": 1, "precision": 1},
                    "random_access": True,
                },
            },
            {
                "type": "devices.capabilities.range",
                "retrievable": True,
                "reportable": True,
                "parameters": {
                    "instance": "channel",
                    "range": {"max": 200, "min": 1, "precision": 1},
                    "random_access": True,
                },
            },
            {
                "type": "devices.capabilities.on_off",
                "retrievable": True,
                "reportable": True,
                "parameters": {"instance": "on", "random_access": False},
            },
        ],
        "properties": [],
    }


def _action_device_json(ctx: BridgeContext, room: str, name: str) -> dict[str, Any]:
    """Кнопка-действие комнаты.

    Одноразовые (Дальше/Назад/Переключи сюда/Что играет) — как кнопки-скрипты
    ХА (владелец 15.12): retrievable=false, reportable=false, state=null —
    приложение всегда считает их выключенными и каждый тап шлёт on=true
    (кнопка, а не переключатель; раньше retrievable=true кэшировало состояние
    и второй тап шёл on=false — no-op).
    Повтор/Рандом — настоящие переключатели: retrievable/reportable, /query
    отражает реальное состояние очереди MA (repeat/shuffle).
    """
    stateful = name in STATEFUL_BUTTONS
    cap: dict[str, Any] = {
        "type": "devices.capabilities.on_off",
        "retrievable": stateful,
        "reportable": stateful,
    }
    if stateful:
        cap["parameters"] = {"instance": "on", "random_access": False}
    else:
        cap["parameters"] = {"split": False}
        cap["state"] = None
    return {
        "id": ctx.action_device_id(room, name),
        "name": name,
        "room": room,
        "type": ACTION_DEVICE_TYPE,
        "capabilities": [cap],
        "properties": [],
    }


async def _user_devices(ctx: BridgeContext, request_id: str | None = None) -> dict[str, Any]:
    """Список устройств ma_client — только его комнаты.

    payload.user_id ОБЯЗАТЕЛЕН по спеке УДЯ: без него приложение Яндекса
    отвечает «Не удалось обновить список устройств» (регрессия 10.12.2026;
    прод-sa_client всегда слал user_id — ProviderUserDevices.java:42).
    Плюс кнопки-действия комнат с включённым флагом «Действия» у плеера
    (паритет smartHome.createButtonsInAllRooms(roomsWithButtons) sa_client).
    """
    devices = [_device_json(ctx, room) for room in ctx.rooms]
    buttons = ctx.enabled_buttons()
    action_rooms = ctx.rooms_with_actions()
    for room in ctx.rooms:
        if room in action_rooms:
            devices.extend(_action_device_json(ctx, room, name) for name in buttons)
    LOGGER.info(
        "УДЯ /user/devices: %d устройств (%s); кнопки в комнатах %s (%s)",
        len(devices), ", ".join(ctx.rooms), ", ".join(sorted(action_rooms)) or "нет",
        ", ".join(buttons) or "нет",
    )
    # uid — РАНТАЙМ: provider.id_gen_uid обновляется «Логином в яндекс»
    # (phrases._apply_auth) без рестарта; ctx.uid заморожен при init.
    # Регрессия .131 2026-12-13: логин novash-test на свежем провайдере —
    # user_id остался пустым → УДЯ «Не удалось обновить список устройств».
    uid = getattr(getattr(ctx, "provider", None), "id_gen_uid", None) or ctx.uid
    return {
        "request_id": request_id,
        "payload": {"user_id": str(uid), "devices": devices},
    }


# --- /query и /action -----------------------------------------------------------
# (см. ниже: _query, _action, _request_id)


async def _query(request_id: str | None, body: dict[str, Any], ctx: BridgeContext) -> dict[str, Any]:
    """Состояния запрошенных устройств (id → комната → ctx.get_state)."""
    out: list[dict[str, Any]] = []
    # УДЯ /query шлёт тело БЕЗ обёртки payload: {"devices": [{"id": "..."}]},
    # в отличие от /action (там {"payload": {...}}). До 10.12.2026 читали только
    # payload → список всегда пустой → ответ devices: [] и УДЯ держала устаревшие
    # on/volume (подтверждено логом amvera 16:53: POST /query → devices: []).
    for dev in body.get("devices") or (body.get("payload") or {}).get("devices") or []:
        dev_id = dev.get("id")
        room = ctx.room_by_device_id(dev_id)
        if room is None:
            # не «музыка» → кнопка-действие? (id вычисляется из комнат/кнопок)
            action = ctx.action_devices().get(dev_id)
            if action is None:
                LOGGER.warning("УДЯ query: неизвестный id %s", dev_id)
                continue
            btn_room, button = action
            on = bool(await ctx.action_state(btn_room, button))
            LOGGER.info("УДЯ query кнопка «%s» [%s]: on=%s", button, btn_room, on)
            if button in STATEFUL_BUTTONS:
                cap_q = {
                    "type": "devices.capabilities.on_off",
                    "state": {"instance": "on", "value": on},
                }
            else:
                # одноразовые объявлены state=null (как кнопки-скрипты ХА)
                cap_q = {"type": "devices.capabilities.on_off", "state": None}
            out.append(
                {
                    "id": dev_id,
                    "capabilities": [cap_q],
                }
            )
            continue
        state = await ctx.get_state(room)
        playing = state.get("playback") == "playing"
        LOGGER.info(
            "УДЯ query %s: on=%s volume=%s playback=%s",
            room, playing, state.get("volume"), state.get("playback"),
        )
        # паритет с прод-sa_client: возвращаем ТОЛЬКО объявленные в списке
        # устройств capabilities (on_off, volume, channel); необъявленный
        # toggle-pause Яндекс игнорирует/может отбросить весь ответ
        out.append(
            {
                "id": dev_id,
                "capabilities": [
                    {
                        "type": "devices.capabilities.on_off",
                        "state": {"instance": "on", "value": playing},
                    },
                    {
                        "type": "devices.capabilities.range",
                        "state": {"instance": "volume", "value": state["volume"]},
                    },
                    {
                        "type": "devices.capabilities.range",
                        "state": {"instance": "channel", "value": ctx.current_channel(room)},
                    },
                ],
            }
        )
    return {"request_id": request_id, "payload": {"devices": out}}


async def _action(request_id: str | None, body: dict[str, Any], ctx: BridgeContext) -> dict[str, Any]:
    """Команды УДЯ → мгновенный ответ УДЯ, команды — в фоновой задаче.

    Паттерн ProviderAction sa_client (строки 129-139: «асинхронное выполнение
    действий с устройствами. ответ в Алису уже отправлен», CompletableFuture.
    runAsync): DONE/NOT_SUPPORTED решается по локальным данным, сами команды
    выполняются фоновой задачей последовательно (порядок сохранён).
    Неизвестный id / неподдерживаемая кнопка / «Что играет» без станции —
    ERROR/NOT_SUPPORTED сразу, как раньше.
    """
    out: list[dict[str, Any]] = []
    cmds: list = []
    action_map = ctx.action_devices()
    action_descs: list[str] = []
    try:
        LOGGER.info(
            "УДЯ action payload: %s",
            json.dumps(body.get("payload") or {}, ensure_ascii=False)[:300],
        )
    except Exception:  # noqa: BLE001 — диагностика не ломает УДЯ
        pass
    for dev in (body.get("payload") or {}).get("devices") or []:
        dev_id = dev.get("id")
        room = ctx.room_by_device_id(dev_id)
        button = None
        if room is None:
            hit = action_map.get(dev_id)
            if hit is not None:
                room, button = hit
        dev_label = room or (f"кнопка «{button}»" if button else (dev_id or "?"))
        cap_descs: list[str] = []
        caps_out = []
        for cap in dev.get("capabilities") or []:
            cap_type = cap.get("type")
            state = cap.get("state") or {}
            instance = state.get("instance")
            value = state.get("value")
            relative = bool(state.get("relative", False))

            unsupported = False
            if room is None:
                LOGGER.warning("УДЯ action: неизвестный id %s", dev_id)
            elif button is not None:
                # кнопка-действие: паритет ProviderAction.RunOtherDevice sa_client
                if cap_type == "devices.capabilities.on_off":
                    on = bool(value)
                    if button == "Что играет":
                        # озвучка на ЛЮБОЕ значение on_off (владелец 15.12)
                        # локальная подготовка сразу (нет станции/плеера →
                        # NOT_SUPPORTED как раньше), озвучка — в фоне
                        prep = await _whats_say_prepare(ctx, room)
                        if prep is None:
                            unsupported = True
                        else:
                            cmds.append(alice_say.voice_say(ctx, prep[0], prep[1]))
                    elif button in BUTTONS_UNSUPPORTED:
                        unsupported = True
                    else:
                        # одноразовые кнопки объявлены state=null (ХА-стиль):
                        # Яндекс для голосового «дальше» чередует true/false
                        # (тогглер) — исполняем на ЛЮБОЕ значение (владелец 15.12)
                        cmds.append(ctx.do_action(room, button, on))
                else:
                    unsupported = True
            elif cap_type == "devices.capabilities.range" and instance == "volume":
                cmds.append(ctx.do_command(room, "volume", value, relative))
            elif cap_type == "devices.capabilities.range" and instance == "channel":
                cmds.append(ctx.do_command(room, "channel", value, relative))
            elif cap_type == "devices.capabilities.on_off":
                cmds.append(ctx.do_command(room, "on", value, relative))
            elif cap_type == "devices.capabilities.toggle":
                cmds.append(ctx.do_command(room, "pause", value, relative))
            else:
                unsupported = True
            cap_descs.append(
                f"{button or (instance or cap_type)}="
                + ("-" if value is None else str(value))
                + (" (относительно)" if relative else "")
                + (" (не поддержано)" if unsupported else "")
            )

            if unsupported:
                # как sa_client для неподдерживаемого: NOT_SUPPORTED_IN_CURRENT_MODE
                state_value = None
                result = {
                    "status": "ERROR",
                    "error_code": "NOT_SUPPORTED_IN_CURRENT_MODE",
                    "error_message": "Действие пока не поддерживается ma_client",
                }
            elif room is None:
                state_value = None
                result = {
                    "status": "ERROR",
                    "error_code": "DEVICE_UNREACHABLE",
                    "error_message": "комната не принадлежит ma_client",
                }
            else:
                # кнопки Повтор/Рандом отражают запрошенное состояние,
                # одноразовые кнопки всегда «выкл» (паритет
                # setResultDoneAndState(device, false)), остальное — echo value
                if button is not None:
                    state_value = bool(value) if button in STATEFUL_BUTTONS else None
                else:
                    state_value = value
                result = {"status": "DONE", "error_code": None, "error_message": None}
            state_out: dict[str, Any] = {"instance": instance}
            if state_value is not None:
                state_out["value"] = state_value
            state_out["action_result"] = result
            caps_out.append({"type": cap_type, "state": state_out})
        if cap_descs:
            action_descs.append(f"{dev_label}: " + "; ".join(cap_descs))
        out.append({"id": dev_id, "capabilities": caps_out})
    LOGGER.info("УДЯ action: %d описаний", len(action_descs))
    if action_descs and _requests_log is not None:
        try:
            _requests_log.log_event("udya", "; ".join(action_descs)[:220])
        except Exception as exc:  # noqa: BLE001 — журнал не ломает УДЯ
            LOGGER.warning("udya log failed: %s", exc)

    if cmds:
        # ответ УДЯ уже построен — команды выполняем после отправки (фон)
        task = asyncio.create_task(_run_deferred(ctx, cmds))
        _DEFERRED_TASKS.add(task)
        task.add_done_callback(_DEFERRED_TASKS.discard)
    return {"request_id": request_id, "payload": {"devices": out}}


def _request_id(headers: Any) -> str | None:
    """X-Request-Id из заголовков конверта (УДЯ требует вернуть в ответе).

    Релей (sa_server) передаёт headers СТРОКОЙ-дампом «name=[v1, v2]; name2=[v]»:
    значение в квадратных скобках. Чистим []"' и пробелы по краям — Яндекс ждёт
    сырой request_id, с мусорной "[" ответы могут отбрасываться целиком
    (состояния в УДЯ не обновляются).
    """
    clean = lambda raw: str(raw).strip().strip('[]"\' ').split(",")[0].strip() or None
    if isinstance(headers, dict):
        for key, value in headers.items():
            if key.lower() == "x-request-id":
                if isinstance(value, str):
                    return clean(value)
                if isinstance(value, list) and value:
                    return clean(value[0])
    if isinstance(headers, str) and "x-request-id" in headers.lower():
        match = re.search(r"x-request-id=([^;]+)", headers, re.IGNORECASE)
        if match:
            return clean(match.group(1))
    return None
