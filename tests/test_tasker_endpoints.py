"""Тесты Tasker-эндпоинтов (phrases.py): /jsonrpc.js (favorites ≤20),
stop_all, spotify_link, get_playlist, get_refresh_json.

Контракт по sa_client Tasker.java + tasker/squeeze_v50.prj.xml: список
избранного — result.loop_loop[].name (Tasker парсит его регэкспом), выбор
пункта играет штатный /cmd?action=channel&value=<индекс>; refresh-JSON —
ключи PLAYLIST/PLAYERS_PLAY/PLAYERS_STOP/ROOMSPLAYERS/MODES/SYNCS/SEPARATES/
NOWPLAYING/NOWPLAYINGTV/CURRENTVOLUME/CURRENTPLAYER/CURRENTROOM.
HTTP/сеть не используются — фейки MA (приём tests/test_phrases.py).
Запуск: python3 tests/test_tasker_endpoints.py  (или pytest)
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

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


ma_api = _load("ma_api")
device_ids = _load("device_ids")
config = _load("config")
phrases = _load("phrases")

handle_phrase = phrases.handle_phrase


# --- фейки -------------------------------------------------------------------


class _Item:
    def __init__(self, name: str, uri: str = "", artist: str = "") -> None:
        self.name = name
        self.uri = uri
        self.artist = artist


class _State:
    def __init__(self, value: str) -> None:
        self.value = value


class _FakePlayer:
    def __init__(self, pid: str, name: str, playback: str = "idle",
                 available: bool = True, volume: int = 10) -> None:
        self.player_id = pid
        self.name = name
        self.available = available
        self.volume_level = volume
        self.playback_state = _State(playback)
        self.synced_to = None


class _FakePlayers:
    def __init__(self, players: list[_FakePlayer]) -> None:
        self._players = {p.player_id: p for p in players}

    def all_players(self) -> list[_FakePlayer]:
        return list(self._players.values())

    def get_player(self, pid: str):
        return self._players.get(pid)


class _FakeChannelCtl:
    def __init__(self, items: list) -> None:
        self._items = items

    async def library_items(self, favorite=None, **kwargs):
        return list(self._items)


class _FakeMusic:
    def __init__(self, radios: list = None) -> None:
        self.radios = _FakeChannelCtl(radios or [])

    async def get_item_by_uri(self, uri: str):
        for it in self.radios._items:
            if it.uri == uri:
                return it
        raise KeyError(uri)

    async def search(self, *a, **k):  # не используется в этих тестах
        return None


class _FakeAuth:
    """webserver.auth: admin с sidebar.shortcuts (как читает ma_api)."""

    def __init__(self, shortcuts: list[str]) -> None:
        self._shortcuts = shortcuts

    async def list_users(self):
        return [
            SimpleNamespace(
                role=SimpleNamespace(value="admin"),
                preferences={"sidebar.shortcuts": list(self._shortcuts)},
            )
        ]


class _FakeWebserver:
    def __init__(self, shortcuts: list[str]) -> None:
        self.auth = _FakeAuth(shortcuts)


class _FakeQueues:
    def __init__(self, items=None, current=None) -> None:
        self.items = items or []
        self.current_item = current
        self.played: list[tuple[str, object]] = []

    async def play_media(self, queue_id: str, media, option=None) -> None:
        self.played.append((queue_id, media))

    def get_active_queue(self, player_id: str):  # СИНХРОННЫЙ (MA)
        return self


class _FakeMass:
    def __init__(self, players: list[_FakePlayer], radios: list = None,
                 shortcuts: list[str] = None, queue_items=None,
                 queue_current=None) -> None:
        self.players = _FakePlayers(players)
        self.music = _FakeMusic(radios)
        self.webserver = _FakeWebserver(shortcuts or [])
        self.player_queues = _FakeQueues(queue_items, queue_current)
        self.config = _FakeConfig()


class _FakeConfig:
    """mass.config: RAW-хранилище (separates и пр.)."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def get_raw_provider_config_value(self, instance_id: str, key: str, default=None):
        return self.store.get(key, default)


