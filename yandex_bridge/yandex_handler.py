"""Обработка УДЯ-запросов Яндекса (M2).

Пути из облака (sa_server пересылает as-is):
- GET  /v1.0/user/devices        → список устройств ma_client (его комнаты)
- POST /v1.0/user/devices/query  → состояния (on/volume/playback...)
- POST /v1.0/user/devices/action → команды (volume_set, next, prev, play_pause...)
- DELETE/POST /v1.0/user/unlink  → сброс состояния ma_client

Каркас: на всё возвращает заглушку «пустой список устройств» для /user/devices
и None (без ответа) для остальных — наполнение в M2/M3.
Формат id устройств: yandex_bridge.device_ids.music_device_id(uid, room) —
совпадает с id sa_client.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .cloud import CloudConnector

LOGGER = logging.getLogger(__name__)


async def handle_envelope(envelope: dict[str, Any], connector: CloudConnector) -> dict[str, Any] | None:
    """Маршрут запроса Яндекса; None = нет ответа (каркас)."""
    method = str(envelope.get("method", "")).upper()
    path = str(envelope.get("path", ""))
    body_text = envelope.get("body") or "{}"
    try:
        body = json.loads(body_text) if isinstance(body_text, str) else dict(body_text)
    except (ValueError, TypeError):
        body = {}
    request_id = _request_id(envelope)

    # TODO(M2): полная реализация query/action
    if path == "/v1.0/user/devices":
        return _user_devices(request_id, connector)
    if path == "/v1.0/user/devices/query":
        LOGGER.info("УДЯ query (каркас): %s — реализация в M2", _device_ids_of(body))
        return None
    if path == "/v1.0/user/devices/action":
        LOGGER.info("УДЯ action (каркас): %s — реализация в M2", _device_ids_of(body))
        return None
    if "/unlink" in path:
        LOGGER.info("УДЯ unlink: сброс состояния ma_client")
        return None
    LOGGER.debug("УДЯ путь вне маршрута: %s %s", method, path)
    return None


def _user_devices(request_id: str | None, connector: CloudConnector) -> dict[str, Any]:
    """Заглушка /user/devices: пустой список (M2 наполнит комнатами провайдера)."""
    LOGGER.info("УДЯ /user/devices (каркас): пустой список — наполнение в M2")
    return {"request_id": request_id, "payload": {"devices": []}}


def _request_id(envelope: dict[str, Any]) -> str | None:
    """X-Request-Id из заголовков конверта (УДЯ требует вернуть в ответе)."""
    headers = envelope.get("headers") or {}
    for key, value in headers.items():
        if key.lower() == "x-request-id":
            return value if isinstance(value, str) else (value[0] if isinstance(value, list) and value else None)
    return None


def _device_ids_of(body: dict[str, Any]) -> list[str]:
    """Список device id из тела query/action (для логов каркаса)."""
    devices = (body.get("payload") or {}).get("devices") or []
    return [d.get("id", "?") for d in devices if isinstance(d, dict)]
