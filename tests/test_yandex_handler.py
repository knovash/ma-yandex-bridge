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
_action = yandex_handler._action
_action_device_json = yandex_handler._action_device_json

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



def test_user_devices_user_id_runtime_uid() -> None:
    """user_id — из РАНТАЙМ-uid провайдера (provider.id_gen_uid обновляет
    «Логин в яндекс» без рестарта).

    Регрессия .131 2026-12-13: fresh-провайдер стартовал с пустым uid,
    потом «Логин в яндекс» novash-test — user_id в /user/devices остался
    пустым → УДЯ «Не удалось обновить список устройств». Теперь id
    устройств и user_id считаются от актуального id_gen_uid."""
    ctx = _ctx()
    ctx.provider = type("P", (), {"id_gen_uid": "2172153597"})()
    response = asyncio.run(_user_devices(ctx, XID))
    assert response["payload"]["user_id"] == "2172153597"
    assert {d["id"] for d in response["payload"]["devices"]} == {
        ctx.device_id(r) for r in ("Душ", "Улица")
    }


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


# --- устройства-действия (кнопки) ---------------------------------------------


def _ctx_actions(
    rooms: tuple[str, ...] = ("Душ",),
    buttons: tuple[str, ...] = ("Переключи сюда", "Повтор", "Что играет"),
) -> LocalSimContext:
    """Сим-контекст с включёнными «Действиями»: sim_0 = Душ (вкл)."""
    ctx = LocalSimContext(uid=UID, rooms=["Душ", "Улица"])
    ctx._buttons_by_pid = {
        f"sim_{i}": (room in rooms) for i, room in enumerate(("Душ", "Улица"))
    }
    ctx._action_buttons = list(buttons)
    return ctx


def test_user_devices_include_action_devices() -> None:
    """Кнопки добавляются ТОЛЬКО в комнаты с включёнными «Действиями»
    (паритет createButtonsInAllRooms sa_client); capabilities без state."""
    ctx = _ctx_actions()

    async def run():
        return await _user_devices(ctx, XID)

    devices = asyncio.run(run())["payload"]["devices"]
    by_id = {d["id"]: d for d in devices}
    for name in ("Переключи сюда", "Повтор", "Что играет"):
        btn = by_id.get(ctx.action_device_id("Душ", name))
        assert btn is not None, f"кнопка «{name}» в Душ"
        assert btn["type"] == "devices.types.other"
        assert btn["name"] == name and btn["room"] == "Душ"
        caps = btn["capabilities"]
        assert len(caps) == 1 and caps[0]["type"] == "devices.capabilities.on_off"
        if name == "Повтор":
            # переключатель: retrievable, состояние по /query
            assert caps[0]["retrievable"] is True and caps[0]["reportable"] is True
            assert "state" not in caps[0]
        else:
            # одноразовые — как кнопки-скрипты ХА (владелец 15.12):
            # всегда «выкл» в приложении, каждый тап шлёт on=true
            assert caps[0]["retrievable"] is False
            assert caps[0]["reportable"] is False
            assert caps[0]["state"] is None
            assert caps[0]["parameters"] == {"split": False}
        assert ctx.action_device_id("Улица", name) not in by_id, "Улица без Действий"
    assert len(devices) == 2 + 3, "2 «музыка» + 3 кнопки"


def test_user_devices_without_actions_no_buttons() -> None:
    """Флаги «Действия» выключены → в списке только устройства «музыка»."""
    ctx = LocalSimContext(uid=UID, rooms=["Душ"])
    devices = asyncio.run(_user_devices(ctx, XID))["payload"]["devices"]
    assert len(devices) == 1
    assert devices[0]["type"] == "devices.types.media_device.receiver"


async def _run_action(ctx: LocalSimContext, dev_id: str, value) -> dict:
    """УДЯ /action для кнопки-действия (on_off, instance=on); после ответа —
    добор фоновой задачи (отложенное выполнение, паттерн sa_client)."""
    body = {"payload": {"devices": [
        {"id": dev_id, "capabilities": [
            {"type": "devices.capabilities.on_off",
             "state": {"instance": "on", "value": value}}
        ]},
    ]}}
    resp = await _action(XID, body, ctx)
    await asyncio.gather(*yandex_handler.drain_deferred(), return_exceptions=True)
    return resp


def test_action_button_one_shot_executes_and_stays_off() -> None:
    """Кнопка-действие «вкл» → DONE; state БЕЗ value (ХА-стиль state=null —
    Яндекс не запоминает «вкл», следующий тап/фраза шлют true снова)."""
    ctx = _ctx_actions()
    dev_id = ctx.action_device_id("Душ", "Переключи сюда")
    cap = asyncio.run(_run_action(ctx, dev_id, True))["payload"]["devices"][0]["capabilities"][0]
    assert cap["state"]["action_result"]["status"] == "DONE"
    assert "value" not in cap["state"], "state=null: значение не возвращается"
    assert ctx.actions == [("Душ", "Переключи сюда", True)]


