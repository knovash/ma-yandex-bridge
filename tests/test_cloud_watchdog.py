"""Тесты cloud.py: idle-watchdog от zombie-сессии облака.

Регрессия «ma_client стал zombie после линкования sa_client»: sa_server при
втором коннекторе с тем же uid молча перезаписывает слот uid (без close-фрейма),
TCP и протокольные ping/pong живут, а прикладных данных нет. Watchdog должен
заметить тишину дольше IDLE_RECONNECT_S, закрыть zombie-соединение и
переподключиться (новый handshake снова занимает слот uid).
Запуск: python3 tests/test_cloud_watchdog.py  (или pytest)

Модуль websockets подменяется фейком ДО загрузки cloud.py (он импортирует его
как import websockets); context/yandex_handler — стабы: проверяется только
цикл коннектора (тайминги, close, send, stop).
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import sys
import types
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
BRIDGE = BASE / "yandex_bridge"


# --- фейковый модуль websockets (ДО загрузки cloud.py) -----------------------

class FakeWS:
    """Минимальный ws: сценарий recv = список инструкций.

    Инструкция: str — вернуть сообщение; None — тишина (вечное ожидание до
    таймаута wait_for); Exception — бросить исключение. Пустой список = тишина.
    """

    def __init__(self) -> None:
        self.script: list = []
        self.sent: list[str] = []
        self.closed = False
        self._wakeup = asyncio.Event()

    def push(self, item) -> None:
        """Добавить инструкцию в сценарий (сообщение/тишина/исключение)."""
        self.script.append(item)
        self._wakeup.set()

    async def recv(self) -> str:
        while True:
            if self.script:
                item = self.script.pop(0)
                if isinstance(item, Exception):
                    raise item
                if isinstance(item, str):
                    return item
                await asyncio.Event().wait()  # явная тишина (None) до wait_for
            self._wakeup.clear()
            await self._wakeup.wait()  # тишина: ждём push до таймаута wait_for

    async def send(self, message: str) -> None:
        self.sent.append(message)

    async def close(self) -> None:
        self.closed = True
        await asyncio.sleep(0)


class _FakeConnectCtx:
    """Асинхронный контекст, который возвращает websockets.connect(...)."""

    def __init__(self, ws: FakeWS) -> None:
        self._ws = ws

    async def __aenter__(self) -> FakeWS:
        return self._ws

    async def __aexit__(self, *exc_info) -> bool:
        await self._ws.close()
        return False


CONNECT_CALLS: list[dict] = []  # [{"url": ..., "headers": ...}]
OPENED: list[FakeWS] = []


def fake_connect(url: str, additional_headers=None, **kwargs) -> _FakeConnectCtx:
    CONNECT_CALLS.append({"url": url, "headers": additional_headers})
    ws = FakeWS()
    OPENED.append(ws)
    return _FakeConnectCtx(ws)


FAKE_WS_MODULE = types.ModuleType("websockets")
FAKE_WS_MODULE.connect = fake_connect
sys.modules["websockets"] = FAKE_WS_MODULE

# стабы зависимостей cloud.py (standalone-загрузка по файлу)
context_stub = types.ModuleType("context")
context_stub.BridgeContext = type("BridgeContext", (), {})
sys.modules["context"] = context_stub
handler_stub = types.ModuleType("yandex_handler")
handler_stub.handle_envelope = lambda envelope, ctx: None
sys.modules["yandex_handler"] = handler_stub


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, BRIDGE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # обязателен для fallback-импортов cloud.py
    spec.loader.exec_module(module)
    return module


cloud = _load("cloud")
CloudConnector = cloud.CloudConnector

URL = "wss://example.test/ws"
AUTH = {"Authorization": "Bearer tok"}


def _reset(timings: dict) -> None:
    CONNECT_CALLS.clear()
    OPENED.clear()
    cloud.IDLE_RECONNECT_S = timings["idle"]
    cloud.RECONNECT_DELAY_S = timings["reconnect"]
    cloud.IDLE_RECONNECT_DELAY_S = timings["idle_reconnect"]


def _connector() -> CloudConnector:
    return CloudConnector(context_stub.BridgeContext(), URL, "tok")


async def _wait(predicate, seconds: float = 5.0) -> bool:
    """Ждать условие с шагом 20 мс; False по таймауту."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + seconds
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


