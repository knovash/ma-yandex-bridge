"""WS-клиент облака sa_server (M1).

Протокол (см. sa_server YandexController/PendingRequests):
- подключение: GET-upgrade <cloud_url>?role=ma&token=<instanceToken>
  (YandexController ждёт запросы только от uid-владельца токена)
- облако присылает конверт запроса Яндекса (json): {method, path, query, headers, body}
- клиент обрабатывает (yandex_handler) и возвращает ответ Яндекса тем же сообщением

Каркас: цикл переподключения + приём/маршрутизация через yandex_handler.
Наполнение — этап M1 (сверить точный формат конверта по исходникам sa_server).
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any

try:
    import websockets
except ImportError:  # каркас должен грузиться и без установленного websockets
    websockets = None

if TYPE_CHECKING:
    from . import YandexBridgeProvider

LOGGER = logging.getLogger(__name__)

RECONNECT_DELAY_S = 10


class CloudConnector:
    """WS-соединение с sa_server (role=ma) с автопереподключением."""

    def __init__(self, provider: YandexBridgeProvider, url: str, token: str) -> None:
        """Сохранить параметры подключения."""
        self.provider = provider
        self.url = url.rstrip("/")
        self.token = token
        self._task: asyncio.Task | None = None
        self._ws: Any = None
        self.connected = False

    def start(self) -> None:
        """Запустить фоновую задачу коннектора."""
        if websockets is None:
            LOGGER.warning("YandexBridge: библиотека websockets не установлена — коннектор не стартует")
            return
        self._task = asyncio.create_task(self._loop(), name="yandex_bridge_cloud")

    async def stop(self) -> None:
        """Остановить коннектор."""
        if self._task:
            self._task.cancel()
            self._task = None
        if self._ws:
            await self._ws.close()

    async def _loop(self) -> None:
        """Переподключение + цикл приёма сообщений."""
        url = f"{self.url}?role=ma&token={self.token}"
        while True:
            try:
                LOGGER.info("YandexBridge cloud connect: %s", self.url)
                async with websockets.connect(url) as ws:
                    self._ws = ws
                    self.connected = True
                    async for raw in ws:
                        response = await self._handle_message(raw)
                        if response is not None:
                            await ws.send(json.dumps(response, ensure_ascii=False))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — релей должен переживать всё
                LOGGER.warning("YandexBridge cloud error: %s — reconnect in %ss", exc, RECONNECT_DELAY_S)
            finally:
                self.connected = False
                self._ws = None
            await asyncio.sleep(RECONNECT_DELAY_S)

    async def _handle_message(self, raw: str | bytes) -> dict[str, Any] | None:
        """Конверт запроса Яндекса → yandex_handler → ответ."""
        from .yandex_handler import handle_envelope

        envelope = json.loads(raw)
        LOGGER.info("cloud envelope: %s %s", envelope.get("method"), envelope.get("path"))
        # TODO(M2): точный формат конверта сверить с YandexController sa_server
        return await handle_envelope(envelope, self)