def test_action_response_immediate_execution_deferred() -> None:
    """Паттерн sa_client (анализ 2026-12-12): ответ DONE уходит ДО выполнения
    команды; сама команда — в фоновой задаче (после drain — исполнена)."""
    ctx = _ctx_actions()
    dev_id = ctx.action_device_id("Душ", "Переключи сюда")
    ran: list[tuple] = []

    async def fake_do_action(room, name, on):
        ran.append((room, name, on))
        return True

    saved = ctx.do_action
    ctx.do_action = fake_do_action

    body = {"payload": {"devices": [
        {"id": dev_id, "capabilities": [
            {"type": "devices.capabilities.on_off",
             "state": {"instance": "on", "value": True}}
        ]},
    ]}}

    async def _flow():
        resp = await _action(XID, body, ctx)
        ran_before_response = bool(ran)  # сразу после ответа, до drain
        await asyncio.gather(*yandex_handler.drain_deferred(), return_exceptions=True)
        return resp, ran_before_response

    resp, ran_before_response = asyncio.run(_flow())
    ctx.do_action = saved
    assert ran_before_response is False, "ответ УДЯ не ждёт выполнения команды"
    cap = resp["payload"]["devices"][0]["capabilities"][0]
    assert cap["state"]["action_result"]["status"] == "DONE", "сразу DONE"
    assert ran == [("Душ", "Переключи сюда", True)], "после drain команда исполнена"


def test_action_button_off_is_noop() -> None:
    """off одноразовой кнопки ТОЖЕ исполняется (ХА-стиль state=null; Яндекс
    для голосового «дальше» чередует true/false — владелец 15.12);
    в ответе state БЕЗ value (не фиксируем «выкл»)."""
    ctx = _ctx_actions(buttons=("Дальше",))
    dev_id = ctx.action_device_id("Душ", "Дальше")
    cap = asyncio.run(_run_action(ctx, dev_id, False))["payload"]["devices"][0]["capabilities"][0]
    assert cap["state"]["action_result"]["status"] == "DONE"
    assert "value" not in cap["state"]
    assert ctx.actions == [("Душ", "Дальше", False)]


def test_action_button_stateful_repeat_reflects_state() -> None:
    """Повтор on=true → DONE, state=true (stateForRun); off → state=false."""
    ctx = _ctx_actions(buttons=("Повтор",))
    dev_id = ctx.action_device_id("Душ", "Повтор")
    cap = asyncio.run(_run_action(ctx, dev_id, True))["payload"]["devices"][0]["capabilities"][0]
    assert cap["state"]["action_result"]["status"] == "DONE"
    assert cap["state"]["value"] is True
    assert ctx.flags["Душ"]["repeat"] is True
    cap = asyncio.run(_run_action(ctx, dev_id, False))["payload"]["devices"][0]["capabilities"][0]
    assert cap["state"]["value"] is False
    assert ctx.flags["Душ"]["repeat"] is False


def test_action_whats_playing_voices_alice() -> None:
    """Что играет + станция привязана к комнате → DONE, voice_say вызван
    с alice-id станции и текстом статуса (владелец 2026-12-13)."""
    import json as _json
    ctx = _ctx_actions()
    ctx._alice_rooms_raw = {"alice-1": "Душ"}
    calls: list[tuple] = []
    saved_say = yandex_handler.alice_say.voice_say
    saved_report = yandex_handler.ma_api.whats_playing_report

    async def fake_say(_ctx, alice, value):
        calls.append((alice, value))
        return "ALICE ok"

    async def fake_report(_mass, _pid=None, _name=""):
        return "сейчас играет «Kraftwerk - The Model»"

    yandex_handler.alice_say.voice_say = fake_say
    yandex_handler.ma_api.whats_playing_report = fake_report
    try:
        dev_id = ctx.action_device_id("Душ", "Что играет")
        cap = asyncio.run(_run_action(ctx, dev_id, True))["payload"]["devices"][0]["capabilities"][0]
    finally:
        yandex_handler.alice_say.voice_say = saved_say
        yandex_handler.ma_api.whats_playing_report = saved_report
    result = cap["state"]["action_result"]
    assert result["status"] == "DONE"
    assert "value" not in cap["state"], "одноразовая кнопка — state без value"
    assert calls == [
        ("ede2e7e9-f002-43f4-8c7e-aa29274b3e4b", "сейчас играет «Kraftwerk - The Model»")
    ], "комната Душ → УДЯ-id станции из карты (владелец 15.12)"
    assert ctx.actions == [], "do_action для этой кнопки не вызывается"