async def _finish(conn: CloudConnector, task) -> None:
    await conn.stop()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.done(), "фоновая задача коннектора должна завершиться после stop()"


async def _main_idle_reconnects() -> None:
    """Тишина > IDLE_RECONNECT_S → zombie закрыт, коннектор переподключился."""
    _reset({"idle": 0.15, "reconnect": 0.05, "idle_reconnect": 0.05})
    conn = _connector()
    conn.start()
    task = conn._task
    ok = await _wait(lambda: len(CONNECT_CALLS) >= 2)
    assert ok, f"watchdog не переподключился после тишины: {CONNECT_CALLS}"
    assert OPENED[0].closed, "первое (zombie) соединение должно быть закрыто close-фреймом"
    # каждый коннект — с тем же Bearer yandex-токеном
    assert all(call["headers"] == AUTH for call in CONNECT_CALLS), CONNECT_CALLS
    await _finish(conn, task)


async def _main_traffic_keeps_alive() -> None:
    """Живой трафик: каждое входящее сбрасывает idle-таймер — переподключений нет."""
    _reset({"idle": 0.25, "reconnect": 0.05, "idle_reconnect": 0.05})
    conn = _connector()
    handled: list[str] = []

    async def fake_handle(raw: str):
        handled.append(raw)
        return None  # без ответа

    conn._handle_message = fake_handle
    conn.start()
    task = conn._task
    expected = []
    for i in range(6):
        await asyncio.sleep(0.08)  # промежутки < idle 0.25с
        msg = json.dumps({"n": i})
        expected.append(msg)
        OPENED[0].push(msg)
    await asyncio.sleep(0.12)  # после последнего — тишина < idle
    assert len(CONNECT_CALLS) == 1, f"переподключение при живом трафике: {CONNECT_CALLS}"
    assert handled == expected, handled
    await _finish(conn, task)


async def _main_reply_is_sent() -> None:
    """Ответ _handle_message уходит в ws — send-путь не сломан рефакторингом."""
    _reset({"idle": 60.0, "reconnect": 0.05, "idle_reconnect": 0.05})
    conn = _connector()

    async def fake_handle(raw: str):
        return {"correlationId": json.loads(raw)["correlationId"], "payload": "ok"}

    conn._handle_message = fake_handle
    conn.start()
    await asyncio.sleep(0.05)
    OPENED[0].push(json.dumps({"correlationId": "c1", "request": {}}))
    ok = await _wait(lambda: bool(OPENED[0].sent))
    assert ok, "ответ конверта не отправлен в ws"
    assert OPENED[0].sent == [json.dumps(
        {"correlationId": "c1", "payload": "ok"}, ensure_ascii=False
    )], OPENED[0].sent
    task = conn._task
    await _finish(conn, task)


async def _main_stop_is_clean() -> None:
    """stop(): задача отменена, ws закрыт, состояние сброшено."""
    _reset({"idle": 60.0, "reconnect": 0.05, "idle_reconnect": 0.05})
    conn = _connector()
    conn.start()
    task = conn._task
    await asyncio.sleep(0.05)
    ws = OPENED[0]
    assert conn.connected, "перед stop() коннектор должен считаться подключённым"
    await conn.stop()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.done(), "задача не завершилась после stop()"
    assert ws.closed, "stop() должен закрыть ws"
    assert conn._task is None and not conn.connected and conn._ws is None


def main() -> None:
    asyncio.run(_main_idle_reconnects())
    print("1/4 OK: тишина > idle → zombie закрыт close-фреймом, reconnect с тем же токеном")
    asyncio.run(_main_traffic_keeps_alive())
    print("2/4 OK: живой трафик сбрасывает idle-таймер — без переподключений")
    asyncio.run(_main_reply_is_sent())
    print("3/4 OK: ответ конверта отправляется в ws как прежде")
    asyncio.run(_main_stop_is_clean())
    print("4/4 OK: stop() отменяет задачу и закрывает ws")


if __name__ == "__main__":
    main()