class _FakeProvider:
    def __init__(self, channel_source: str | None = None,
                 store: dict | None = None) -> None:
        self.channel_source = channel_source
        self.instance_id = "inst1"
        self.store = store if store is not None else {}

    def _update_config_value(self, key: str, value, encrypted: bool = False,
                             immediate: bool = False) -> None:
        self.store[key] = str(value)


class _FakeCtx:
    def __init__(self, mass, provider=None) -> None:
        self.provider = provider
        self.mass = mass
        self.rooms = {"Душ": "p1", "Гараж": "p2"}
        self.uid = "409821939"

    def resolve_player_id(self, room: str) -> str | None:
        return self.rooms.get(room)


class _FakeRequest:
    """request.json() → body; request.can_read_body; request.method."""

    def __init__(self, body=None, method: str = "POST") -> None:
        self._body = body
        self.can_read_body = body is not None
        self.method = method

    async def json(self):
        return self._body


def _srv(ctx):
    srv = phrases.PhraseServer(ctx, port=0)
    srv._check_yandex_name = lambda token: asyncio.sleep(0, result="Константин")
    return srv


# --- /jsonrpc.js: favorites ≤20 ----------------------------------------------


def _radios(n: int) -> list[_Item]:
    return [_Item(f"Радио {i + 1}", f"radio://{i + 1}") for i in range(n)]


def test_jsonrpc_favorites_from_favorite_radios() -> None:
    ctx = _FakeCtx(_FakeMass([], radios=_radios(3)))
    srv = _srv(ctx)
    resp = asyncio.run(srv._handle_jsonrpc(_FakeRequest({
        "id": 7, "method": "slim.request",
        "params": ["", ["favorites", "items", "0", "20", "want_url:1"]],
    })))
    data = json.loads(resp.text)
    assert data["id"] == 7
    loop = data["result"]["loop_loop"]
    assert [it["name"] for it in loop] == ["Радио 1", "Радио 2", "Радио 3"]


def test_jsonrpc_favorites_from_shortcuts() -> None:
    items = [
        _Item("a", "library://radio/a"),
        _Item("b", "library://radio/b"),
        _Item("c", "library://radio/c"),
    ]
    ctx = _FakeCtx(_FakeMass([], radios=items,
                             shortcuts=[i.uri for i in items]))
    srv = _srv(ctx)
    srv.ctx.provider = _FakeProvider(channel_source="shortcuts")
    resp = asyncio.run(srv._handle_jsonrpc(_FakeRequest({
        "id": 1, "method": "slim.request",
        "params": ["", ["favorites", "items", "0", "20"]],
    })))
    loop = json.loads(resp.text)["result"]["loop_loop"]
    assert [it["name"] for it in loop] == ["a", "b", "c"]


def test_jsonrpc_favorites_capped_at_20() -> None:
    ctx = _FakeCtx(_FakeMass([], radios=_radios(30)))
    srv = _srv(ctx)
    resp = asyncio.run(srv._handle_jsonrpc(_FakeRequest({
        "id": 2, "method": "slim.request",
        "params": ["", ["favorites", "items", "0", "50", "want_url:1"]],
    })))
    loop = json.loads(resp.text)["result"]["loop_loop"]
    assert len(loop) == 20, "владелец: не более 20 записей"


def test_jsonrpc_non_favorites_method_empty() -> None:
    ctx = _FakeCtx(_FakeMass([], radios=_radios(3)))
    srv = _srv(ctx)
    resp = asyncio.run(srv._handle_jsonrpc(_FakeRequest({
        "id": 3, "method": "slim.request",
        "params": ["", ["status", "0", "100"]],
    })))
    assert json.loads(resp.text)["result"]["loop_loop"] == []


# --- stop_all / spotify_link -------------------------------------------------


def test_stop_all_pauses_all_rooms() -> None:
    """stop_all = пауза каждой привязанной комнаты (через ctx.do_command)."""
    from context import LocalSimContext
    ctx = LocalSimContext(uid="409821939", rooms=["Душ", "Улица"])
    called = []

    async def fake_do(room, inst, val, rel):
        called.append(room)
        return True

    ctx.do_command = fake_do
    text = asyncio.run(handle_phrase(ctx, {"action": "stop_all"}))
    assert text == "MA: пауза на 2/2"
    assert sorted(called) == ["Душ", "Улица"]


