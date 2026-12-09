"""WS-клиент облака sa_server.

Протокол (sa_server YandexController/SqueezeBoxHandler/PendingRequests):
- подключение: GET-upgrade <cloud_url> с Authorization: Bearer <Яндекс access_token>
  (как sa_client wsToken: облако резолвит uid через login.yandex.ru/info);
  вариант — query ?token= (instanceToken из TokenRegistry)
- облако присылает конверт: {"correlationId": "...", "request": {method, url, path,
  query, headers, body}} — сырой запрос Яндекса
- клиент обрабатывает (yandex_handler, парсинг на своей стороне) и отправляет ответ:
  {"correlationId": "...", ...тело для Яндекса...}
- облако ждёт 10 секунд (PendingRequests), потом возвращает Яндексу client timeout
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

try:
    from .context import BridgeContext
except ImportError:  # standalone-загрузка модуля по файлу (scripts/local_run.py)
    from context import BridgeContext  # type: ignore[no-redef]

try:
    from .yandex_handler import handle_envelope
except ImportError:  # standalone-загрузка по файлу
    from yandex_handler import handle_envelope  # type: ignore[no-redef]

LOGGER = logging.getLogger(__name__)

RECONNECT_DELAY_S = 10


class CloudConnector:
    """WS-соединение с облаком (sa_server) с автопереподключением."""

    def __init__(self, ctx: BridgeContext, url: str, token: str) -> None:
        """Сохранить параметры подключения."""
        self.ctx = ctx
        self.url = url.rstrip("/")
        self.token = token
        self._task: asyncio.Task | None = None
        self._ws: Any = None
        self.connected = False

    def start(self) -> None:
        """Запустить фоновую задачу коннектора."""
        if websockets is None:
            LOGGER.warning(
                "YandexBridge: библиотека websockets не установлена — коннектор не стартует"
            )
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
        while True:
            try:
                LOGGER.info("YandexBridge cloud connect: %s", self.url)
                # auth как sa_client: Authorization Bearer Яндекс access_token
                async with websockets.connect(
                    self.url,
                    additional_headers={"Authorization": f"Bearer {self.token}"},
                ) as ws:
                    self._ws = ws
                    self.connected = True
                    LOGGER.info("YandexBridge cloud CONNECTED")
                    async for raw in ws:
                        response = await self._handle_message(raw)
                        if response is not None:
                            await ws.send(json.dumps(response, ensure_ascii=False))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — релей должен переживать всё
                LOGGER.warning(
                    "YandexBridge cloud error: %s — reconnect in %ss", exc, RECONNECT_DELAY_S
                )
            finally:
                self.connected = False
                self._ws = None
            await asyncio.sleep(RECONNECT_DELAY_S)

    async def _handle_message(self, raw: str | bytes) -> dict[str, Any] | None:
        """Конверт запроса Яндекса → yandex_handler → ответ для облака."""
        envelope = json.loads(raw)
        request = envelope.get("request") or {}
        LOGGER.info("cloud RX: %s %s", request.get("method"), request.get("path"))
        return await handle_envelope(envelope, self.ctx)
