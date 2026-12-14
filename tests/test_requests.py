"""Тесты журнала действий (requests_log.log_event, /requests, _cmd_source).

Значки источников: 🔴 root (станция) · 🔵 Раз Два · 🟢 УДЯ · 🟠 Tasker ·
🟡 BT-пульт. /cmd с IP станции → root (BT-специфичные action → bt),
с RAW tasker_ip → tasker. Файл events переживает вызовы, clear удаляет.
Запуск: python3 tests/test_requests.py  (или pytest)
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

from aiohttp import web

BASE = Path(__file__).resolve().parent.parent
BRIDGE = BASE / "yandex_bridge"
sys.path.insert(0, str(BRIDGE))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, BRIDGE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ma_api = _load("ma_api")
device_ids = _load("device_ids")
config_mod = _load("config")
requests_log = _load("requests_log")
stations_mod = _load("stations")
context_mod = _load("context")
phrases = _load("phrases")
alice_handler = _load("alice_handler")

PhraseServer = phrases.PhraseServer


class _FakeProvider:
    def __init__(self, stations_raw: str = "", tasker_ip: str = "192.168.1.126") -> None:
        self._stations_raw = stations_raw
        self._tasker_ip = tasker_ip
        self.instance_id = "yandex_test"

    def stations_raw(self) -> str:
        return self._stations_raw


class _FakeMass:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def get_raw_provider_config_value(self, iid, key, default=None):
        return self.store.get(key, default)


class _FakeCtx:
    def __init__(self, provider) -> None:
        self.provider = provider
        self.mass = _FakeMass()
        self.rooms: dict[str, str] = {}
        self.uid = "409821939"


STATIONS_RAW = (
    '{"stations":[{"ip":"192.168.1.105"},{"ip":"192.168.1.110"},'
    '{"ip":"192.168.1.115"},{"ip":"192.168.1.122"}],"sshPassword":"pw"}'
)


def _srv(provider) -> PhraseServer:
    srv = PhraseServer(_FakeCtx(provider), port=0)
    srv._check_yandex_name = lambda token: asyncio.sleep(0, result="K")
    return srv


# --- log_event / read_events / clear ------------------------------------------


def test_log_event_format_and_order() -> None:
    requests_log.clear_events()
    requests_log.log_event("root", "/cmd next Гостиная", "ma next OK")
    requests_log.log_event("razdva", "[Гостиная] включи depeche mode", "Depeche Mode")
    requests_log.log_event("udya", "Гостиная: Дальше=1", "")
    requests_log.log_event("bt", "/cmd play_pause Спальня", "")
    requests_log.log_event("tasker", "/cmd scene=night", "")
    requests_log.log_event("unknown_src", "что-то", "")
    events = requests_log.read_events()
    assert len(events) == 6 and events[0].endswith("что-то"), "новые сверху"
    joined = "\n".join(events)
    for piece in (
        "🔴 [root (станция)] /cmd next Гостиная → ma next OK",
        "🔵 [Раз Два] [Гостиная] включи depeche mode → Depeche Mode",
        "🟢 [УДЯ] Гостиная: Дальше=1",
        "🟡 [BT-пульт] /cmd play_pause Спальня",
        "🟠 [Tasker] /cmd scene=night",
        "⚪ [источник?] что-то",
    ):
        assert piece in joined, piece
    udya_i = next(i for i, e in enumerate(events) if "🟢 [УДЯ]" in e)
    unk_i = next(i for i, e in enumerate(events) if "⚪" in e)
    assert unk_i < udya_i, "новые сверху"


def test_clear_events() -> None:
    requests_log.log_event("root", "x")
    requests_log.clear_events()
    assert requests_log.read_events() == []


# --- _cmd_source: определение источника /cmd -----------------------------------


def test_cmd_source_stations_root_and_bt() -> None:
    prov = _FakeProvider(STATIONS_RAW)
    srv = _srv(prov)
    assert srv._cmd_source("whats_playing_text", "192.168.1.115") == "root"
    assert srv._cmd_source("next", "192.168.1.115") == "root", (
        "next/prev со станции неотличимы от пульта — помечаются root"
    )
    assert srv._cmd_source("play_pause", "192.168.1.115") == "bt"
    assert srv._cmd_source("vol_up", "192.168.1.122") == "bt"


def test_cmd_source_tasker_and_other() -> None:
    prov = _FakeProvider(STATIONS_RAW, tasker_ip="192.168.1.126")
    prov.mass = type("M", (), {"config": type(
        "C", (), {"get_raw_provider_config_value": lambda s, i, k, d=None: "192.168.1.126"}
    )()})()
    srv = _srv(prov)
    srv.ctx.mass = prov.mass
    assert srv._cmd_source("scene=night", "192.168.1.126") == "tasker"
    assert srv._cmd_source("next", "10.0.0.9") == "other"
    assert srv._cmd_source("", "192.168.1.115") == "other"


# --- страница /requests ---------------------------------------------------------


def test_requests_page_renders_events() -> None:
    requests_log.clear_events()
    requests_log.log_event("root", "/cmd next Гостиная", "ma next OK")
    prov = _FakeProvider(STATIONS_RAW)
    srv = _srv(prov)
    page = asyncio.run(srv._handle_requests(_FakeReq())).text
    assert "Журнал действий (все входящие)" in page
    assert "🔴 [root (станция)] /cmd next Гостиная → ma next OK" in page
    assert "История запросов «включи …»" in page
    assert "/requests_clear" in page


class _FakeReq:
    async def post(self):
        return {}


def test_requests_clear_route() -> None:
    requests_log.log_event("bt", "/cmd play_pause X")
    prov = _FakeProvider(STATIONS_RAW)
    srv = _srv(prov)
    try:
        asyncio.run(srv._handle_requests_clear(_FakeReq()))
        raise AssertionError("ожидался HTTPFound")
    except web.HTTPFound as found:
        assert found.headers["Location"] == "/requests"
    assert requests_log.read_events() == []


if __name__ == "__main__":
    import traceback

    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception:  # noqa: BLE001
                failed += 1
                print(f"FAIL {name}")
                traceback.print_exc()
    sys.exit(1 if failed else 0)