def test_stop_all_no_rooms() -> None:
    ctx = _FakeCtx(_FakeMass([]))
    ctx.rooms = {}
    text = asyncio.run(handle_phrase(ctx, {"action": "stop_all"}))
    assert text == "MA: комнат не найдено"


def test_spotify_link_plays_uri() -> None:
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер")])
    ctx = _FakeCtx(mass)
    text = asyncio.run(handle_phrase(ctx, {
        "action": "spotify_link", "player": "Душ",
        "value": "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC?si=abc",
    }))
    assert text == "MA: играю трек по ссылке"
    assert mass.player_queues.played == [("p1", "spotify:track:4uLU6hMCjMI75M1A2tKUQC")]


def test_spotify_link_uri_form_and_album() -> None:
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")])
    ctx = _FakeCtx(mass)
    text = asyncio.run(handle_phrase(ctx, {
        "action": "spotify_link", "room": "Гараж",
        "value": "spotify:album:2noFfgzCQsbn8bX0S3Yj6D",
    }))
    assert "альбом" in text
    assert mass.player_queues.played == [("p2", "spotify:album:2noFfgzCQsbn8bX0S3Yj6D")]


def test_spotify_link_no_link() -> None:
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер")])
    text = asyncio.run(handle_phrase(_FakeCtx(mass), {
        "action": "spotify_link", "player": "Душ", "value": "просто текст",
    }))
    assert "нет ссылки" in text


# --- get_playlist / get_refresh_json ----------------------------------------


def _queue_mass(current_index: int = 2):
    items = [
        _Item(f"Track {i + 1}", f"uri://{i + 1}", artist=f"Artist {i + 1}")
        for i in range(5)
    ]
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер")])
    mass.player_queues.items = items
    mass.player_queues.current_item = items[current_index]
    return mass


def test_get_playlist_numbered_with_current_marker() -> None:
    mass = _queue_mass(current_index=2)
    text = asyncio.run(handle_phrase(_FakeCtx(mass), {
        "action": "get_playlist", "player": "Душ", "value": "10",
    }))
    rows = text.split(", ")
    assert rows[2].startswith(">3."), "текущая позиция помечена >"
    assert rows[0] == "1. Track 1" and rows[4] == "5. Track 5"


def test_get_playlist_window_and_empty() -> None:
    mass = _queue_mass(current_index=3)
    text = asyncio.run(handle_phrase(_FakeCtx(mass), {
        "action": "get_playlist", "player": "Душ", "value": "2",
    }))
    rows = text.split(", ")
    assert len(rows) == 2, "окно value строк вокруг текущей"
    assert rows[0] == ">4. Track 4" and rows[1] == "5. Track 5"
    empty_mass = _FakeMass([_FakePlayer("p1", "Душ-спикер")])
    empty_mass.player_queues.items = []
    empty_mass.player_queues.current_item = None
    empty = asyncio.run(handle_phrase(_FakeCtx(empty_mass), {
        "action": "get_playlist", "player": "Душ",
    }))
    assert empty == "empty"


def test_get_refresh_json_keys_and_values() -> None:
    mass = _FakeMass([
        _FakePlayer("p1", "Душ-спикер", playback="playing", volume=30),
        _FakePlayer("p2", "Гараж-спикер", playback="paused"),
    ])
    ctx = _FakeCtx(mass)
    raw = asyncio.run(handle_phrase(ctx, {
        "action": "get_refresh_json", "player": "Душ", "value": "10",
    }))
    data = json.loads(raw)
    for key in ("PLAYLIST", "PLAYERS_PLAY", "PLAYERS_STOP", "ROOMSPLAYERS",
                "MODES", "SYNCS", "SEPARATES", "NOWPLAYING", "NOWPLAYINGTV",
                "CURRENTVOLUME", "CURRENTPLAYER", "CURRENTROOM"):
        assert key in data, key
    assert data["ROOMSPLAYERS"] == "Душ,Гараж"
    assert data["MODES"] == "play,pause"
    assert data["PLAYERS_PLAY"] == "Душ-спикер"
    assert data["CURRENTPLAYER"] == "Душ-спикер"
    assert data["CURRENTVOLUME"] == "30"
    assert data["CURRENTROOM"] == "Душ"
    assert data["PLAYLIST"] == "empty"


