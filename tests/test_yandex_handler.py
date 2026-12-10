"""Тесты yandex_handler: паритет формата УДЯ с прод-sa_client.

Регрессия «состояние в УДЯ не обновляется»: (1) релей передаёт headers строкой-
дампом «name=[v]» → request_id эхом уходил с мусорной "["; (2) в списке устройств
request_id был null; (3) query возвращал необъявленный toggle-pause.
Запуск: python3 tests/test_yandex_handler.py  (или pytest)

Модули грузятся по файлу (без импорта пакета), чтобы тест работал вне
MA-окружения (приём scripts/local_run.py: sys.modules регистрация).
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
BRIDGE = BASE / "yandex_bridge"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, BRIDGE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # обязателен для @dataclass и fallback-импортов
    spec.loader.exec_module(module)
    return module


ma_api = _load("ma_api")
device_ids = _load("device_ids")
context = _load("context")
yandex_handler = _load("yandex_handler")

LocalSimContext = context.LocalSimContext
_request_id = yandex_handler._request_id
_user_devices = yandex_handler._user_devices
_query = yandex_handler._query

UID = "409821939"
XID = "41621638-c776-492b-82c5-b27f795d2a12"


def test_request_id_from_relay_header_dump() -> None:
    """Дамп релея «name=[v]; ...» — чистим скобки, получаем сырой uuid."""
    dump = (
        f"[host=[api.example:443]; X-Request-Id=[{XID}]; "
        "authorization=[***]; accept=[application/json]]"
    )
    assert _request_id(dump) == XID


def test_request_id_dict_and_list_forms() -> None:
    assert _request_id({"x-request-id": f"[{XID}]"}) == XID
    assert _request_id({"X-Request-Id": [XID]}) == XID
    assert _request_id({"X-Request-Id": XID}) == XID


def test_request_id_missing_returns_none() -> None:
    assert _request_id(None) is None
    assert _request_id("no relevant header here") is None
    assert _request_id({"other": "v"}) is None


def _ctx() -> LocalSimContext:
    return LocalSimContext(uid=UID, rooms=["Душ", "Улица"])


def test_query_response_parity() -> None:
    """query: эхо request_id, ТОЛЬКО объявленные capabilities, без toggle."""
    ctx = _ctx()
    body = {"payload": {"devices": [{"id": ctx.device_id("Душ")}]}}

    async def run():
        return await _query(XID, body, ctx)

    response = asyncio.run(run())
    assert response["request_id"] == XID
    dev = response["payload"]["devices"][0]
    assert dev["id"] == ctx.device_id("Душ")
    types = [c["type"] for c in dev["capabilities"]]
    assert types == [
        "devices.capabilities.on_off",
        "devices.capabilities.range",
        "devices.capabilities.range",
    ]
    assert not any(c["type"] == "devices.capabilities.toggle" for c in dev["capabilities"])
    on_cap = dev["capabilities"][0]["state"]
    assert on_cap["instance"] == "on" and on_cap["value"] is False  # sim: paused
    vol_cap = dev["capabilities"][1]["state"]
    assert vol_cap["instance"] == "volume" and vol_cap["value"] == 15
    ch_cap = dev["capabilities"][2]["state"]
    assert ch_cap["instance"] == "channel" and ch_cap["value"] == 1


def test_query_accepts_bare_yandex_body() -> None:
    """УДЯ /query шлёт {"devices": [...]} БЕЗ payload — состояние должно вернуться.

    Регрессия 10.12.2026: читали только body["payload"] → всегда devices: [],
    УДЯ держала устаревшие on/volume (лог amvera: POST /query → devices: []).
    """
    ctx = _ctx()
    body = {"devices": [{"id": ctx.device_id("Улица")}]}  # как реально шлёт Яндекс

    async def run():
        return await _query(XID, body, ctx)

    response = asyncio.run(run())
    assert response["request_id"] == XID
    devices = response["payload"]["devices"]
    assert len(devices) == 1
    assert devices[0]["id"] == ctx.device_id("Улица")
    instances = [c["state"]["instance"] for c in devices[0]["capabilities"]]
    assert instances == ["on", "volume", "channel"]


def test_query_reports_current_channel() -> None:
    """/query возвращает последний сыгранный канал комнаты (была статичная 1)."""
    ctx = _ctx()
    asyncio.run(ctx.do_command("Душ", "channel", 4, False))  # sim: канал → 4
    body = {"devices": [{"id": ctx.device_id("Душ")}, {"id": ctx.device_id("Улица")}]}

    async def run():
        return await _query(XID, body, ctx)

    response = asyncio.run(run())
    душ, улица = response["payload"]["devices"]

    def ch_value(dev):
        return next(
            c["state"]["value"]
            for c in dev["capabilities"]
            if c["state"]["instance"] == "channel"
        )

    assert ch_value(душ) == 4
    assert ch_value(улица) == 1  # без памяти → дефолт



def test_user_devices_echoes_request_id() -> None:
    """Список устройств: request_id больше не null, capabilities без state."""
    ctx = _ctx()

    async def run():
        return await _user_devices(ctx, XID)

    response = asyncio.run(run())
    assert response["request_id"] == XID
    # payload.user_id обязателен по спеке УДЯ: без него приложение отвечает
    # «Не удалось обновить список устройств» (регрессия 10.12.2026; прод-
    # sa_client всегда слал user_id = yandexUid — ProviderUserDevices.java).
    assert response["payload"]["user_id"] == UID
    devices = response["payload"]["devices"]
    assert {d["id"] for d in devices} == {ctx.device_id(r) for r in ("Душ", "Улица")}
    for dev in devices:
        assert dev["type"] == "devices.types.media_device.receiver"
        for cap in dev["capabilities"]:
            assert "state" not in cap  # паритет с sa_client: state в списке нет
            assert cap["retrievable"] is True


if __name__ == "__main__":
    test_request_id_from_relay_header_dump()
    test_request_id_dict_and_list_forms()
    test_request_id_missing_returns_none()
    test_query_response_parity()
    test_query_accepts_bare_yandex_body()
    test_query_reports_current_channel()
    test_user_devices_echoes_request_id()
    print(
        "OK: yandex_handler — request_id чистый, query без toggle + голое тело УДЯ, "
        "список с эхом request_id, /query возвращает текущий канал комнаты"
    )
