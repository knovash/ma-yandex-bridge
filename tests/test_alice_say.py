"""Тесты voice_say (alice_say.py) — порт YandexAliceSay sa_client.

Проверки: fix_text (лимит 100, сжатие пробелов), encode_uid (маска RU, ошибка
на недопустимом символе), payload TTS-сценария (структура AlexxIT), поиск id
сценария (два порядка ключей + «ХА»), parse_csrf (экранированные кавычки),
флоу say (найден → PUT → actions; не найден → POST v4 → actions), 403-ретрай
с обновлением csrf, ошибки (нет кук/пустой текст/нет alice), контракт
"\"ALICE ok\"/\"ERROR ...\". HTTP подменяется (_http_full, 3-элементные ответы:\nstatus, body, set-cookies), сети нет.
Запуск: python3 tests/test_alice_say.py  (или pytest)
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "yandex_bridge"))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        name, BASE / "yandex_bridge" / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # обязателен для fallback-импортов
    spec.loader.exec_module(module)
    return module


ma_api = _load("ma_api")
device_ids = _load("device_ids")
config = _load("config")
alice_say = _load("alice_say")

DEV = "a30d1c33-a153-4af5-adef-c3a757907f4b"


class _FakeProvider:
    def __init__(self, ya_cookies: str = "") -> None:
        self._cookies = ya_cookies

    def ya_cookies_raw(self) -> str:
        return self._cookies


class _FakeCtx:
    def __init__(self, provider) -> None:
        self.provider = provider


def _ctx(cookies: str = "Session_id=abc; sessionid2=def; yandexuid=1"):
    return _FakeCtx(_FakeProvider(cookies))


def _reset():
    alice_say._csrf = None
    alice_say._extra_cookies.clear()


def _patch_http(responses: list[tuple[int, str]]):
    """Подмена HTTP: ответы (status, body) по очереди (+пустые Set-Cookie);
    список вызовов — в calls."""
    queue = list(responses)
    calls: list[tuple[str, str]] = []

    async def fake(method, url, body, headers):
        calls.append((method, url))
        st, text = queue.pop(0)
        return st, text, []

    return calls, fake


# --- чистые функции ----------------------------------------------------------


def test_station_device_id_for_room() -> None:
    """В комнате ищется СТАНЦИЯ (по quasar_info) и возвращается её УДЯ
    device_id — формат для TTS-шага сценария (кейс владельца 15.12:
    quasar-id давал 404, application_id — DEVICE_NOT_FOUND)."""
    _reset()
    list_body = json.dumps({
        "rooms": [{"id": "r1", "name": "Гостиная"}],
        "devices": [
            {"id": "tv1", "room": "r1"},
            {"id": "0c1ae602-f240-4f0d-ab20-f0cb52cd05ec", "room": "r1",
             "quasar_info": {"device_id": "LP0000000000001154970000a41b6f6f"}},
        ],
    })
    calls, fake = _patch_http([(200, list_body)])
    alice_say._http_full = fake
    result = asyncio.run(alice_say.station_device_id_for_room("c=1", "Гостиная"))
    assert result == "0c1ae602-f240-4f0d-ab20-f0cb52cd05ec"


def test_fix_text_limits_and_squeezes() -> None:
    assert alice_say.fix_text("  а   б  ") == "а б"
    assert len(alice_say.fix_text("я" * 300)) == 100


def test_encode_uid_mask_and_error() -> None:
    uid = "a30d1c33-a153-4af5-adef-c3a757907f4b"
    enc = alice_say.encode_uid(uid)
    assert len(enc) == len(uid)
    assert set(enc) <= set("оеаинтсрвлкмдпуяы")
    assert alice_say.encode_uid("0") == "о" and alice_say.encode_uid("-") == "ы"
    assert alice_say.encode_uid("f") == "я"
    try:
        alice_say.encode_uid("zz")
        raise AssertionError("нужен ValueError на недопустимом символе")
    except ValueError:
        pass


def test_tts_scenario_payload_structure() -> None:
    payload = alice_say.tts_scenario_payload(
        "SA voice " + DEV, alice_say.encode_uid(DEV) + "с", DEV, 'привет "мир"'
    )
    obj = json.loads(payload)
    assert obj["name"] == "SA voice " + DEV
    assert obj["triggers"][0]["trigger"]["type"] == "scenario.trigger.voice"
    assert obj["triggers"][0]["trigger"]["value"] == alice_say.encode_uid(DEV) + "с"
    item = obj["steps"][0]["parameters"]["items"][0]
    assert item["id"] == DEV and item["type"] == "step.action.item.device"
    cap = item["value"]["capabilities"][0]
    assert cap["type"] == "devices.capabilities.quasar"
    assert cap["state"] == {"instance": "tts", "value": {"text": 'привет "мир"'}}


def test_find_scenario_id_nested_json() -> None:
    """Вложенный ответ /m/user/scenarios (кейс владельца 15.12): прежний
    регэксп [^{}] между id и name ломался на вложенных triggers/steps —
    «ХА 0c1ae602…» не находился, мост пытался СОЗДАТЬ сценарий
    (404 DEVICE_NOT_FOUND → тишина). JSON-обход находит id в любом порядке."""
    body = json.dumps({
        "id": "home1",
        "scenarios": [{
            "id": "s42",
            "is_active": True,
            "triggers": [{"trigger": {"type": "scenario.trigger.voice",
                                      "value": "набор букв"}}],
            "steps": [{"type": "scenarios.steps.actions.v2"}],
            "name": "ХА 0c1ae602-f240-4f0d-ab20-f0cb52cd05ec",
        }],
    })
    name = "ХА 0c1ae602-f240-4f0d-ab20-f0cb52cd05ec"
    assert alice_say.find_scenario_id(body, name) == "s42"
    # прежний регэксп на этом теле действительно ломался (регрессия)
    import re as _re
    quoted = _re.escape(name)
    assert not _re.search(r'\{"id":"([^"]+)"[^{}]*?"name":"' + quoted, body), (
        "регрессия: регэксп не должен находить это тело"
    )


def test_find_scenario_id_both_orders() -> None:
    body1 = '[{"id":"s1","name":"SA voice ' + DEV + '"}]'
    body2 = '{"scenarios":[{"name":"ХА ' + DEV + '","id":"s2"}]}'
    assert alice_say.find_scenario_id(body1, "SA voice " + DEV) == "s1"
    assert alice_say.find_scenario_id(body2, "ХА " + DEV) == "s2"
    assert alice_say.find_scenario_id("[]", "SA voice " + DEV) is None


def test_parse_csrf_tolerates_escaped_quotes() -> None:
    assert alice_say.parse_csrf('var a={"csrfToken2":"tok123"}') == "tok123"
    assert alice_say.parse_csrf('x = {"csrfToken2\\": "tok456"}') == "tok456"
    try:
        alice_say.parse_csrf("нет токена")
        raise AssertionError("нужна AliceSayError")
    except alice_say.AliceSayError:
        pass


# --- voice_say (HTTP подменён) -----------------------------------------------


def test_voice_say_validation_errors() -> None:
    ctx = _ctx()
    r1 = asyncio.run(alice_say.voice_say(ctx, DEV, "  "))
    assert r1 == "ERROR пустой текст"
    r2 = asyncio.run(alice_say.voice_say(ctx, None, "текст"))
    assert r2 == "ERROR нет параметра alice"
    r3 = asyncio.run(alice_say.voice_say(_FakeCtx(_FakeProvider("")), DEV, "текст"))
    assert r3.startswith("ERROR AliceSay: cookies не заданы")


def test_voice_say_happy_path_scenario_exists() -> None:
    _reset()
    list_body = '[{"id":"s9","name":"SA voice ' + DEV + '"}]'
    calls, fake = _patch_http([
        (200, list_body),                  # GET scenarios → найден (csrf не нужен)
        (200, '{"csrfToken2":"c1"}'),      # yandex.ru/iot → csrf (для PUT)
        (200, "{}"),                       # PUT v3 (обновление текста)
        (200, "{}"),                       # POST actions (запуск)
    ])
    alice_say._http_full = fake
    result = asyncio.run(alice_say.voice_say(_ctx(), DEV, "проверка связи"))
    assert result == "ALICE ok"
    methods = [c[0] for c in calls]
    assert methods == ["GET", "GET", "PUT", "POST"]
    assert calls[2][1].endswith("/m/v3/user/scenarios/s9")


def test_voice_say_creates_scenario_when_missing() -> None:
    _reset()
    calls, fake = _patch_http([
        (200, "[]"),                       # GET scenarios → пусто (csrf не нужен)
        (200, '{"csrfToken2":"c1"}'),      # yandex.ru/iot → csrf (для POST v4)
        (200, '{"scenario_id":"new1"}'),   # POST v4 (создание)
        (200, "{}"),                       # POST actions
    ])
    alice_say._http_full = fake
    result = asyncio.run(alice_say.voice_say(_ctx(), DEV, "тест"))
    assert result == "ALICE ok"
    assert calls[2][1].endswith("/m/v4/user/scenarios")
    assert calls[3][1].endswith("/m/user/scenarios/new1/actions")


def test_voice_say_http_error_is_error_text() -> None:
    _reset()
    calls, fake = _patch_http([
        (500, "boom"),
    ])
    alice_say._http_full = fake
    result = asyncio.run(alice_say.voice_say(_ctx(), DEV, "тест"))
    assert result.startswith("ERROR AliceSay: список сценариев HTTP 500")


def test_request_retries_on_403_with_fresh_csrf() -> None:
    """403 → сброс csrf + повтор (до 3 попыток). Для GET csrf-заголовок не
    нужен вовсе (как java exec: x-csrf-token только на мутациях)."""
    _reset()
    calls, fake = _patch_http([
        (403, "раз"),
        (200, "[]"),
    ])
    alice_say._http_full = fake
    status, _ = asyncio.run(
        alice_say._request("GET", "https://x/scenarios", None, "c")
    )
    assert status == 200
    assert calls == [("GET", "https://x/scenarios"), ("GET", "https://x/scenarios")]
    assert alice_say._csrf is None, "после 403 csrf сброшен"


def test_cookie_header_absorbs_set_cookies() -> None:
    """Браузерная имитация: Set-Cookie от страниц Яндекса уходят в Cookie
    последующих мутаций (антифрод-куки Quasar)."""
    alice_say._extra_cookies.clear()
    alice_say._extra_cookies["spravka"] = "s123"
    h = alice_say._cookie_header("Session_id=abc; yandexuid=1")
    assert "Session_id=abc" in h and "yandexuid=1" in h and "spravka=s123" in h
    alice_say._extra_cookies.clear()
    assert "spravka" not in alice_say._cookie_header("Session_id=abc")


def test_request_mutation_adds_csrf_header() -> None:
    """POST: сначала тянет csrf с yandex.ru/iot и передаёт его в заголовках."""
    _reset()
    seen: dict[str, str] = {}

    async def fake(method, url, body, headers):
        seen[url] = dict(headers)
        if url == "https://yandex.ru/iot":
            return 200, '{"csrfToken2":"tok"}', []
        return 200, "{}", []

    alice_say._http_full = fake
    status, _ = asyncio.run(
        alice_say._request("POST", "https://x/actions", "{}", "c")
    )
    assert status == 200
    assert seen["https://yandex.ru/iot"].get("x-csrf-token") is None
    assert seen["https://x/actions"].get("x-csrf-token") == "tok"
    assert seen["https://x/actions"].get("Origin") == "https://iot.quasar.yandex.ru"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print(f"OK: {len(tests)} тестов voice_say (alice_say.py) прошли")