def test_yandex_handler_ignores_tasker_routes() -> None:
    """УДЯ-обработчик не должен тянуть /jsonrpc.js (это наш маршрут)."""
    yandex_handler = _load("yandex_handler")
    resp = asyncio.run(yandex_handler.handle_envelope({
        "correlationId": "x",
        "request": {"method": "POST", "path": "/jsonrpc.js",
                    "headers": "", "body": "{}"},
    }, _FakeCtx(_FakeMass([]))))
    assert resp is None, "УДЯ-конверт /jsonrpc.js не маршрутизируется"





# --- separates: пользовательский флаг «Отдельно» (RAW-ключ separates) -------


def _ctx_with_store():
    mass = _FakeMass([
        _FakePlayer("p1", "Душ-спикер", playback="playing", volume=30),
        _FakePlayer("p2", "Гараж-спикер", playback="paused"),
    ])
    ctx = _FakeCtx(mass)
    return mass, ctx


def test_separates_default_false() -> None:
    """Дефолт: пользователь ничего не менял → SEPARATES false у всех."""
    ctx = _FakeCtx(_FakeMass([
        _FakePlayer("p1", "Душ-спикер", playback="playing"),
        _FakePlayer("p2", "Гараж-спикер", playback="paused"),
    ]))
    raw = asyncio.run(handle_phrase(ctx, {
        "action": "get_refresh_json", "player": "Душ", "value": "10",
    }))
    data = json.loads(raw)
    assert data["SEPARATES"] == "false,false", "дефолт false, не из состояния группы"


def test_separate_on_off_flow() -> None:
    """«отдельно» → флаг p1=true (persist) + SEPARATES true,false;
    «вместе» → флаг false. Отдельно также разгруппировывает."""
    mass = _FakeMass([
        _FakePlayer("p1", "Душ-спикер", playback="playing"),
        _FakePlayer("p2", "Гараж-спикер", playback="paused"),
    ])
    provider = _FakeProvider(channel_source=None, store=mass.config.store)
    ctx = _FakeCtx(mass)
    ctx.provider = provider
    asyncio.run(handle_phrase(ctx, {"action": "separate_on", "player": "Душ"}))
    assert json.loads(mass.config.store["separates"]) == {"p1": True}
    raw = asyncio.run(handle_phrase(ctx, {
        "action": "get_refresh_json", "player": "Душ", "value": "10",
    }))
    assert json.loads(raw)["SEPARATES"] == "true,false"
    asyncio.run(handle_phrase(ctx, {"action": "separate_off", "player": "Душ"}))
    raw = asyncio.run(handle_phrase(ctx, {
        "action": "get_refresh_json", "player": "Душ", "value": "10",
    }))
    assert json.loads(raw)["SEPARATES"] == "false,false"


def test_separate_on_by_room_and_persist_shape() -> None:
    """room= тоже резолвится; в хранилище только имя RAW-ключа separates."""
    mass = _FakeMass([
        _FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер"),
    ])
    provider = _FakeProvider(channel_source=None, store=mass.config.store)
    ctx = _FakeCtx(mass)
    ctx.provider = provider
    asyncio.run(handle_phrase(ctx, {"action": "separate_on", "room": "Гараж"}))
    assert json.loads(mass.config.store["separates"]) == {"p2": True}


# --- страница /tasker и настройки (SettingsTasker) ---------------------------


class _FakeFormRequest:
    """POST-запрос с формой: request.post() → dict."""

    def __init__(self, form: dict, method: str = "POST") -> None:
        self._form = form
        self.method = method

    async def post(self):
        return dict(self._form)


