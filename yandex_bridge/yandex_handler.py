"""Обработка УДЯ-запросов Яндекса (M2).

Пути из облака (sa_server пересылает as-is):
- GET  /v1.0/user/devices        → список устройств ma_client (его комнаты)
- POST /v1.0/user/devices/query  → состояния (volume, on); ТОЛЬКО объявленные
  capabilities (паритет с прод-sa_client), request_id — эхо X-Request-Id
  (релей шлёт заголовки строкой-дампом «name=[v]» — чистим скобки, иначе
  Яндекс может отбросить ответ целиком и состояния в УДЯ не обновятся)
- POST /v1.0/user/devices/action → команды (volume_set, channel next/prev, on_off)
- DELETE/POST /v1.0/user/unlink  → сброс состояния ma_client

Структура устройства и capabilities повторяет sa_client (прод .131):
devices.types.media_device.receiver + range(volume 1-100) + range(channel 1-200:
«канал N» — N-я запись источника (Shortcuts/Favorite), relative ±1 — листание
источника) + on_off. /query возвращает последний сыгранный канал комнаты
(ctx.current_channel, дефолт 1).
Ответ: {"correlationId": ..., "request_id": ..., "payload": {...}} — correlationId
сверху нужен облаку для матчинга, Яндекс остальные поля игнорирует/берёт свои.
"""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING, Any

try:
    from .context import BridgeContext
except ImportError:  # standalone-загрузка модуля по файлу (scripts/local_run.py)
    from context import BridgeContext  # type: ignore[no-redef]

LOGGER = logging.getLogger(__name__)

DEVICE_TYPE = "devices.types.media_device.receiver"
DEVICE_NAME = "музыка"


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


async def _user_devices(ctx: BridgeContext, request_id: str | None = None) -> dict[str, Any]:
    """Список устройств ma_client — только его комнаты.

    payload.user_id ОБЯЗАТЕЛЕН по спеке УДЯ: без него приложение Яндекса
    отвечает «Не удалось обновить список устройств» (регрессия 10.12.2026;
    прод-sa_client всегда слал user_id — ProviderUserDevices.java:42).
    """
    devices = [_device_json(ctx, room) for room in ctx.rooms]
    LOGGER.info("УДЯ /user/devices: %d устройств (%s)", len(devices), ", ".join(ctx.rooms))
    return {
        "request_id": request_id,
        "payload": {"user_id": str(ctx.uid), "devices": devices},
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
            LOGGER.warning("УДЯ query: неизвестный id %s", dev_id)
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
    """Команды УДЯ → ctx.do_command (в ma_client: ma_api → mass API)."""
    out: list[dict[str, Any]] = []
    for dev in (body.get("payload") or {}).get("devices") or []:
        dev_id = dev.get("id")
        room = ctx.room_by_device_id(dev_id)
        caps_out = []
        for cap in dev.get("capabilities") or []:
            cap_type = cap.get("type")
            state = cap.get("state") or {}
            instance = state.get("instance")
            value = state.get("value")
            relative = bool(state.get("relative", False))

            done = False
            if room is None:
                LOGGER.warning("УДЯ action: неизвестный id %s", dev_id)
            elif cap_type == "devices.capabilities.range" and instance == "volume":
                done = await ctx.do_command(room, "volume", value, relative)
            elif cap_type == "devices.capabilities.range" and instance == "channel":
                done = await ctx.do_command(room, "channel", value, relative)
            elif cap_type == "devices.capabilities.on_off":
                done = await ctx.do_command(room, "on", value, relative)
            elif cap_type == "devices.capabilities.toggle":
                done = await ctx.do_command(room, "pause", value, relative)

            caps_out.append(
                {
                    "type": cap_type,
                    "state": {
                        "instance": instance,
                        "value": value if done else None,
                        "action_result": {
                            "status": "DONE" if done else "ERROR",
                            "error_code": None if done else "DEVICE_UNREACHABLE",
                            "error_message": None if done else "комната не принадлежит ma_client",
                        },
                    },
                }
            )
        out.append({"id": dev_id, "capabilities": caps_out})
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