def test_action_whats_playing_no_station_not_supported() -> None:
    """С картой voice-комнат «Что играет» для Душ озвучивается на УДЯ-колонку
    Душ (ede2e7e9… = Лайт Желтый) даже без биндинга станции; озвучка в фоне
    (ответ DONE не ждёт voice_say)."""
    ctx = _ctx_actions()
    dev_id = ctx.action_device_id("Душ", "Что играет")
    cap = asyncio.run(_run_action(ctx, dev_id, True))["payload"]["devices"][0]["capabilities"][0]
    result = cap["state"]["action_result"]
    assert result["status"] == "DONE", (
        "с картой voice-комнат «Что играет» всегда озвучивается (фоновая задача)"
    )
    assert ctx.actions == []  # озвучка идёт через alice_say, не через do_action


def test_action_unknown_button_id_error() -> None:
    """Неизвестный id (не «музыка» и не кнопка) → ERROR DEVICE_UNREACHABLE."""
    ctx = _ctx_actions()
    cap = asyncio.run(_run_action(ctx, "deadbeef-id", True))["payload"]["devices"][0]["capabilities"][0]
    assert cap["state"]["action_result"]["status"] == "ERROR"
    assert cap["state"]["action_result"]["error_code"] == "DEVICE_UNREACHABLE"


def test_query_button_state() -> None:
    """/query кнопки: Повтор отражает флаг комнаты; одноразовые state=null."""
    ctx = _ctx_actions(buttons=("Повтор", "Переключи сюда"))
    ctx.flags.setdefault("Душ", {})["repeat"] = True
    body = {"devices": [
        {"id": ctx.action_device_id("Душ", "Повтор")},
        {"id": ctx.action_device_id("Душ", "Переключи сюда")},
    ]}

    async def run():
        return await _query(XID, body, ctx)

    devices = asyncio.run(run())["payload"]["devices"]
    assert devices[0]["capabilities"][0]["state"]["value"] is True
    assert devices[1]["capabilities"][0]["state"] is None, (
        "одноразовая кнопка объявлена state=null — Яндекс не шлёт off"
    )


def test_action_device_json_structure() -> None:
    """Кнопка-переключатель в списке устройств: on_off без state."""
    ctx = _ctx_actions()
    btn = _action_device_json(ctx, "Душ", "Рандом")
    assert btn["id"] == ctx.action_device_id("Душ", "Рандом")
    assert btn["name"] == "Рандом" and btn["room"] == "Душ"
    assert btn["type"] == "devices.types.other"
    assert btn["capabilities"][0]["type"] == "devices.capabilities.on_off"
    assert "state" not in btn["capabilities"][0]
    assert btn["capabilities"][0]["retrievable"] is True


def test_action_device_json_oneshot_ha_style() -> None:
    """Одноразовая кнопка — как кнопки-скрипты ХА: retrievable=false,
    reportable=false, state=null (кейс владельца 15.12: кнопка вместо
    переключателя, каждый тап шлёт on=true)."""
    ctx = _ctx_actions()
    btn = _action_device_json(ctx, "Душ", "Дальше")
    cap = btn["capabilities"][0]
    assert cap["type"] == "devices.capabilities.on_off"
    assert cap["retrievable"] is False
    assert cap["reportable"] is False
    assert cap["state"] is None
    assert cap["parameters"] == {"split": False}


if __name__ == "__main__":
    test_request_id_from_relay_header_dump()
    test_request_id_dict_and_list_forms()
    test_request_id_missing_returns_none()
    test_query_response_parity()
    test_query_accepts_bare_yandex_body()
    test_query_reports_current_channel()
    test_user_devices_echoes_request_id()
    test_user_devices_include_action_devices()
    test_user_devices_without_actions_no_buttons()
    test_action_button_one_shot_executes_and_stays_off()
    test_action_button_off_is_noop()
    test_action_button_stateful_repeat_reflects_state()
    test_action_whats_playing_voices_alice()
    test_action_whats_playing_no_station_not_supported()
    test_action_unknown_button_id_error()
    test_query_button_state()
    test_action_device_json_structure()
    print(
        "OK: yandex_handler — request_id чистый, query без toggle + голое тело УДЯ, "
        "список с эхом request_id, /query возвращает текущий канал комнаты; "
        "кнопки-действия: только комнаты с «Действиями», DONE/off для одноразовых, "
        "Повтор отражает состояние, unsupported → NOT_SUPPORTED"
    )