def test_tasker_page_settings_and_instruction() -> None:
    ctx = _FakeCtx(_FakeMass([_FakePlayer("p1", "Душ-спикер")]))
    srv = _srv(ctx)
    resp = asyncio.run(srv._handle_tasker(_FakeRequest(method="GET")))
    body = resp.text
    assert "/tasker_save" in body, "форма настроек"
    assert "192.168.1.126" in body and "1821" in body, "дефолты как в java"
    assert "tasker_refresh" in body and "tasker_add_player_name" in body
    assert "root" in body, "значок root у функций рут-колонок"
    assert "Lyrion Music Server" in body, "УДЯ-навык в инструкции"
    assert "%SERVER" in body and "/jsonrpc.js" in body, "инструкция Tasker"
    assert "/razdva" in body, "голосовой поиск через навык раз два"
    assert "Что играет" in body, "озвучка ответа упомянута"


def test_tasker_save_persists_raw_keys() -> None:
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер")])
    provider = _FakeProvider(store=mass.config.store)
    ctx = _FakeCtx(mass, provider=provider)
    srv = _srv(ctx)
    resp = asyncio.run(srv._handle_tasker_save(_FakeFormRequest({
        "tasker_refresh": "false",
        "tasker_add_player_name": "true",
        "tasker_ip": "192.168.1.50",
        "tasker_port": "abc",  # нечисловой порт → дефолт
    })))
    assert resp.status == 302 and resp.headers["Location"] == "/tasker"
    assert provider.store["tasker_refresh"] == "false"
    assert provider.store["tasker_add_player_name"] == "true"
    assert provider.store["tasker_ip"] == "192.168.1.50"
    assert provider.store["tasker_port"] == "1821", "битый порт → дефолт"
    page = asyncio.run(srv._handle_tasker(_FakeRequest(method="GET"))).text
    assert "192.168.1.50" in page


# --- колбэк обновления виджетов ----------------------------------------------


class _PostRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, url: str, payload: str, timeout: float = 5.0) -> None:
        self.calls.append((url, payload))


def test_tasker_notify_posts_pleer_room() -> None:
    ctx = _FakeCtx(_FakeMass([_FakePlayer("p1", "Душ-спикер")]))
    rec = _PostRecorder()
    saved = phrases._http_post_json
    phrases._http_post_json = rec
    try:
        asyncio.run(phrases._tasker_notify(ctx, "Душ-спикер", "Душ"))
    finally:
        phrases._http_post_json = saved
    assert rec.calls == [("http://192.168.1.126:1821/",
                          '{"pleer": "Душ-спикер", "room": "Душ"}')]


def test_tasker_notify_disabled_or_bad_port_skips() -> None:
    ctx = _FakeCtx(_FakeMass([_FakePlayer("p1", "Душ-спикер")]))
    ctx._tasker_raw = {"tasker_refresh": "false"}
    rec = _PostRecorder()
    saved = phrases._http_post_json
    phrases._http_post_json = rec
    try:
        asyncio.run(phrases._tasker_notify(ctx, "Душ-спикер", "Душ"))
        ctx._tasker_raw = {"tasker_refresh": "true", "tasker_port": "abc"}
        asyncio.run(phrases._tasker_notify(ctx, "Душ-спикер", "Душ"))
    finally:
        phrases._http_post_json = saved
    assert rec.calls == [], "выключен/битый порт — пинга нет"


def test_tasker_notify_for_params_whitelist_and_resolve() -> None:
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер"),
                      _FakePlayer("p2", "Гараж-спикер")])
    ctx = _FakeCtx(mass)
    rec = _PostRecorder()
    saved = phrases._http_post_json
    phrases._http_post_json = rec
    try:
        # read-only действие НЕ уведомляет (иначе цикл с таском Refresh)
        asyncio.run(phrases._tasker_notify_for_params(
            ctx, {"action": "get_refresh_json", "player": "Душ"}))
        assert rec.calls == []
        # транспортное — уведомляет с именами плеера и комнаты
        asyncio.run(phrases._tasker_notify_for_params(
            ctx, {"action": "next", "player": "Душ"}))
        assert len(rec.calls) == 1
        payload = json.loads(rec.calls[0][1])
        assert payload == {"pleer": "Душ-спикер", "room": "Душ"}
        # stop_all — пустые имена (как ActionsAsync в java)
        asyncio.run(phrases._tasker_notify_for_params(ctx, {"action": "stop_all"}))
        assert json.loads(rec.calls[-1][1]) == {"pleer": "", "room": ""}
    finally:
        phrases._http_post_json = saved


