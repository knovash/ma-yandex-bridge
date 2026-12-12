"""Тесты журнала запросов (requests_log.py) и страницы /requests.

Контракт (порт SearchRequests/PageRequests sa_client): файл
yandex_bridge/data/search_requests.txt, пары строк
[дд.мм.гггг чч:мм:сс] ЗАПРОС: … / … РЕЗУЛЬТАТ: …, капа 600→300 строк,
страница /requests рисует файл моноширинно («— пока пусто —» если пусто).
Журналируются только поисковые фразы: со станций (phrases._search_play)
и из навыка «раз два» (alice_handler, интент «включи/избранное/радио»).
Запуск: python3 tests/test_requests_log.py  (или pytest)
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "yandex_bridge"))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        name, BASE / "yandex_bridge" / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


requests_log = _load("requests_log")
ma_api = _load("ma_api")
device_ids = _load("device_ids")
config = _load("config")
phrases = _load("phrases")
alice_handler = _load("alice_handler")

handle_phrase = phrases.handle_phrase


class _FakeConfig:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def get_raw_provider_config_value(self, instance_id: str, key: str, default=None):
        return self.store.get(key, default)


class _FakePlayers:
    def all_players(self):
        return []


class _FakeMass:
    def __init__(self) -> None:
        self.players = _FakePlayers()
        self.config = _FakeConfig()


class _FakeCtx:
    def __init__(self) -> None:
        self.provider = None
        self.mass = _FakeMass()
        self.rooms = {}
        self.uid = "1"

    def resolve_player_id(self, room):
        return self.rooms.get(room)


class _FakePageReq:
    pass


def _tmp_file(monkey: dict) -> None:
    tmp = Path(tempfile.mkdtemp()) / "search_requests.txt"
    monkey["file"] = tmp
    requests_log.FILE = tmp


# --- журнал ------------------------------------------------------------------


def test_log_request_and_result() -> None:
    with tempfile.TemporaryDirectory() as d:
        requests_log.FILE = Path(d) / "search_requests.txt"
        requests_log.log_request("[Душ] depeche mode")
        requests_log.log_result("MA: играю артиста по ссылке")
        lines = requests_log.read_lines()
        assert len(lines) == 2
        assert lines[0].endswith("ЗАПРОС: [Душ] depeche mode")
        assert lines[1].endswith("РЕЗУЛЬТАТ: MA: играю артиста по ссылке")
        import re as _re
        assert _re.search(r"\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2} ЗАПРОС:", lines[0]), "таймштамп в начале"


def test_result_strips_newlines_and_caps_200() -> None:
    with tempfile.TemporaryDirectory() as d:
        requests_log.FILE = Path(d) / "search_requests.txt"
        requests_log.log_result("строка1\nстрока2\n" + "x" * 500)
        lines = requests_log.read_lines()
        assert len(lines) == 1
        assert "\n" not in lines[0]
        assert len(lines[0]) <= 260, f"строка длиннее ожидаемого: {len(lines[0])}"


def test_trim_cap() -> None:
    with tempfile.TemporaryDirectory() as d:
        requests_log.FILE = Path(d) / "search_requests.txt"
        for i in range(700):
            requests_log.log_request(f"запрос {i}")
        lines = requests_log.read_lines()
        assert 300 <= len(lines) <= 600, f"файл не ограничен: {len(lines)} строк"
        assert "запрос 699" in lines[-1]


def test_read_empty() -> None:
    with tempfile.TemporaryDirectory() as d:
        requests_log.FILE = Path(d) / "search_requests.txt"
        assert requests_log.read_lines() == []


# --- запись поисковых действий ------------------------------------------------


def test_search_cmd_writes_journal() -> None:
    with tempfile.TemporaryDirectory() as d:
        requests_log.FILE = Path(d) / "search_requests.txt"
        ctx = _FakeCtx()
        ctx.rooms = {"Душ": "p1"}
        # комната без плеера → ответ ERROR, но запрос всё равно в журнале
        text = asyncio.run(handle_phrase(ctx, {
            "action": "spotify_artist", "room": "Душ", "value": "depeche mode",
        }))
        lines = requests_log.read_lines()
        assert any("ЗАПРОС: [Душ] depeche mode" in ln for ln in lines)
        assert any("РЕЗУЛЬТАТ:" in ln for ln in lines)
        assert text.startswith("ERROR") or "играю" in text


def test_radio_station_writes_journal() -> None:
    with tempfile.TemporaryDirectory() as d:
        requests_log.FILE = Path(d) / "search_requests.txt"
        ctx = _FakeCtx()
        asyncio.run(handle_phrase(ctx, {
            "action": "radio_station", "room": "Душ", "value": "европа плюс",
        }))
        lines = requests_log.read_lines()
        assert any("ЗАПРОС: [Душ] европа плюс" in ln for ln in lines)


def test_whats_playing_not_logged() -> None:
    """«что играет» — не поисковый запрос, в журнал не пишется (как в sa_client)."""
    with tempfile.TemporaryDirectory() as d:
        requests_log.FILE = Path(d) / "search_requests.txt"
        ctx = _FakeCtx()
        asyncio.run(handle_phrase(ctx, {"action": "whats_playing", "room": "Душ"}))
        assert requests_log.read_lines() == []


# --- страница /requests -------------------------------------------------------


def test_requests_page_renders_journal() -> None:
    with tempfile.TemporaryDirectory() as d:
        requests_log.FILE = Path(d) / "search_requests.txt"
        requests_log.log_request("[Душ] depeche mode")
        requests_log.log_result("MA: играю артиста по ссылке")
        srv = phrases.PhraseServer(_FakeCtx(), port=0)
        resp = asyncio.run(srv._handle_requests(_FakePageReq()))
        assert "История запросов «включи …»" in resp.text
        assert "ЗАПРОС: [Душ] depeche mode" in resp.text


def test_requests_page_empty() -> None:
    with tempfile.TemporaryDirectory() as d:
        requests_log.FILE = Path(d) / "search_requests.txt"
        srv = phrases.PhraseServer(_FakeCtx(), port=0)
        resp = asyncio.run(srv._handle_requests(_FakePageReq()))
        assert "— пока пусто —" in resp.text


# --- навык «раз два» ----------------------------------------------------------


def test_alice_search_intent_logged() -> None:
    with tempfile.TemporaryDirectory() as d:
        requests_log.FILE = Path(d) / "search_requests.txt"
        ctx = _FakeCtx()
        ctx.rooms = {"Душ": "p1"}
        envelope = {"correlationId": "c1", "request": {"method": "POST", "path": "/alice",
                    "body": json.dumps({"request": {"command": "включи depeche mode"},
                                         "session": {"application": {"application_id": "AAA"}}})}}
        asyncio.run(alice_handler.handle_alice(envelope, ctx))
        lines = requests_log.read_lines()
        assert any("ЗАПРОС: [—] включи depeche mode" in ln for ln in lines)
        assert any("РЕЗУЛЬТАТ:" in ln for ln in lines)


def test_alice_binding_not_logged() -> None:
    """«это комната …» — настройка, в журнал не пишется."""
    with tempfile.TemporaryDirectory() as d:
        requests_log.FILE = Path(d) / "search_requests.txt"
        ctx = _FakeCtx()
        ctx.rooms = {"Душ": "p1"}
        envelope = {"correlationId": "c2", "request": {"method": "POST", "path": "/alice",
                    "body": json.dumps({"request": {"command": "это комната Душ"},
                                         "session": {"application": {"application_id": "AAA"}}})}}
        asyncio.run(alice_handler.handle_alice(envelope, ctx))
        assert requests_log.read_lines() == []


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print(f"OK: {len(tests)} тестов журнала запросов (requests_log.py) прошли")