def test_refresh_room_player_name_toggle() -> None:
    ctx = _FakeCtx(_FakeMass([_FakePlayer("p1", "Душ-спикер")]))
    data = asyncio.run(phrases._tasker_refresh_data(
        ctx, {"player": "Душ", "value": "3"}))
    assert data["ROOMSPLAYERS"] == "Душ,Гараж", "дефолт: только комнаты"
    ctx._tasker_raw = {"tasker_add_player_name": "true"}
    data = asyncio.run(phrases._tasker_refresh_data(
        ctx, {"player": "Душ", "value": "3"}))
    assert data["ROOMSPLAYERS"] == "Душ - Душ-спикер,Гараж"


# --- Tasker-колонка «Скрыть/Показать» (tasker_hidden) ------------------------


def test_refresh_excludes_hidden_players() -> None:
    """Скрытый плеер не попадает в refresh: ни в иконки комнат, ни в списки."""
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер"),
                      _FakePlayer("p2", "Гараж-спикер")])
    ctx = _FakeCtx(mass)
    ctx.rooms = {"Душ": "p1", "Гараж": "p2"}
    ctx._tasker_hidden_raw = ["p1"]
    data = asyncio.run(phrases._tasker_refresh_data(
        ctx, {"player": "Душ", "value": "3"}))
    assert data["ROOMSPLAYERS"] == "Гараж", "иконка скрытого плеера убрана"
    assert data["PLAYERS_PLAY"] == "all players stop" and "Душ-спикер" not in data["PLAYERS_STOP"]
    assert data["PLAYERS_STOP"] == "Гараж-спикер"
    # явный выбор скрытого игнорируется → CURRENTPLAYER не скрытый
    assert data["CURRENTPLAYER"] == "Гараж-спикер"


def test_tasker_hide_toggle_and_page_button() -> None:
    """POST /tasker_hide — toggle в RAW tasker_hidden; кнопка меняет надпись
    Скрыть↔Показать; page не содержит колонку player_id, содержит Tasker."""
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер")])
    ctx = _FakeCtx(mass)
    srv = _srv(ctx)
    resp = asyncio.run(srv._handle_tasker_hide(_FakeFormRequest(
        {"player_id": "p1", "back": "/"})))
    assert resp.status == 302 and resp.headers["Location"] == "/"
    assert ctx._tasker_hidden_raw == ["p1"]
    page = srv._players_html(["Душ"], {})
    # скоуп на ячейку Tasker: в колонке «MA» легитимно есть своя кнопка Скрыть
    task_cell = page.split("action='/tasker_hide'", 1)[1].split("</td>", 1)[0]
    assert ">Скрыть<" not in task_cell and ">Показать<" in task_cell, "скрыт → кнопка Показать"
    # повторное нажатие — вернуть
    asyncio.run(srv._handle_tasker_hide(_FakeFormRequest(
        {"player_id": "p1", "back": "/"})))
    assert ctx._tasker_hidden_raw == []
    page = srv._players_html(["Душ"], {})
    task_cell = page.split("action='/tasker_hide'", 1)[1].split("</td>", 1)[0]
    assert ">Скрыть<" in task_cell and ">Показать<" not in task_cell


def test_players_table_pid_under_name_and_tasker_header() -> None:
    ctx = _FakeCtx(_FakeMass([_FakePlayer("p1", "Душ-спикер")]))
    srv = _srv(ctx)
    page = srv._players_html(["Душ"], {})
    assert "<th>Tasker</th>" in page
    assert "<th>player_id</th>" not in page, "player_id переехал в первую колонку"
    assert "<br><small style='color:#888'>p1</small></td>" in page, "pid под именем"


def test_root_page_oblako_renamed() -> None:
    """«Облако (WS sa_server)» → «Облако»."""
    srv = _srv(_FakeCtx(_FakeMass([_FakePlayer("p1", "Душ-спикер")])))
    page = asyncio.run(srv._handle_root(_FakeRequest(method="GET"))).text
    assert "<b>Облако</b>" in page
    assert "WS sa_server" not in page


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print(f"OK: {len(tests)} тестов Tasker-эндпоинтов (phrases.py) прошли")
