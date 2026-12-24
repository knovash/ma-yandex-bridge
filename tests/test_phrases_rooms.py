"""Тесты выбора комнат на странице статуса :8888 (phrases.py) и персиста привязок.

Выбор «как в sa_client» (PageGeneral.playerRooms → ma_player_room_set): форма на
строку плеера, select с «— нет —» + комнаты из УДЯ /user/info, ok → POST /rooms →
provider.set_player_room (room_<player_id> для всех плееров + ресинк legacy
CONF_ROOMS, без рестарта). Провайдер тестируется на реальном классе с подменой
music_assistant*-модулей (проверяется семантика записи, включая legacy-ресинк —
иначе снятая привязка воскресла бы из legacy-фолбэка в _collect_rooms).
Запуск: python3 tests/test_phrases_rooms.py  (или pytest)
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path

from aiohttp import web

BASE = Path(__file__).resolve().parent.parent
BRIDGE = BASE / "yandex_bridge"
sys.path.insert(0, str(BRIDGE))  # from config import ... в phrases.py (standalone-режим)


def _load(name: str, path: Path, package: bool = False):
    kwargs = {}
    if package:
        kwargs["submodule_search_locations"] = [str(path.parent)]
    spec = importlib.util.spec_from_file_location(name, path, **kwargs)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # обязателен для относительных/fallback-импортов
    spec.loader.exec_module(module)
    return module


# --- стабы music_assistant* ДО загрузки провайдера ----------------------------


class _ConfigEntry:
    def __init__(self, **kwargs) -> None:
        self.__dict__.update(kwargs)


class _ProviderConfig:
    """instance_id + values (пустой — _update_config_value пропустит sync entry.value)."""

    def __init__(self, instance_id: str = "yandex_test") -> None:
        self.instance_id = instance_id
        self.values: dict = {}


_ma_models_config_entries = types.ModuleType("music_assistant_models.config_entries")
_ma_models_config_entries.ConfigEntry = _ConfigEntry
_ma_models_config_entries.ConfigValueOption = type(
    "ConfigValueOption",
    (),
    {"__init__": lambda self, value=None, title=None: setattr(self, "value", value)},
)
_ma_models_config_entries.ProviderConfig = _ProviderConfig
_ma_models_enums = types.ModuleType("music_assistant_models.enums")
_ma_models_enums.ConfigEntryType = type(
    "ConfigEntryType", (), {"STRING": 1, "SECURE_STRING": 2, "INTEGER": 3,
                            "BOOLEAN": 4, "LABEL": 5}
)
_ma_models_enums.ProviderFeature = type("ProviderFeature", (), {})
_ma_models_pkg = types.ModuleType("music_assistant_models")
_ma_models = types.ModuleType("music_assistant.models")
_ma_plugin = types.ModuleType("music_assistant.models.plugin")


class _PluginProvider:
    """Минимальный базовый класс: instance_id/get_config_value/_update_config_value
    (тело как в music_assistant/models/provider.py 2.10.15)."""

    def __init__(self, mass, manifest, config, supported_features) -> None:
        self.mass = mass
        self.config = config

    @property
    def instance_id(self) -> str:
        return self.config.instance_id

    def get_config_value(self, key: str, default=None):
        return default

    def _update_config_value(self, key: str, value, encrypted: bool = False, immediate: bool = False) -> None:
        self.mass.config.set_raw_provider_config_value(
            self.instance_id, key, value, encrypted=encrypted, immediate=immediate
        )
        entry = self.config.values.get(key)
        if entry is not None:
            entry.value = self.mass.config.get_raw_provider_config_value(self.instance_id, key)


_ma_plugin.PluginProvider = _PluginProvider
sys.modules["music_assistant_models"] = _ma_models_pkg
sys.modules["music_assistant_models.config_entries"] = _ma_models_config_entries
sys.modules["music_assistant_models.enums"] = _ma_models_enums
sys.modules["music_assistant"] = types.ModuleType("music_assistant")
sys.modules["music_assistant.models"] = _ma_models
sys.modules["music_assistant.models.plugin"] = _ma_plugin

# модули моста: __init__.py — как пакет (относительный .config), прочие — по файлу
_bridge_pkg = _load("yandex_bridge", BRIDGE / "__init__.py", package=True)
config_mod = _load("config", BRIDGE / "config.py")
ma_api = _load("ma_api", BRIDGE / "ma_api.py")
device_ids = _load("device_ids", BRIDGE / "device_ids.py")
_load("context", BRIDGE / "context.py")
phrases = _load("phrases", BRIDGE / "phrases.py")

YandexBridgeProvider = _bridge_pkg.YandexBridgeProvider
PhraseServer = phrases.PhraseServer
merge_room_bindings = config_mod.merge_room_bindings
invert_rooms = config_mod.invert_rooms
rooms_string = config_mod.rooms_string
parse_rooms_string = config_mod.parse_rooms_string
music_device_id = device_ids.music_device_id

UID = "409821939"


# --- фейки --------------------------------------------------------------------


class _FakePlayer:
    def __init__(self, pid: str, name: str, playback: str = "idle", volume: int = 10) -> None:
        self.player_id = pid
        self.name = name
        self.volume_level = volume
        self.playback_state = playback
        self.available = True


class _FakePlayers:
    def __init__(self, players: list[_FakePlayer]) -> None:
        self._players = players

    def all_players(self) -> list[_FakePlayer]:
        return list(self._players)


class _FakeMassConfig:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def get_raw_provider_config_value(self, instance_id: str, key: str, default=None):
        return self.store.get(key, default)

    def set_raw_provider_config_value(self, instance_id: str, key: str, value, encrypted=False, immediate=False) -> None:
        self.store[key] = value


class _FakeMass:
    def __init__(self, players: list[_FakePlayer]) -> None:
        self.config = _FakeMassConfig()
        self.players = _FakePlayers(players)


class _FakeProvider:
    """Стаб провайдера для HTTP-тестов страницы (token, привязки, вызовы set)."""

    def __init__(
        self,
        token: str = "tok",
        by_pid: dict[str, str] | None = None,
        channel_source: str = "favorite_radios",
        buttons_by_pid: dict[str, bool] | None = None,
        buttons_enabled: list[str] | None = None,
        ya_cookies: str = "",
    ) -> None:
        self._token = token
        self._by_pid = dict(by_pid or {})
        self._connector = None
        self.channel_source = channel_source
        self._buttons_by_pid = dict(buttons_by_pid or {})
        self._buttons_enabled = list(buttons_enabled or config_mod.BUTTONS_DEFAULT)
        self._ya_cookies = ya_cookies
        self.set_calls: list[tuple[str, str]] = []
        self.channel_source_calls: list[str] = []
        self.buttons_calls: list[tuple[str, bool]] = []
        self.toggles_calls: list[list[str]] = []
        self.ya_cookies_calls: list[str] = []
        self.reset_calls: list[bool] = []

    def get_config_value(self, key: str, default=None):
        return self._token if key == "cloud_token" else default

    def player_rooms_raw(self) -> dict[str, str]:
        return dict(self._by_pid)

    async def set_player_room(self, player_id: str, room: str) -> dict[str, str]:
        self.set_calls.append((player_id, room))
        room = (room or "").strip()
        if room:
            self._by_pid[player_id] = room
        else:
            self._by_pid.pop(player_id, None)
        return dict(self._by_pid)

    async def set_channel_source(self, value: str) -> str:
        """Как реальный provider.set_channel_source: персист + property."""
        self.channel_source_calls.append(value)
        self.channel_source = value
        return value

    def player_buttons_raw(self) -> dict[str, bool]:
        return dict(self._buttons_by_pid)

    async def set_player_buttons(self, player_id: str, enabled: bool) -> dict[str, bool]:
        self.buttons_calls.append((player_id, enabled))
        self._buttons_by_pid[player_id] = enabled
        return dict(self._buttons_by_pid)

    def buttons_enabled(self) -> list[str]:
        return list(self._buttons_enabled)

    async def set_buttons_toggles(self, enabled: list[str]) -> list[str]:
        self.toggles_calls.append(list(enabled))
        self._buttons_enabled = list(enabled)
        return list(enabled)

    def ya_cookies_raw(self) -> str:
        return self._ya_cookies

    async def set_ya_cookies(self, cookies: str) -> str:
        self.ya_cookies_calls.append(cookies)
        self._ya_cookies = cookies
        return cookies

    async def factory_reset(self) -> None:
        """Паритет provider.factory_reset: очистка данных моста."""
        self.reset_calls.append(True)
        self._token = ""
        self._by_pid.clear()
        self._buttons_by_pid.clear()
        self._buttons_enabled = []
        self._ya_cookies = ""


class _FakeCtx:
    def __init__(self, provider=None, players: list[_FakePlayer] | None = None) -> None:
        self.provider = provider
        self.mass = _FakeMass(players or [])
        self.rooms: dict[str, str] = {}
        self.uid = UID

    def device_id(self, room: str) -> str:
        return music_device_id(UID, room)


class _FakeRequest:
    """request.post() → dict (для POST /rooms); request.method для роутов
    GET/POST (btremote/volstep в bridge-версии phrases.py); request.query —
    GET-параметры (?btpoll=…)."""

    host = "192.168.1.112:8123"  # для server_ip (репойнт станций)

    def __init__(self, form: dict[str, str] | None = None,
                 method: str = "GET",
                 query: dict[str, str] | None = None) -> None:
        self._form = form or {}
        self.method = method
        self.query = dict(query or {})

    async def post(self) -> dict[str, str]:
        return dict(self._form)


class _FakeProviderForPages:
    """Провайдер для страниц, где bridge читает RAW-ключ stations (root Ястанции)."""

    instance_id = "inst-pages"

    def stations_raw(self) -> str:
        return ""


def _server(ctx) -> PhraseServer:
    srv = PhraseServer(ctx, port=0)
    srv._check_yandex_name = lambda token: asyncio.sleep(0, result="Константин")
    return srv


# --- тесты страницы (GET /) ---------------------------------------------------

ROOMS_YANDEX = ["Гостиная", "Душ", "Веранда", "Кухня", "Улица", "Гараж", "Спальня"]


def test_root_renders_selects_with_rooms() -> None:
    provider = _FakeProvider(by_pid={"ap_dush": "Душ", "ap_ver": "Веранда"})
    ctx = _FakeCtx(provider, [
        _FakePlayer("ap_dush", "HomePod2"),
        _FakePlayer("ap_ver", "Radiotechnika"),
        _FakePlayer("ap_x", "HomePod3"),
    ])
    srv = _server(ctx)
    srv._yandex_iot_raw = lambda token: asyncio.sleep(0, result=(ROOMS_YANDEX, 200))
    resp = asyncio.run(srv._handle_root(_FakeRequest()))
    page = resp.text
    assert page.count("<select name='room'>") == 3, "select на каждой строке плеера"
    assert "value='Душ' selected" in page, "текущая привязка выбрана в списке"
    assert "value='Веранда' selected" in page
    assert "value='Кухня'>Кухня</option>" in page, "комнаты УДЯ в вариантах"
    assert "value='' selected>— нет —" in page, "отвязка доступна"
    assert "action='/rooms'" in page and "player_id" in page
    assert "<th>Действия</th>" in page, "колонка «Действия» (createButtons sa_client)"
    assert "action='/buttons'" in page, "форма вкл/выкл действий на строке плеера"
    assert "name='enabled'" in page
    assert "обнови устройства" in page, "подсказка про обновление списка в УДЯ"


def test_root_buttons_column_toggle_button() -> None:
    """«Действия» (пункт 6 бэклога): одна кнопка-тоггл Включено/Выключено
    вместо select+ok; hidden enabled несёт ПРОТИВОПОЛОЖНОЕ значение."""
    provider = _FakeProvider(
        by_pid={"ap_on": "Душ", "ap_off": "Гараж"},
        buttons_by_pid={"ap_on": True},
    )
    ctx = _FakeCtx(provider, [
        _FakePlayer("ap_on", "HomePod2"),
        _FakePlayer("ap_off", "JBL white"),
    ])
    page = asyncio.run(_server(ctx)._handle_root(_FakeRequest())).text
    assert "<select name='enabled'>" not in page, "select убран — одна кнопка-тоггл"
    assert page.count("action='/buttons'") == 2, "форма на каждой строке плеера"
    assert ">Включено</button>" in page, "включённый: кнопка «Включено»"
    assert ">Выключено</button>" in page, "выключенный: кнопка «Выключено»"
    assert "name='enabled' value='false'" in page, "у включённого следующий шаг false"
    assert "name='enabled' value='true'" in page, "у выключенного следующий шаг true"


def test_root_ma_column_hide_toggle() -> None:
    """Колонка «MA» (доработка пункта 5): кнопки Скрыть/Показать на General,
    POST /ma_hide — toggle RAW ma_hidden; кнопка меняет надпись."""
    provider = _FakeProvider(by_pid={"ap1": "Душ"})
    ctx = _FakeCtx(provider, [_FakePlayer("ap1", "HomePod2")])
    srv = _server(ctx)
    page = asyncio.run(srv._handle_root(_FakeRequest())).text
    assert "<th>MA</th>" in page and "action='/ma_hide'" in page
    ma_cell = page.split("action='/ma_hide'", 1)[1].split("</td>", 1)[0]
    assert ">Скрыть<" in ma_cell and ">Показать<" not in ma_cell
    resp = asyncio.run(srv._handle_ma_hide(_FakeRequest({"player_id": "ap1", "back": "/"})))
    assert resp.status == 302 and resp.headers["Location"] == "/"
    assert ctx._ma_hidden_raw == ["ap1"]
    page = asyncio.run(srv._handle_root(_FakeRequest())).text
    ma_cell = page.split("action='/ma_hide'", 1)[1].split("</td>", 1)[0]
    assert ">Показать<" in ma_cell and ">Скрыть<" not in ma_cell
    # повторное нажатие — вернуть
    asyncio.run(srv._handle_ma_hide(_FakeRequest({"player_id": "ap1", "back": "/"})))
    assert ctx._ma_hidden_raw == []
    page = asyncio.run(srv._handle_root(_FakeRequest())).text
    ma_cell = page.split("action='/ma_hide'", 1)[1].split("</td>", 1)[0]
    assert ">Скрыть<" in ma_cell


def test_root_warns_on_udya_token_401() -> None:
    """iot user/info 401 (OAuth-токен протух) — на Настройках строка-"
    "предупреждение «УДЯ токен» с кнопкой «Логин в яндекс»; при 200 — нет."""
    provider = _FakeProvider(by_pid={"ap_dush": "Душ"})
    ctx = _FakeCtx(provider, [_FakePlayer("ap_dush", "HomePod2")])
    srv = _server(ctx)
    srv._yandex_iot_raw = lambda token: asyncio.sleep(0, result=({}, 401))
    page = asyncio.run(srv._handle_root(_FakeRequest())).text
    assert "УДЯ токен" in page and "протух (401)" in page
    assert "href='/auth'" in page, "кнопка перелогина"
    # токен живой (200) — предупреждения нет
    srv2 = _server(ctx)
    srv2._yandex_iot_raw = lambda token: asyncio.sleep(0, result=({}, 200))
    page2 = asyncio.run(srv2._handle_root(_FakeRequest())).text
    assert "протух (401)" not in page2


def test_root_falls_back_to_known_rooms_when_api_dead() -> None:
    provider = _FakeProvider(by_pid={"ap_dush": "Душ"})
    ctx = _FakeCtx(provider, [_FakePlayer("ap_dush", "HomePod2")])
    srv = _server(ctx)
    srv._yandex_iot_raw = lambda token: asyncio.sleep(0, result=([], 200))
    page = asyncio.run(srv._handle_root(_FakeRequest())).text
    assert "value='Кухня'" in page, "УДЯ не ответил — варианты из KNOWN_ROOMS + привязанные"
    assert "value='Душ' selected" in page


# --- тесты POST /rooms --------------------------------------------------------


def _post(srv: PhraseServer, form: dict[str, str]) -> str:
    try:
        asyncio.run(srv._handle_room_set(_FakeRequest(form)))
    except web.HTTPFound as found:
        return found.headers["Location"]
    raise AssertionError("POST /rooms должен редиректить (HTTPFound)")


def test_post_room_save_calls_provider() -> None:
    provider = _FakeProvider(by_pid={"ap_dush": "Душ"})
    srv = _server(_FakeCtx(provider, [_FakePlayer("ap_dush", "HomePod2")]))
    back = _post(srv, {"player_id": "ap_dush", "room": "Кухня", "back": "/"})
    assert back == "/"
    assert provider.set_calls == [("ap_dush", "Кухня")]


def test_post_room_empty_unbinds() -> None:
    provider = _FakeProvider(by_pid={"ap_dush": "Душ"})
    srv = _server(_FakeCtx(provider, [_FakePlayer("ap_dush", "HomePod2")]))
    _post(srv, {"player_id": "ap_dush", "room": "", "back": "/do_not_open"})
    assert provider.set_calls == [("ap_dush", "")], "пустой room = отвязать"
    assert provider._by_pid == {}, "привязка снята"


def test_post_room_sim_updates_ctx_rooms() -> None:
    ctx = _FakeCtx(provider=None, players=[_FakePlayer("sim_0", "Сим0"), _FakePlayer("sim_1", "Сим1")])
    ctx.rooms.update({"Душ": "sim_0", "Улица": "sim_1"})
    srv = _server(ctx)
    _post(srv, {"player_id": "sim_0", "room": "Кухня"})
    assert ctx.rooms == {"Улица": "sim_1", "Кухня": "sim_0"}
    _post(srv, {"player_id": "sim_0", "room": ""})
    assert ctx.rooms == {"Улица": "sim_1"}, "отвязка в sim тоже работает"


# --- тесты «Каналы»: источник каналов УДЯ 1–9 (GET / + POST /channels) --------


def _post_channels(srv: PhraseServer, form: dict[str, str]) -> str:
    try:
        asyncio.run(srv._handle_channel_set(_FakeRequest(form)))
    except web.HTTPFound as found:
        return found.headers["Location"]
    raise AssertionError("POST /channels должен редиректить (HTTPFound)")


def test_root_renders_channel_source_select() -> None:
    """Реверс владельца 2026-12-11: строку «Каналы» с General убрали (настройка
    источника — в UI MA); POST /channels сохранён. На General селектора нет."""
    provider = _FakeProvider(channel_source="shortcuts")
    srv = _server(_FakeCtx(provider, [_FakePlayer("ap_dush", "HomePod2")]))
    srv._yandex_iot_raw = lambda token: asyncio.sleep(0, result=([], 200))
    page = asyncio.run(srv._handle_root(_FakeRequest())).text
    assert "<select name='channel_source'>" not in page, (
        "Каналы убраны с General (решение владельца 2026-12-11)"
    )


def test_post_channels_saves_and_redirects() -> None:
    provider = _FakeProvider()
    srv = _server(_FakeCtx(provider, []))
    assert _post_channels(srv, {"channel_source": "shortcuts", "back": "/"}) == "/"
    assert provider.channel_source_calls == ["shortcuts"]
    assert provider.channel_source == "shortcuts", "стаб применяет выбор (как персист)"


def test_post_channels_sim_provider_none() -> None:
    """Без провайдера (sim) — просто редирект, без падений."""
    srv = _server(_FakeCtx(provider=None, players=[]))
    assert _post_channels(srv, {"channel_source": "shortcuts"}) == "/"
    assert _post_channels(srv, {"channel_source": "мусор", "back": "/x"}) == "/x"
    assert _post_channels(srv, {"channel_source": "", "back": "http://evil"}) == "/", (
        "внешний back подменяется на /"
    )


# --- тесты чистой логики merge ------------------------------------------------


def test_merge_room_bindings() -> None:
    by_pid = {"ap1": "Душ", "ap2": "Улица"}
    assert merge_room_bindings(by_pid, "ap1", "Кухня") == {"ap1": "Кухня", "ap2": "Улица"}
    assert merge_room_bindings(by_pid, "ap1", "") == {"ap2": "Улица"}
    assert merge_room_bindings(by_pid, "ap1", None) == {"ap2": "Улица"}
    assert merge_room_bindings(by_pid, "ap3", " Зал ") == {**by_pid, "ap3": "Зал"}
    assert by_pid == {"ap1": "Душ", "ap2": "Улица"}, "исходная карта не мутируется"
    rooms_map = invert_rooms(merge_room_bindings(by_pid, "ap1", "Кухня"))
    assert parse_rooms_string(rooms_string(rooms_map)) == {"Кухня": "ap1", "Улица": "ap2"}


# --- тесты реального провайдера (семантика записи) ----------------------------


def _provider(players: list[_FakePlayer]) -> YandexBridgeProvider:
    return YandexBridgeProvider(_FakeMass(players), None, _ProviderConfig(), set())


def test_player_rooms_raw_reads_per_player_keys_and_legacy() -> None:
    prov = _provider([_FakePlayer("ap1", "HomePod2"), _FakePlayer("ap2", "Radiotechnika")])
    prov.mass.config.store["room_ap1"] = "Душ"  # явный ключ приоритетен
    prov.mass.config.store["rooms"] = "Душ:ap2,Улица:ap2"  # legacy-фолбэк
    assert prov.player_rooms_raw() == {"ap1": "Душ", "ap2": "Улица"}


def test_set_player_room_unbind_resyncs_legacy() -> None:
    prov = _provider([_FakePlayer("ap1", "HomePod2"), _FakePlayer("ap2", "Radiotechnika")])
    prov.mass.config.store["rooms"] = "Душ:ap1,Улица:ap2"
    result = asyncio.run(prov.set_player_room("ap1", ""))
    assert result == {"ap2": "Улица"}, "отвязанный плеер исчезает из карты"
    store = prov.mass.config.store
    assert store["room_ap1"] == "", "room_<pid> переписан пустым"
    assert store["rooms"] == "Улица:ap2", "legacy ресинхронизирован — привязка НЕ воскреснет"
    assert prov.player_rooms_raw() == {"ap2": "Улица"}, "повторное чтение — отвязка сохранена"


def test_set_player_room_bind_and_rebind() -> None:
    prov = _provider([_FakePlayer("ap1", "HomePod2"), _FakePlayer("ap2", "Radiotechnika")])
    asyncio.run(prov.set_player_room("ap2", "Кухня"))
    store = prov.mass.config.store
    assert store["room_ap2"] == "Кухня" and store["rooms"] == "Кухня:ap2"
    asyncio.run(prov.set_player_room("ap2", "Зал"))
    assert store["room_ap2"] == "Зал" and store["rooms"] == "Зал:ap2"
    # дубль комнаты (как maPlayerRooms sa_client): запрещать не надо, решает _collect_rooms
    asyncio.run(prov.set_player_room("ap1", "Зал"))
    assert store["room_ap1"] == "Зал"
    assert store["rooms"] in ("Зал:ap1", "Зал:ap2"), "дубль: legacy хранит одну из привязок"
    assert "Кухня" not in store["rooms"], "старая комната ушла из legacy"


def test_provider_channel_source_property_and_set() -> None:
    """channel_source: дефолт favorite_radios; set_channel_source персистит без рестарта."""
    prov = _provider([_FakePlayer("ap1", "HomePod2")])
    assert prov.channel_source == "favorite_radios", "дефолт — Избранное радио"
    assert asyncio.run(prov.set_channel_source("shortcuts")) == "shortcuts"
    assert prov.mass.config.store["channel_source"] == "shortcuts"
    assert prov.channel_source == "shortcuts", "property читает сохранённое (рестарт не нужен)"
    asyncio.run(prov.set_channel_source("мусор"))
    assert prov.channel_source == "favorite_radios", "неизвестное значение → дефолт"


def test_config_entries_include_channel_source_dropdown() -> None:
    """Настройка «Каналы» с двумя вариантами в UI MA (Настройки → Провайдеры)."""
    prov = _provider([_FakePlayer("ap1", "HomePod2")])
    entries = asyncio.run(prov.get_config_entries())
    by_key = {e.key: e for e in entries}
    src = by_key.get("channel_source")
    assert src is not None, "entry «Каналы» должна быть в настройках"
    assert [o.value for o in src.options] == ["favorite_radios", "shortcuts"]
    assert src.default_value == "favorite_radios"
    order = by_key.get("radio_order")
    assert order is not None, "entry «Порядок каналов 1–9» остаётся на месте"


# --- тесты провайдера: устройства-действия (кнопки УДЯ) ------------------------


def test_provider_player_buttons_raw_and_set() -> None:
    """buttons_<pid>: нет ключа = выкл; set_player_buttons персистит без рестарта."""
    prov = _provider([_FakePlayer("ap1", "HomePod2"), _FakePlayer("ap2", "Radiotechnika")])
    assert prov.player_buttons_raw() == {"ap1": False, "ap2": False}, "дефолт — выкл (opt-in)"
    result = asyncio.run(prov.set_player_buttons("ap1", True))
    assert result == {"ap1": True, "ap2": False}
    assert prov.mass.config.store["buttons_ap1"] is True
    assert prov.player_buttons_raw() == {"ap1": True, "ap2": False}
    asyncio.run(prov.set_player_buttons("ap1", False))
    assert prov.player_buttons_raw() == {"ap1": False, "ap2": False}


def test_provider_player_buttons_raw_string_values() -> None:
    """Значение ключа может быть строкой «true»/«false» (legacy-ручные правки)."""
    prov = _provider([_FakePlayer("ap1", "HomePod2")])
    prov.mass.config.store["buttons_ap1"] = "true"
    assert prov.player_buttons_raw() == {"ap1": True}
    prov.mass.config.store["buttons_ap1"] = "false"
    assert prov.player_buttons_raw() == {"ap1": False}


def test_provider_buttons_enabled_default_and_set() -> None:
    """buttons_enabled: пустой конфиг → java-дефолты; set — канонический порядок."""
    prov = _provider([_FakePlayer("ap1", "HomePod2")])
    assert prov.buttons_enabled() == list(config_mod.BUTTONS_DEFAULT)
    saved = asyncio.run(prov.set_buttons_toggles(["Дальше", "Переключи сюда", "мусор"]))
    assert saved == ["Переключи сюда", "Дальше"], "канонический порядок, незнакомое отброшено"
    assert prov.buttons_enabled() == ["Переключи сюда", "Дальше"]
    assert prov.mass.config.store["buttons"] == "Переключи сюда,Дальше"


def test_config_entries_match_bridge_layout() -> None:
    """Layout entries bridge-версии: 11 записей — 6 видимых (Settings-ссылка на
    мост, Каналы, Шаг громкости bt пультов, Тогл «свой шаг» голоса УДЯ, Шаг
    голоса УДЯ, список плееров) + 5 hidden
    (cloud_token/yandex_uid/phrases_port/radio_order/rooms).
    buttons/buttons_<pid>/room_<pid>/ma_hidden — RAW-ключи БЕЗ entry (правило
    CLINE.md 2026-12-11: RAW читаются get_raw_provider_config_value и без
    entry; скрытие из списка на editprovider — колонка «MA» на :8888)."""
    prov = _provider([_FakePlayer("ap1", "HomePod2")])
    entries = asyncio.run(prov.get_config_entries())
    by_key = {e.key: e for e in entries}
    assert set(by_key) == {
        "bridge_settings_link", "channel_source", "remote_volume_step",
        "voice_volume_use_step", "voice_volume_step",
        "bridge_players_list",
        "cloud_token", "yandex_uid", "phrases_port", "radio_order", "rooms",
    }, "итоговый layout 11 entries (6 видимых + 5 hidden)"
    assert "buttons" not in by_key and "buttons_ap1" not in by_key, (
        "кнопки — RAW-ключи, ConfigEntry им не нужен"
    )
    assert "ma_hidden_ap1" not in by_key, (
        "тумблеров скрытия в UI MA нет (владелец 2026-12-12: кнопки на :8888)"
    )
    for key in ("cloud_token", "yandex_uid", "phrases_port", "radio_order", "rooms"):
        assert by_key[key].hidden is True, f"{key} обязан быть hidden=True"
    for key in ("bridge_settings_link", "channel_source", "remote_volume_step",
                "voice_volume_use_step", "voice_volume_step", "bridge_players_list"):
        assert not getattr(by_key[key], "hidden", False), f"{key} — видимый"


def test_config_entries_ma_hidden_raw_filter() -> None:
    """Скрытие из списка на странице настроек MA: RAW ma_hidden (JSON-список
    player_id, пишется кнопками колонки «MA» на :8888) убирает плеер из
    bridge_players_list; тумблеров ma_hidden_<pid> в layout НЕТ (владелец
    2026-12-12: поля скрытия на editprovider не показываются)."""
    prov = _provider([
        _FakePlayer("ap1", "HomePod2"), _FakePlayer("ap2", "Radiotechnika"),
    ])
    prov.mass.config.store["ma_hidden"] = '["ap1"]'
    entries = asyncio.run(prov.get_config_entries())
    by_key = {e.key: e for e in entries}
    assert "ma_hidden_ap1" not in by_key and "ma_hidden_ap2" not in by_key, (
        "тумблеров на странице настроек MA нет (кнопки — на :8888 General)"
    )
    assert "HomePod2" not in by_key["bridge_players_list"].label, "скрытый плеер не в списке"
    assert "Radiotechnika" in by_key["bridge_players_list"].label, "видимый в списке"
    # вернуть (кнопка «Показать» на :8888 очищает ключ)
    prov.mass.config.store.pop("ma_hidden")
    by_key = {e.key: e for e in asyncio.run(prov.get_config_entries())}
    assert "HomePod2" in by_key["bridge_players_list"].label


# --- тесты закладок страницы (каркас как pageOuter java sa_client) ------------


def test_page_shell_tabs_on_all_pages() -> None:
    """Шапка + восемь закладок на всех страницах; активная = текущая."""
    srv = _server(_FakeCtx(provider=_FakeProviderForPages(), players=[]))
    # /stations в bridge-версии живёт через StationsManager (создаётся в _start);
    # для каркасного теста — минимальный фейк менеджера (render_page читает
    # last_round_at/last_scan_at/last_scan_rows)
    srv.stations_mgr = types.SimpleNamespace(
        last_round_at="", last_scan_at="", last_scan_rows=[]
    )
    pages = {
        "/": asyncio.run(srv._handle_root(_FakeRequest())).text,
        "/btremote": asyncio.run(srv._handle_btremote(_FakeRequest())).text,
        "/stations": asyncio.run(srv._handle_stations(_FakeRequest())).text,
        "/tasker": asyncio.run(srv._handle_tasker(_FakeRequest())).text,
        "/settings_buttons": asyncio.run(srv._handle_buttons(_FakeRequest())).text,
        "/ya_cookies": asyncio.run(srv._handle_ya_cookies(_FakeRequest())).text,
        "/requests": asyncio.run(srv._handle_requests(_FakeRequest())).text,
        "/razdva": asyncio.run(srv._handle_razdva(_FakeRequest())).text,
    }
    for page in pages.values():
        assert 'class="lms-header"' in page and "Music Assistant Yandex Bridge" in page
        for href, title in (
            ("/", "Настройки"),
            ("/music", "Дашборд HA"),
            ("/settings_buttons", "Кнопки действия"),
            ("/tasker", "Tasker"),
            ("/stations", "root Ястанции"),
            ("/btremote", "BT remote"),
            ("/ya_cookies", "Cookies"),
            ("/razdva", "Раз Два"),
            ("/requests", "История"),
        ):
            assert f'href="{href}">{title}</a>' in page
    for href, page in pages.items():
        assert f'class="lms-tab active" href="{href}"' in page, href


def test_btremote_page_lists_keys() -> None:
    """«BT remote» — раскладка кнопок пульта + поддерживаемые пульты."""
    srv = _server(_FakeCtx(provider=None, players=[]))
    page = asyncio.run(srv._handle_btremote(_FakeRequest())).text
    assert "<th>Кнопка пульта</th>" in page
    assert "<b>OK</b>" in page and "Play / Pause" in page
    assert "<b>Home</b>" in page and "«Что играет»" in page
    for remote in ("G20S PRO", "ATV Remote 3", "BPR2S"):
        assert remote in page


def test_stations_page_live_render() -> None:
    """«root Ястанции» — ЖИВАЯ страница (stations.py render_page): таблица
    станций (пустая до добавления), кнопки обновления/скана, ssh-пароль,
    добавление станции по ip, статус asyncssh."""
    srv = _server(_FakeCtx(provider=_FakeProviderForPages(), players=[]))
    srv.stations_mgr = types.SimpleNamespace(
        last_round_at="", last_scan_at="", last_scan_rows=[]
    )
    page = asyncio.run(srv._handle_stations(_FakeRequest())).text
    assert "<th>Станция</th>" in page and "<th>squeezelite</th>" in page
    assert "<th>лок.команды</th>" in page
    assert "список пуст" in page, "пустая таблица до первого скана/добавления"
    assert "скан сети" in page and "обновить всё" in page
    assert "ssh-пароль root станций" in page and "добавить станцию по ip" in page
    assert "asyncssh" in page, "строка статуса asyncssh"
    assert "<form" in page, "живая страница — формы операций"


def test_tasker_page_live_settings() -> None:
    """«Tasker» — живая страница SettingsTasker: форма настроек (2 тумблера +
    IP:Port, POST /tasker_save) и краткая инструкция (root-значок, «раз два»,
    УДЯ-навык Lyrion Music Server); заглушки/disabled больше нет."""
    srv = _server(_FakeCtx(provider=None, players=[]))
    page = asyncio.run(srv._handle_tasker(_FakeRequest())).text
    assert "/tasker_save" in page, "живая форма сохранения"
    assert "tasker_refresh" in page and "tasker_add_player_name" in page
    assert "192.168.1.126" in page and "1821" in page, "дефолты как в java"
    assert "отправлять запрос в tasker" in page.lower()
    assert "tasker (ip:port)" in page.lower()
    assert "root" in page and "Lyrion Music Server" in page and "%SERVER" in page
    assert " disabled" not in page, "поля активны — логика есть"


def test_buttons_page_live_toggles() -> None:
    """«Устройства-Действия» — упрощённый дизайн: все 8 кнопок в ОДНОМ
    фрейме чекбоксами «Имя» (java-ключ только в name), дефолты как в
    java-enum, форма сохранения, без заглушек/disabled/пояснений."""
    provider = _FakeProvider()
    srv = _server(_FakeCtx(provider=provider, players=[]))
    page = asyncio.run(srv._handle_buttons(_FakeRequest())).text
    assert "<form method='POST' action='/settings_buttons_save'>" in page
    assert "<button type='submit' class='btn'>Сохранить все</button>" in page
    assert "Страница-заглушка" not in page, "страница больше не заглушка"
    assert " disabled" not in page
    for name in (
        "Переключи сюда", "Что играет", "Дальше", "Назад",
        "Повтор", "Рандом",
    ):
        assert f"> {name}</label>" in page, name
    for java_key in (
        "TOGGLE_BUTTON_SWITCH_HERE",
        "TOGGLE_BUTTON_WHAT_PLAYS",
        "TOGGLE_BUTTON_NEXT",
        "TOGGLE_BUTTON_BACK",
        "TOGGLE_BUTTON_REPEAT",
        "TOGGLE_BUTTON_SHUFFLE",
    ):
        assert f'name="{java_key}"' in page, java_key
    for gone in (
        "TOGGLE_BUTTON_WHERE_REMOTE",
        "TOGGLE_BUTTON_CONNECT_REMOTE",
        "TOGGLE_BUTTON_VOLUME_DOWN",
        "TOGGLE_BUTTON_VOLUME_UP",
        "Где пульт",
        "Подключи пульт",
        "Тише",
        "Громче",
    ):
        assert gone not in page, f"удалённая кнопка {gone} не должна рендериться"
    # новые блоки: примеры команд + картинка тумблеров
    assert "Примеры команд" in page
    assert "Алиса, переключи сюда" in page
    assert "преключи музыку в спальню" not in page, "случайная фраза удалена"
    assert "device_toggles.png" in page
    assert "Тумблеры-Действия" in page
    # дефолты: 7 вкл (java SWITCH_HERE..SHUFFLE), 1 выкл (WHAT_PLAYS)
    assert page.count("checked") == 5
    # значения читаются из провайдера, не из константы
    provider2 = _FakeProvider(buttons_enabled=["Что играет"])
    page2 = asyncio.run(
        _server(_FakeCtx(provider=provider2, players=[]))._handle_buttons(_FakeRequest())
    ).text
    assert page2.count("checked") == 1
    assert "> Что играет</label>" in page2


def test_music_page_search_play_dashboard() -> None:
    """GET /music — дашборд «Музыка» (для HA Webpage-карточки): селектор
    комнаты из ctx.rooms + три поиска (Spotify/Избранное/Радио); JS шлёт
    /cmd spotify_*/favorite_name/radio_station — найденное сразу играет
    на выбранной колонке, ответ /cmd виден в строке статуса."""
    ctx = _FakeCtx(provider=_FakeProvider(), players=[])
    ctx.rooms = {"Улица": "p1", "Гостиная": "p2"}
    page = asyncio.run(_server(ctx)._handle_music(_FakeRequest())).text
    # вкладка в шапке (переименована в «Дашборд HA») и подзаголовок
    assert 'href="/music">Дашборд HA</a>' in page and "Музыка — поиск и включение" in page
    # селектор комнаты из ctx.rooms (escape) + три поля поиска
    assert '<option value="Улица">Улица</option>' in page
    assert '<option value="Гостиная">Гостиная</option>' in page
    for fragment in (
        'id="m_room"', 'id="m_spotify"', 'id="m_fav"', 'id="m_radio"',
        'id="m_type"', "favorite_name", "radio_station",
        "'spotify_' + document.getElementById('m_type').value",
        "encodeURIComponent", "localStorage",
    ):
        assert fragment in page, fragment
    # тип спотифай-поиска приходит из селектора (артист/трек/альбом/плейлист)
    assert "value=\"artist\"" in page and "value=\"playlist\"" in page


def test_rooms_json_for_ha_select() -> None:
    """GET /rooms.json — источник выпадающего списка «Плеер / комната»
    HA-дашборда «Музыка»: rooms из привязок ctx.rooms, players — имена
    всех плееров MA (обе категории мост принимает в room=)."""
    ctx = _FakeCtx(provider=_FakeProvider())
    ctx.rooms = {"Улица": "p2", "Гостиная": "p1"}
    srv = _server(ctx)
    srv.ctx.mass.players = _FakePlayers([_FakePlayer("p1", "HomePod1")])
    resp = asyncio.run(srv._handle_rooms(_FakeRequest()))
    data = json.loads(resp.text)
    assert data["rooms"] == ["Гостиная", "Улица"]
    assert data["players"] == ["HomePod1"]


def test_status_json_players_with_rooms() -> None:
    """GET /status.json — легаси-лента для room_player() в commandslistener.sh
    (скрипты станций парсят её для резолва плеера комнаты локальных фраз):
    список живых плееров [{"name": …, "room": …}]. Роут отсутствовал в
    мосте — room_player на станциях всегда возвращал пустоту."""
    ctx = _FakeCtx(provider=_FakeProvider(by_pid={"p1": "Гостиная", "p2": "Улица"}))
    ctx.rooms = {"Улица": "p2", "Гостиная": "p1"}
    srv = _server(ctx)
    srv.ctx.mass.players = _FakePlayers([
        _FakePlayer("p1", "HomePod1"),
        _FakePlayer("p2", "Radiotechnika"),
    ])
    resp = asyncio.run(srv._handle_status_json(_FakeRequest()))
    data = json.loads(resp.text)
    assert {"name": "HomePod1", "room": "Гостиная"} in data
    assert {"name": "Radiotechnika", "room": "Улица"} in data


def test_command_table_page_matches_excel() -> None:
    """GET /command_table — таблица 1:1 как comparison_commands.xlsx: те же
    колонки (5, без «Вызов в MA»), тот же порядок строк, примеры фраз
    дословно, 5 пустых строк-разделителей секций."""
    srv = _server(_FakeCtx(provider=_FakeProvider(), players=[]))
    page = asyncio.run(srv._handle_command_table(_FakeRequest())).text
    # вкладка в шапке и заголовок
    assert 'href="/command_table"' in page and "Таблица команд" in page
    # заголовок таблицы — как в Excel (5 колонок)
    for th in ("Фраза (голосом)", "Навык «Раз Два»", "«Свои» (рут /cmd)",
               "Кнопка УДЯ", "Действие"):
        assert f"<th>{th}</th>" in page, th
    assert "Вызов в MA" not in page
    # примеры фраз дословно (по одной из каждой секции Excel, по порядку)
    for phrase in (
        "алиса скажи раз два что играет",
        "алиса скажи раз два переключи сюда",
        "алиса скажи раз два преключи музыку в спальню",
        "алиса скажи раз два включи kraftwerk",
        "алиса скажи раз два включи альбом depechemode violator",
        "алиса скажи раз два спотифай плейлист новогодние песни",
        "алиса скажи раз два (включи) радио deep space",
        "алиса скажи раз два (включи) избранное deep space",
        "алиса скажи раз два (найди | файл | диск) kraftwerk",
        "алиса скажи раз два это комната гостиная",
        "алиса скажи раз два выбери колонку homepod2",
        "алиса скажи раз два (установи) лимит(ограничение)(громкости) 70",
        "алиса скажи раз два какой лимит(ограничение)(громкости)",
        "алиса скажи раз два помощь",
    ):
        assert phrase in page, phrase
    # порядок: «что играет» раньше «переключи сюда», «помощь» — последняя
    assert page.index("алиса скажи раз два что играет") < page.index(
        "алиса скажи раз два переключи сюда")
    assert page.index("алиса скажи раз два помощь") > page.index(
        "алиса скажи раз два (найди | файл | диск) kraftwerk")
    # 5 пустых строк-разделителей секций + нет старых строк (громкость удалена)
    assert page.count('<td colspan="5">&nbsp;</td>') == 5
    assert "громкость сорок" not in page and "какая громкость" not in page
    # код приведён к таблице (2026-12-13) — красных пометок нет, легенды нет
    assert page.count('<span style="color:#c00">') == 0
    assert "не соответствует функциям" not in page


def test_post_buttons_save_calls_provider() -> None:
    """POST /settings_buttons_save: только вкл-тумблеры → set_buttons_toggles."""
    provider = _FakeProvider()
    srv = _server(_FakeCtx(provider=provider, players=[]))
    form = {key: "false" for key in config_mod.BUTTONS_JAVA_KEYS.values()}
    form["TOGGLE_BUTTON_SWITCH_HERE"] = "true"
    form["TOGGLE_BUTTON_NEXT"] = "true"
    try:
        asyncio.run(srv._handle_buttons_save(_FakeRequest(form)))
        raise AssertionError("POST /settings_buttons_save должен редиректить")
    except web.HTTPFound as found:
        assert found.headers["Location"] == "/settings_buttons"
    assert provider.toggles_calls == [["Переключи сюда", "Дальше"]]


def test_post_buttons_save_sim_provider_none() -> None:
    """Без провайдера сохранение не падает (только лог) и редиректит."""
    srv = _server(_FakeCtx(provider=None, players=[]))
    form = {key: "true" for key in config_mod.BUTTONS_JAVA_KEYS.values()}
    try:
        asyncio.run(srv._handle_buttons_save(_FakeRequest(form)))
        raise AssertionError("POST /settings_buttons_save должен редиректить")
    except web.HTTPFound as found:
        assert found.headers["Location"] == "/settings_buttons"


def test_post_player_buttons_toggles_flag() -> None:
    """POST /buttons: player_id + enabled → provider.set_player_buttons."""
    provider = _FakeProvider(buttons_by_pid={"ap_dush": True})
    srv = _server(_FakeCtx(provider=provider, players=[_FakePlayer("ap_dush", "HomePod2")]))
    try:
        asyncio.run(srv._handle_player_buttons(
            _FakeRequest({"player_id": "ap_dush", "enabled": "false", "back": "/"})
        ))
        raise AssertionError("POST /buttons должен редиректить (HTTPFound)")
    except web.HTTPFound as found:
        assert found.headers["Location"] == "/"
    assert provider.buttons_calls == [("ap_dush", False)]
    assert provider.player_buttons_raw() == {"ap_dush": False}


def test_post_player_buttons_sim_provider_none() -> None:
    """POST /buttons без провайдера — только лог, redirect сохраняется."""
    srv = _server(_FakeCtx(provider=None, players=[]))
    try:
        asyncio.run(srv._handle_player_buttons(
            _FakeRequest({"player_id": "ap_x", "enabled": "true", "back": "/other"})
        ))
        raise AssertionError("POST /buttons должен редиректить (HTTPFound)")
    except web.HTTPFound as found:
        assert found.headers["Location"] == "/other"


class _FakeFlow:
    """Стаб ya_login.YaPhoneLogin для POST-хендлеров (сеть не трогаем)."""

    def __init__(self, save=None) -> None:
        self._save = save
        self.starts: list[str] = []
        self.codes: list[str] = []
        self.submit_result = "статус"
        self.cookies = ""
        self.last_status = "не запускался"
        self.started_at = 0.0
        self.cookies_saved = False

    async def start(self, login: str) -> None:
        self.starts.append(login)
        self.last_status = "запрос отправлен"

    async def submit_code(self, code: str) -> str:
        self.codes.append(code)
        self.last_status = self.submit_result
        if self.cookies and self._save:
            self.cookies_saved = True
            await self._save(self.cookies)
        return self.submit_result


def test_ya_cookies_page_live_phone_login() -> None:
    """«cookies яндекс»: живая страница — статусы по полноте кук, ручная
    вставка (/ya_cookies_save, применяется сразу), «Войти по коду с телефона»."""
    provider = _FakeProvider(
        ya_cookies="Session_id=abc; yandex_login=user; yandexuid=123"
    )
    srv = _server(_FakeCtx(provider=provider, players=[]))
    page = asyncio.run(srv._handle_ya_cookies(_FakeRequest())).text
    assert "Страница-заглушка" not in page
    assert "Ключ из cookie Яндекса" in page
    # частичные куки (нет sessionid2) → «Получены не все куки» + имена/нехватка
    assert "Получены не все куки" in page
    assert "Session_id, yandex_login, yandexuid" in page
    assert "sessionid2" in page, "нехватка по REQUIRED_COOKIES видна на странице"
    # формы кода с телефона живые, логин префиллом из куки yandex_login
    assert "action=/ya_qr_start" in page and "action=/ya_qr_code" in page
    assert "value='user'" in page
    # ручная вставка — живая форма, применяется сразу (без рестарта)
    assert "action=/ya_cookies_save" in page
    assert "применяется сразу" in page
    assert "Session_id" in page, "список нужных кук в справке"
    assert "Безопасность" in page

    # полные куки → «Cookies заданы» + озвучка голосом настоящей Алисы
    full = _FakeProvider(ya_cookies="Session_id=a; sessionid2=b; yandexuid=123")
    page_full = asyncio.run(
        _server(_FakeCtx(provider=full, players=[]))._handle_ya_cookies(
            _FakeRequest()
        )
    ).text
    assert "Cookies заданы" in page_full
    assert "голосом настоящей Алисы" in page_full

    # без провайдера (sim): «Cookies не заданы» (Piper), пустой префилл
    page2 = asyncio.run(
        _server(_FakeCtx(provider=None, players=[]))._handle_ya_cookies(
            _FakeRequest()
        )
    ).text
    assert "Cookies не заданы" in page2 and "value=''" in page2


def test_post_ya_qr_start_and_code() -> None:
    """POST /ya_qr_start + /ya_qr_code: вызовы флоу, редиректы, сохранение кук."""
    provider = _FakeProvider()
    srv = _server(_FakeCtx(provider=provider, players=[]))
    flow = _FakeFlow(save=srv._save_ya_cookies)
    srv.ya_flow = flow
    try:
        asyncio.run(srv._handle_ya_qr_start(_FakeRequest({"ya_qr_login": " user "})))
        raise AssertionError("POST /ya_qr_start должен редиректить")
    except web.HTTPFound as found:
        assert found.headers["Location"] == "/ya_cookies"
    assert flow.starts == [" user "], "логин передан во флоу как есть (обрезка в YaPhoneLogin)"

    flow.submit_result = "ГОТОВО"
    flow.cookies = "Session_id=s1; yandexuid=u9"
    try:
        asyncio.run(srv._handle_ya_qr_code(_FakeRequest({"ya_qr_code": "477 515"})))
        raise AssertionError("POST /ya_qr_code должен редиректить")
    except web.HTTPFound as found:
        assert found.headers["Location"] == "/ya_cookies"
    assert flow.codes == ["477 515"]
    assert provider.ya_cookies_calls == ["Session_id=s1; yandexuid=u9"], (
        "куки флоу сохранены в конфиг провайдера"
    )


def test_post_ya_qr_code_sim_provider_none() -> None:
    """Без провайдера POST /ya_qr_code не падает (флоу работает, кук нет)."""
    srv = _server(_FakeCtx(provider=None, players=[]))
    srv.ya_flow = _FakeFlow()
    try:
        asyncio.run(srv._handle_ya_qr_code(_FakeRequest({"ya_qr_code": "1"})))
        raise AssertionError("POST /ya_qr_code должен редиректить")
    except web.HTTPFound as found:
        assert found.headers["Location"] == "/ya_cookies"


def test_razdva_page_description_and_bindings() -> None:
    """«Раз Два» — описание навыка + текущие привязки станций (RAW alice_rooms)."""
    srv = _server(_FakeCtx(provider=None, players=[]))
    page = asyncio.run(srv._handle_razdva(_FakeRequest())).text
    assert "Навык «раз два»" in page
    assert "включи Kraftwerk" in page and "это комната Гостиная" in page
    assert "Привязанные станции" in page
    assert "пока нет привязанных станций" in page


def test_razdva_page_shows_bindings() -> None:
    """Привязки из RAW-ключа alice_rooms отображаются на странице."""
    provider = _FakeProvider()
    provider.instance_id = "inst1"
    ctx = _FakeCtx(provider=provider, players=["p1"])
    ctx.mass.config.store["alice_rooms"] = '{"AAA": "Душ"}'
    srv = _server(ctx)
    page = asyncio.run(srv._handle_razdva(_FakeRequest())).text
    assert "AAA → Душ" in page


def test_requests_page_stub() -> None:
    """«Голосовые запросы» — живая страница журнала (requests_log): легенда,
    моноширинный блок, подсказка про источники фраз + журнал действий с формой
    очистки (5ce081d: /requests больше не заглушка)."""
    srv = _server(_FakeCtx(provider=None, players=[]))
    page = asyncio.run(srv._handle_requests(_FakeRequest())).text
    assert "История запросов «включи …»" in page
    assert "monospace" in page
    assert "поисковых фраз со станций и из навыка «раз два»" in page
    assert "/requests_clear" in page, "форма очистки журнала (5ce081d)"


def test_iot_device_map_and_room_names() -> None:
    """_iot_device_map/_iot_room_names: парс /user/info (живой формат)."""
    iot = {
        "rooms": [
            {"id": "R1", "name": "Улица", "devices": ["D1"]},
            {"id": "R2", "name": "Душ", "devices": []},
        ],
        "devices": [
            {"id": "D1", "name": "музыка", "external_id": "E1", "room": "R1"},
            {"id": "D9", "name": "свет", "external_id": "light.x", "room": ""},
        ],
    }
    assert phrases._iot_room_names(iot) == ["Улица", "Душ"]
    m = phrases._iot_device_map(iot)
    assert m["E1"] == {"id": "D1", "room": "R1", "room_name": "Улица"}
    assert m["light.x"]["room_name"] == "" and m["light.x"]["room"] == ""


def test_players_html_udya_ids_column() -> None:
    """Колонка «УДЯ: id / ext / room»: ext = music_device_id(uid, комната),
    id/room — из /user/info; плеер без комнаты — «— нет комнаты —»."""
    import device_ids
    p1 = _FakePlayer("p1", "Улица-спикер")
    p2 = _FakePlayer("p2", "Спальня-спикер")
    srv = _server(_FakeCtx(_FakeMass([p1, p2]), players=[p1, p2]))
    srv.ctx.rooms = {"Улица": "p1"}  # p2 не привязан
    ext = device_ids.music_device_id(srv.ctx.uid, "Улица")
    iot_devices = {ext: {"id": "D1", "room": "R1", "room_name": "Улица"}}
    page = srv._players_html(["Улица", "Спальня"], iot_devices)
    assert "<th>УДЯ: id / ext / room</th>" in page
    assert f"ext: {ext}" in page
    assert "id: D1" in page and "room: R1 (Улица)" in page
    assert "— нет комнаты —" in page, "плеер без комнаты УДЯ"
    # устройства нет в /user/info → «нет в УДЯ», ext всё равно показан
    page2 = srv._players_html(["Улица"], {})
    assert "нет в УДЯ" in page2 and f"ext: {ext}" in page2


def test_btremote_link_and_btreceiver_page() -> None:
    """На /btremote внизу ссылка на /btreceiver (новое окно); страница-гайд
    содержит стек BlueZ, маппинг кнопок и грабли."""
    srv = _server(_FakeCtx(provider=None, players=[]))
    page = asyncio.run(srv._handle_btremote(_FakeRequest(method="GET"))).text
    assert "/btreceiver" in page and "target='_blank'" in page
    guide = asyncio.run(srv._handle_btreceiver(_FakeRequest(method="GET"))).text
    assert "Как поднять BT-приёмник на Linux" in guide
    assert "bluetoothd -n -E -p input,hog" in guide, "демон с input,hog"
    assert "UserspaceHID = true" in guide, "тюнинг input.conf"
    assert "EVIOCGRAB" in guide and "353|164|272" in guide, "маппинг кнопок"
    assert "btrcv.service" in guide, "systemd автозапуск"
    assert "bt_remote.sh" in guide, "ссылка на готовый автомат для Лайт"


def main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print(
        f"OK: {len(tests)} тестов (:8888 — 9 закладок: Настройки/Дашборд HA/Кнопки "
        "действия/Раз Два/Cookies/Tasker/root Ястанции/BT remote/"
        "Таблица команд/История) прошли"
    )


def test_razdva_page_share_field() -> None:
    """GET /razdva — форма генерации ссылки; ID навыка НА СТРАНИЦЕ НЕ ВИДЕН
    (служебное поле автора, пользователю не показывается)."""
    srv = _server(_FakeCtx(provider=_FakeProvider(), players=[]))
    page = asyncio.run(srv._handle_razdva(_FakeRequest())).text
    assert "<form method='POST' action='/razdva_share'>" in page
    assert "Сгенерировать ссылку" in page
    assert "name='skill_id'" not in page, "ID навыка не показываем пользователям"
    assert "ec0f2607" not in page, "ID навыка не должен попадать в HTML страницы"


def test_razdva_share_link_generated() -> None:
    """POST /razdva_share — ссылка + аккаунт автора; чужих доступов в странице нет."""
    import dialogs_share

    saved_fn = dialogs_share.share_link_with_account

    async def fake_share(_ctx, _skill_id):
        return "https://dialogs.yandex.ru/share?key=KEY1", "Константин Н."

    dialogs_share.share_link_with_account = fake_share
    try:
        srv = _server(_FakeCtx(provider=_FakeProvider(), players=[]))
        resp = asyncio.run(srv._handle_razdva_share(_FakeRequest({})))
    finally:
        dialogs_share.share_link_with_account = saved_fn
    page = resp.text
    assert "share?key=KEY1" in page
    assert "Аккаунт:</b> Константин Н." in page
    assert "@yandex.ru" not in page, "список чужих доступов не показываем"


def test_root_page_razdva_binds() -> None:
    """Настройки — строка «Раз Два»: green connected + привязки aliceId → комната."""
    ctx = _FakeCtx(provider=_FakeProvider(), players=[])
    ctx._alice_rooms_raw = (
        '{"6190344B99B042FB3B8BCBCE706DDF4FA7846E1BDB4D9C310D1C4D2BD67103FB": "Гостиная",'
        ' "731F1BDB1D04264757300AF36139EA5E5C66CC2741C37CF268062791A6386E8C": "Спальня"}'
    )
    page = asyncio.run(_server(ctx)._handle_root(_FakeRequest())).text
    assert "<b>Раз Два</b>" in page
    assert "<span style='color:green'>connected</span>" in page
    assert "6190344B99B042FB3B8BCBCE706DDF4FA7846E1BDB4D9C310D1C4D2BD67103FB → Гостиная" in page
    assert "731F1BDB1D04264757300AF36139EA5E5C66CC2741C37CF268062791A6386E8C → Спальня" in page
    # в таблице General строка «Раз Два» — после Cookies (4-я строка статуса)
    assert page.index("<tr><td><b>Cookies</b>") < page.index("<tr><td><b>Раз Два</b>")


def test_root_page_razdva_not_connected_hint() -> None:
    """Нет привязанных станций → «неподключено» + фразы подключения
    (полные, с «Алиса, скажи Раз Два, …»)."""
    ctx = _FakeCtx(provider=_FakeProvider(), players=[])
    ctx._alice_rooms_raw = "{}"
    page = asyncio.run(_server(ctx)._handle_root(_FakeRequest())).text
    assert "неподключено" in page
    assert (
        "«Алиса, скажи Раз Два, Что играет» или «Алиса, скажи Раз Два, "
        "Это комната (название комнаты)»" in page
    )


def test_factory_reset_two_step() -> None:
    """POST /factory_reset: 1-й вызов — только подтверждение (данные целы),
    2-й (confirm=1) — provider.factory_reset вызван, статусы «не подключено»."""
    provider = _FakeProvider(token="tok", by_pid={"p1": "Гостиная"})
    srv = _server(_FakeCtx(provider=provider, players=[]))
    p1 = asyncio.run(srv._handle_factory_reset(_FakeRequest())).text
    assert "Сбросить все данные?" in p1 and "Подтвердить полный сброс" in p1
    assert "Данные сброшены" not in p1
    assert provider.reset_calls == [], "без confirm данные не трогаем"
    p2 = asyncio.run(srv._handle_factory_reset(_FakeRequest({"confirm": "1"}))).text
    assert "Данные сброшены" in p2
    assert provider.reset_calls == [True]
    p3 = asyncio.run(srv._handle_root(_FakeRequest())).text
    assert "Логин в яндекс" in p3, "после сброса — не залогинен"
    assert "неподключено" in p3, "привязки станций очищены"


def test_provider_factory_reset_clears_login_and_bindings() -> None:
    """provider.factory_reset: entry/RAW ключи логина и привязок обнулены,
    рантайм-uid сброшен, WS-коннектор остановлен, плееры не тронуты."""
    provider = _provider([_FakePlayer("p1", "Душ")])
    seed = {
        "cloud_token": "tok", "yandex_uid": "123", "ya_cookies": "c=1",
        "rooms": "Душ:p1", "alice_rooms": '{"a": "Гостиная"}',
        "buttons": "Дальше", "skill_id": "x",
        "room_p1": "Душ", "buttons_p1": "true", "ma_hidden": '["p1"]',
        "tasker_ip": "1.2.3.4", "tasker_port": "1821",
        "tasker_hidden": '["p1"]', "stations": "[]",
    }
    for k, v in seed.items():
        provider._update_config_value(k, v, immediate=True)
    provider.id_gen_uid = "123"

    stopped: list[bool] = []

    class _Conn:
        async def stop(self) -> None:
            stopped.append(True)

    provider._connector = _Conn()
    asyncio.run(provider.factory_reset())

    store = provider.mass.config.store
    for k in seed:
        assert not str(store.get(k, "")).strip(), f"{k} не очищен"
    assert provider.id_gen_uid == ""
    assert provider._connector is None and stopped == [True]
    assert [p.player_id for p in provider.mass.players.all_players()] == ["p1"], (
        "плееры MA не затрагиваются"
    )


def test_stations_password_banner_missing() -> None:
    """«обновить всё» без ssh-пароля → красный баннер над выводом (владелец
    2026-12-13: без пароля опрос «формальный», mac/sn/фичи не заполняются)."""
    provider = _FakeProviderForPages()

    async def fake_round(only: str = "") -> str:
        return "ошибка: не задан ssh-пароль (форма внизу страницы)"

    mgr = types.SimpleNamespace(
        last_round_at="21:04", last_scan_at="", last_scan_rows=[],
        run_round=fake_round,
    )
    srv = _server(_FakeCtx(provider=provider, players=[]))
    srv.stations_mgr = mgr
    page = asyncio.run(srv._handle_stations(
        _FakeRequest({"op": "updall", "ip": ""}, method="POST"))).text
    assert "Задай ssh-пароль root станций (форма внизу страницы)" in page
    assert "без пароля mac/sn/фичи/пульты" in page


def test_stations_password_banner_wrong() -> None:
    """Пароль задан, но станция отвечает Permission denied → баннер «неверный»."""
    provider = _FakeProviderForPages()

    async def fake_round(only: str = "") -> str:
        return "SSH ERROR: Permission denied"

    mgr = types.SimpleNamespace(
        last_round_at="21:04", last_scan_at="", last_scan_rows=[],
        run_round=fake_round,
    )
    srv = _server(_FakeCtx(provider=_FakeProviderForPages(), players=[]))
    srv.stations_mgr = mgr
    import json as _json

    class _Prov(_FakeProviderForPages):
        def stations_raw(self) -> str:
            return _json.dumps({"stations": [], "sshPassword": "1234"})

    srv.ctx.provider = _Prov()
    page = asyncio.run(srv._handle_stations(
        _FakeRequest({"op": "updall", "ip": ""}, method="POST"))).text
    assert "пароль, похоже, неверный" in page


def test_stations_no_banner_on_success() -> None:
    """Пароль задан, опрос прошёл без ошибок → баннера нет."""
    provider = _FakeProviderForPages()

    async def fake_round(only: str = "") -> str:
        return "станция 192.168.1.105: mac=aa sn=123 комната=Гостиная"

    mgr = types.SimpleNamespace(
        last_round_at="21:04", last_scan_at="", last_scan_rows=[],
        run_round=fake_round,
    )
    srv = _server(_FakeCtx(provider=_FakeProviderForPages(), players=[]))
    srv.stations_mgr = mgr
    import json as _json

    class _Prov(_FakeProviderForPages):
        def stations_raw(self) -> str:
            return _json.dumps({"stations": [], "sshPassword": "1234"})

    srv.ctx.provider = _Prov()
    page = asyncio.run(srv._handle_stations(
        _FakeRequest({"op": "updall", "ip": ""}, method="POST"))).text
    assert "password_problem" not in page
    assert "Задай ssh-пароль" not in page and "неверный" not in page


def test_stations_service_cells_install_and_labels() -> None:
    """Ячейка сервиса: не установлен + файлы в репо → кнопка «установить»;
    у установленного — стоп/старт/удалить (переименовано из «удалить фичу»);
    без файлов в репо — пометка «установка донором». Плюс manifest из репо."""
    from pathlib import Path as _P
    stations = _load("stations_for_cells", BRIDGE / "stations.py", package=True)

    not_inst = {"services": {"wp": {}}}
    html = stations._service_html(not_inst, "wp", "лок.команды", installable=True)
    assert "не установлен" in html and ">установить<" in html
    assert "inst:wp" in html
    html_no = stations._service_html(not_inst, "wp", "лок.команды", installable=False)
    assert "файлы в репо отсутствуют" in html_no

    inst = {"services": {"wp": {"inst": True, "run": True}}}
    html_ok = stations._service_html(inst, "wp", "лок.команды")
    assert ">стоп<" in html_ok and ">старт<" in html_ok and ">удалить<" in html_ok
    assert "удалить фичу" not in html_ok, "кнопка переименована в «удалить»"

    assert stations.SERVICE_FILES["wp"][0][1] == "/data/opt/bin/commandslistener.sh"
    assert stations.SERVICE_FILES["ap"][0][1] == "/data/opt/airplay/.asoundrc"
    assert all(stations.service_files_available(k) for k in ("wp", "bt", "sq", "ap")), (
        "все четыре фичи — из репо (station_features)"
    )
    assert (_P(stations.STATION_FEATURE_DIR) / "wp" / "commandslistener.sh").exists()


def test_stations_op_inst_dispatch() -> None:
    """op=inst:<service> → mgr.features_install_repo(ip, service) — установка
    фичи из репо (кнопка «установить» на не-установленной фиче)."""
    provider = _FakeProviderForPages()
    calls: list[tuple[str, str]] = []

    async def fake_features_install_repo(ip: str, service: str, server_ip: str = "") -> str:
        calls.append((ip, service))
        return f"установлено {service} на {ip}"

    mgr = types.SimpleNamespace(
        last_round_at="21:04", last_scan_at="", last_scan_rows=[],
        features_install_repo=fake_features_install_repo,
    )
    srv = _server(_FakeCtx(provider=provider, players=[]))
    srv.stations_mgr = mgr
    import json as _json

    class _Prov(_FakeProviderForPages):
        def stations_raw(self) -> str:
            return _json.dumps({"stations": [], "sshPassword": "1234"})

    srv.ctx.provider = _Prov()
    asyncio.run(srv._handle_stations(
        _FakeRequest({"op": "inst:wp", "ip": "192.168.1.117"}, method="POST")))
    assert calls == [("192.168.1.117", "wp")], (
        "op inst:<service> диспетчерится в features_install_repo(ip, service)"
    )


def test_stations_service_remove_bt_branch() -> None:
    """«удалить» у BT-пульта удаляет ИМЕННО BT: init S99btkeys, btrcv/bt-*.sh,
    bt.conf + возврат вендорского bluetoothd. Раньше ветки bt в
    script_service_remove не было — фоллбек на else сносил лок.команды (wp)."""
    stations = _stations_module()
    s = stations.script_service_remove("bt")
    assert "S99btkeys" in s and "/data/opt/bin/btrcv" in s
    for f in ("bt-listeners-start.sh", "bt-connect.sh", "btkeys-grab.sh",
              "/data/opt/bt.conf"):
        assert f in s, f"удаление bt должно трогать {f}"
    assert "вендор bluetoothd возвращён" in s
    assert "S97cmdlistener" not in s and "commandslistener" not in s, (
        "bt-ветка не должна сносить лок.команды"
    )
    w = stations.script_service_remove("wp")
    assert "S97cmdlistener" in w and "commandslistener.sh" in w, "wp не сломан"


def test_stations_service_bt_on_restores_autostart() -> None:
    """«старт» BT возвращает S99btkeys из /data/opt/disabled (после «стоп»
    автозапуск снимался и не восстанавливался — стек не поднимался при
    ребуте станции) и поднимает слушателей; «стоп» гасит и супервизоры
    демона (иначе Entware bluetoothd воскресает через 5с)."""
    stations = _stations_module()
    on = stations.script_service("bt", True)
    assert "/data/opt/disabled" in on and "/etc/init.d/S99btkeys" in on
    assert "bt-listeners-start.sh" in on
    off = stations.script_service("bt", False)
    assert "S99btkeys" in off and "вендор bluetoothd возвращён" in off
    assert "bt-listeners-st[a]rt" in off, "супервизоры bt-listeners гасятся"
    assert "bluetooth[d] " in off, "while-цикл Entware bluetoothd гасится"


def test_stations_bt_run_probe_sees_stack_without_remotes() -> None:
    """«старт» BT обязан включать фичу даже с нулём пультов (владелец 23.12):
    BT_RUN теперь «работает» по факту Entware-стека (bluetoothd -n -E под
    супервизором bt-listeners-start), а не только по живым btrcv — их нет,
    пока пульт не подключён. Вендорский bluetoothd -E -d сигнатуру не матчит,
    поэтому после «стоп» остаётся честный «остановлен»."""
    stations = _stations_module()
    probe = stations.script_status()
    assert "BT_RUN=" in probe and "btrc[v]" in probe
    assert "bluetoot[h]d -n -E" in probe, (
        "BT_RUN должен считать стек (bluetoothd -n -E), иначе «старт» без "
        "пультов показывает «остановлен»"
    )


def test_service_html_bt_not_installed_shows_start() -> None:
    """После «удалить» (inst=0) у BT-пульта остаётся кнопка «старт» — фича
    включается с нуля (mgr.service() переустановит из репо); у остальных фич
    «старт» в не-установленном состоянии не появляется (стартовать нечего)."""
    stations = _stations_module()
    html = stations._service_html(
        {"ip": "1.2.3.4", "services": {"bt": {"inst": False, "run": False}}},
        "bt", "BT-пульт", True,
    )
    assert "inst:bt" in html and "установить" in html
    assert "srv:bt:on" in html and ">старт<" in html, (
        "у не-установленного BT должна быть кнопка «старт»"
    )
    html_wp = stations._service_html(
        {"ip": "1.2.3.4", "services": {"wp": {"inst": False, "run": False}}},
        "wp", "лок.команды", True,
    )
    assert "srv:wp:on" not in html_wp, (
        "у не-bt фич «старт» в не-установленном состоянии не добавляем"
    )
    html_on = stations._service_html(
        {"ip": "1.2.3.4", "services": {"bt": {"inst": True, "run": False}}},
        "bt", "BT-пульт", True,
    )
    assert html_on.count("srv:bt:on") == 1, (
        "у установленного BT кнопка «старт» не задублилась"
    )


def test_stations_btpoll_get_marker() -> None:
    """GET /stations?btpoll=<ip> → текст маркера /tmp/btc-page.done станции
    («ok»/«fail»; пусто, пока сопряжение идёт) — страница обновится сама."""
    provider = _FakeProviderForPages()
    asked: list[tuple[str, str]] = []

    async def fake_op_ssh(ip: str, script: str) -> str:
        asked.append((ip, script))
        return "ok\n"

    mgr = types.SimpleNamespace(
        last_round_at="", last_scan_at="", last_scan_rows=[],
        op_ssh=fake_op_ssh,
    )
    srv = _server(_FakeCtx(provider=provider, players=[]))
    srv.stations_mgr = mgr

    class _Prov(_FakeProviderForPages):
        def stations_raw(self) -> str:
            return json.dumps({"stations": [], "sshPassword": "1234"})

    srv.ctx.provider = _Prov()
    resp = asyncio.run(srv._handle_stations(_FakeRequest(
        query={"btpoll": "192.168.1.113"}, method="GET")))
    assert resp.text.strip() == "ok"
    assert asked and asked[0][0] == "192.168.1.113"
    assert "btc-page.done" in asked[0][1]


def test_stations_page_poll_after_btconn() -> None:
    """v9.4.11 (PRG — Post/Redirect/Get): POST btconn с реальным запуском
    («ЗАПУЩЕНО») → 302 на GET /stations?btpoll_show=<ip> (страница с
    JS-поллингом маркера); отказ («фаза подключения»/«пульт уже сопряжён»)
    рендерится НАПРЯМУЮ, без поллинга. Прежний рендер в ответе на POST ломал
    цикл поллинга: его location.reload() переотправлял POST (браузер молча
    ресабмитит форму при JS-reload) → новый прогон каждые ~70с БЕЗ единого
    клика (Гараж 24.12: 23:09→23:10→23:11 — три прогона на один клик)."""
    provider = _FakeProviderForPages()
    replies = iter(["ЗАПУЩЕНО", "сопряжение уже идёт — фаза подключения. ЖМИТЕ КНОПКИ"])

    async def fake_bt_connect(ip: str) -> str:
        return next(replies)

    mgr = types.SimpleNamespace(
        last_round_at="", last_scan_at="", last_scan_rows=[],
        bt_connect=fake_bt_connect,
    )
    srv = _server(_FakeCtx(provider=provider, players=[]))
    srv.stations_mgr = mgr

    class _Prov(_FakeProviderForPages):
        def stations_raw(self) -> str:
            return json.dumps({"stations": [], "sshPassword": "1234"})

    srv.ctx.provider = _Prov()

    found = None
    try:
        found = asyncio.run(srv._handle_stations(_FakeRequest(
            {"op": "btconn", "ip": "192.168.1.113"}, method="POST")))
    except Exception as exc:  # web.HTTPFound — в aiohttp это и Response, и Exception
        found = exc
    assert getattr(found, "status", None) == 302, (
        "v9.4.11: запуск сопряжения → 302 (PRG), а не рендер POST-страницы")
    loc = found.headers["Location"]
    assert "btpoll_show=192.168.1.113" in loc, loc

    page = asyncio.run(srv._handle_stations(_FakeRequest(
        query={"btpoll_show": "192.168.1.113"}))).text
    assert "var ip='192.168.1.113'" in page, "JS-поллинг с адресом станции"
    assert "?btpoll=" in page and "btpoll-hint" in page
    assert "location.href=location.pathname" in page, (
        "v9.4.11: поллер уходит на ЧИСТЫЙ GET /stations — reload переотправлял "
        "POST и перезапускал прогон")
    page_clean = asyncio.run(srv._handle_stations(_FakeRequest())).text
    assert "btpoll-hint" not in page_clean
    page3 = asyncio.run(srv._handle_stations(_FakeRequest(
        {"op": "btconn", "ip": "192.168.1.113"}, method="POST"))).text
    assert "?btpoll=" not in page3 and "btpoll-hint" not in page3, (
        "v9.4.7: отказ (без «ЗАПУЩЕНО») рендерится напрямую без поллинга")
    assert "фаза подключения" in page3, "сообщение отказа видно на странице"


def test_stations_row_updates_after_btrm() -> None:
    """v9.4.8: ответ POST «удалить пульт» рендерится по СВЕЖЕМУ root —
    в строке сразу «0 шт» и кнопка «подключить пульт» вместо списка пультов
    с «удалить» (раньше ответ показывал до-операционное состояние: bt_remove
    мутирует и сохраняет СВОЙ экземпляр root, а рендер шёл по корню,
    распарсенному до операции)."""
    stations = _stations_module()

    class _Prov:
        def __init__(self) -> None:
            self.raw = json.dumps({"stations": [
                dict(stations.EMPTY_STATION, ip="192.168.1.132", room="Гараж",
                     services={"bt": {"inst": True, "run": True}},
                     btRemotes="1", btBonds="93:2b:c3:16:c7:4e G20SPRO",
                     btConf="93:2b:c3:16:c7:4e Гараж"),
            ], "sshPassword": "1234"})

        def stations_raw(self) -> str:
            return self.raw

        async def set_stations_root(self, raw: str) -> None:
            self.raw = raw

    provider = _Prov()

    async def fake_bt_remove(ip: str, mac: str) -> str:
        data = json.loads(provider.raw)
        data["stations"][0].update(btRemotes="0", btBonds="", btConf="")
        provider.raw = json.dumps(data)
        await provider.set_stations_root(provider.raw)
        return f"пульт {mac} удалён"

    mgr = types.SimpleNamespace(
        last_round_at="18:00", last_scan_at="", last_scan_rows=[],
        bt_remove=fake_bt_remove,
    )
    srv = _server(_FakeCtx(provider=provider, players=[]))
    srv.stations_mgr = mgr
    page = asyncio.run(srv._handle_stations(_FakeRequest(
        {"op": "btrm:93:2b:c3:16:c7:4e", "ip": "192.168.1.132"},
        method="POST"))).text
    assert "подключить пульт" in page, (
        "после удаления пульта кнопка «подключить пульт» появилась в ответе")
    assert "замена пульт" not in page, "подсказка «замена» ушла вместе с пультом"
    assert "0 шт" in page, "счётчик пультов — 0"
    assert "пульт 93:2b:c3:16:c7:4e удалён" in page, "журнал операции в ответе"


def test_bt_connect_passes_station_room() -> None:
    """bt_connect передаёт комнату СТАНЦИИ в bt-connect.sh ($2=room) — иначе
    скрипт берёт комнату из протухшего default bt.conf (кейс .132: default
    «Гостиная» при станции в «Гараж» → новый пульт рулил Гостиной/HomePod1,
    а не Гаражом/JBL white). Станция без комнаты в таблице — аргумент не
    добавляется (скрипт, как и раньше, берёт default из bt.conf)."""
    stations = _stations_module()

    class _Prov:
        def __init__(self) -> None:
            self.raw = json.dumps({"stations": [
                dict(stations.EMPTY_STATION, ip="192.168.1.132", room="Гараж"),
                dict(stations.EMPTY_STATION, ip="192.168.1.999", room=""),
            ], "sshPassword": "1234"})

        def stations_raw(self) -> str:
            return self.raw

        async def set_stations_root(self, raw: str) -> None:
            self.raw = raw

        def get_config_value(self, key: str) -> str:
            return ""

    provider = _Prov()
    ctx = types.SimpleNamespace(provider=provider, rooms={}, mass=None)
    stations.set_context(ctx)
    mgr = stations.StationsManager(ctx)
    seen: list[str] = []

    async def fake_ssh_run(ip, port, password, script, timeout=35):
        seen.append(script)
        return "ЗАПУЩЕНО"

    orig = stations.ssh_run
    stations.ssh_run = fake_ssh_run
    try:
        asyncio.run(mgr.bt_connect("192.168.1.132"))
        asyncio.run(mgr.bt_connect("192.168.1.999"))
    finally:
        stations.ssh_run = orig
    assert seen[0] == "cat /tmp/btc-phase 2>/dev/null", (
        "v9.4.4: первый вызов — проба фазы CONNECT (/tmp/btc-phase)")
    assert "bluetooth" in seen[1] and "grep -E" in seen[1], (
        "v9.4.6: второй вызов — проба живых бондов (сопряжение только при "
        "отсутствии пульта)")
    assert '/data/opt/bin/bt-connect.sh "" "Гараж"' in seen[2], (
        "комната станции — вторым аргументом ($2=room), первый пуст (MAC=автопоиск); "
        "внутрь одинарных кавычек setsid sh -c '…' комната вставляется в двойных"
    )
    assert seen[3] == "cat /tmp/btc-phase 2>/dev/null"
    assert '/data/opt/bin/bt-connect.sh ""' not in seen[5] \
        and "bt-connect.sh </dev/null" in seen[5], "без комнаты — прежний вызов"


def test_bt_connect_refuses_when_bonded() -> None:
    """v9.4.6: на станции есть bonded-пульт (любое хранилище) → bt_connect
    возвращает «пульт уже сопряжён — удалите», прогон НЕ запускается (кнопка
    на странице скрыта; серверная проверка ловит протухший статус)."""
    stations = _stations_module()

    class _Prov:
        def __init__(self) -> None:
            self.raw = json.dumps({"stations": [
                dict(stations.EMPTY_STATION, ip="192.168.1.132", room="Гараж"),
            ], "sshPassword": "1234"})

        def stations_raw(self) -> str:
            return self.raw

        async def set_stations_root(self, raw: str) -> None:
            self.raw = raw

        def get_config_value(self, key: str) -> str:
            return ""

    provider = _Prov()
    ctx = types.SimpleNamespace(provider=provider, rooms={}, mass=None)
    stations.set_context(ctx)
    mgr = stations.StationsManager(ctx)
    seen: list[str] = []

    async def fake_ssh_run(ip, port, password, script, timeout=35):
        seen.append(script)
        if script.startswith("cat /tmp/btc-phase"):
            return "ok"                     # фаза не-connect
        if "grep -E" in script:
            return "93:2B:C3:16:C7:4E"      # проба бондов → бонд есть
        return "BT_RUN=1\nBT_REMOTES=1\nBT_CONF=93:2b:c3:16:c7:4e Гараж"  # статус

    orig = stations.ssh_run
    stations.ssh_run = fake_ssh_run
    try:
        msg = asyncio.run(mgr.bt_connect("192.168.1.132"))
    finally:
        stations.ssh_run = orig
    assert "пульт уже сопряжён" in msg and "93:2B:C3:16:C7:4E" in msg, (
        "бонд на станции → отказ без запуска поиска")
    assert len(seen) == 4, (
        "после отказа: фаза + бонды + статус + звук-подтверждение, запуска нет")
    assert "success.wav" in seen[3], (
        "v9.4.9: отказ звучит success-бипом (мост играет его сам)")


def test_station_row_btconn_button_visibility() -> None:
    """v9.4.6: кнопка «подключить пульт» — только при установленном BT И
    отсутствии пультов (удалён/не было). При сопряжённом пульте кнопка скрыта
    (подсказка «замена — сначала удалить»); BT не установлен → кнопки нет."""
    stations = _stations_module()
    base = dict(stations.EMPTY_STATION, ip="192.168.1.132", room="Гараж",
                services={"bt": {"inst": True, "run": True}})

    bonded = dict(base, btBonds="93:2b:c3:16:c7:4e G20SPRO",
                  btConf="93:2b:c3:16:c7:4e Гараж")
    row = stations._station_row(1, bonded)
    assert "подключить пульт" not in row, (
        "при сопряжённом пульте кнопки «подключить пульт» быть не должно")
    assert "замена пульта" in row, "подсказка про «удалить» для замены"
    assert "удалить" in row, "кнопка удаления пульта доступна"

    empty = dict(base, btBonds="", btConf="")
    row2 = stations._station_row(1, empty)
    assert "подключить пульт" in row2, (
        "пульта нет → кнопка «подключить пульт» видна")

    no_bt = dict(base, btBonds="", btConf="", services={})
    row3 = stations._station_row(1, no_bt)
    assert "подключить пульт" not in row3, (
        "BT не установлен → кнопки сопряжения нет")


def test_bt_connect_connect_phase_guard() -> None:
    """v9.4.4: клик «подключить пульт» во время фазы CONNECT НЕ убивает прогон —
    мост читает /tmp/btc-phase станции и возвращает «ЖМИТЕ КНОПКИ», не запуская
    новый прогон (кейс Гараж 24.12: клики каждые ~80с убивали connect-цикл
    BPR2S до успеха: НАЙДЕН → connect-цикл → клик → kill → снова поиск).
    Протухшая фаза (>240с = RUN_MAX-бюджет) → обычный запуск."""
    stations = _stations_module()
    import time as _time

    class _Prov:
        def __init__(self) -> None:
            self.raw = json.dumps({"stations": [
                dict(stations.EMPTY_STATION, ip="192.168.1.132", room="Гараж"),
            ], "sshPassword": "1234"})

        def stations_raw(self) -> str:
            return self.raw

        async def set_stations_root(self, raw: str) -> None:
            self.raw = raw

        def get_config_value(self, key: str) -> str:
            return ""

    provider = _Prov()
    ctx = types.SimpleNamespace(provider=provider, rooms={}, mass=None)
    stations.set_context(ctx)
    mgr = stations.StationsManager(ctx)
    seen: list[str] = []
    fresh = str(int(_time.time()) - 30)
    stale = str(int(_time.time()) - 600)
    replies = iter([f"connect {fresh}", f"connect {stale}"])

    async def fake_ssh_run(ip, port, password, script, timeout=35):
        seen.append(script)
        if script.startswith("cat /tmp/btc-phase"):
            return next(replies)
        return "ЗАПУЩЕНО"

    orig = stations.ssh_run
    stations.ssh_run = fake_ssh_run
    try:
        msg = asyncio.run(mgr.bt_connect("192.168.1.132"))
        assert seen == ["cat /tmp/btc-phase 2>/dev/null"], (
            "в фазе CONNECT новый прогон не запускается")
        msg2 = asyncio.run(mgr.bt_connect("192.168.1.132"))
    finally:
        stations.ssh_run = orig
    assert "фаза подключения" in msg and "ЖМИТЕ КНОПКИ" in msg, (
        "свежая фаза CONNECT → клик не перезапускает прогон")
    assert any("bt-connect.sh" in s for s in seen), (
        "протухшая фаза (>240с) → обычный запуск прогонa")


# --- btPlayer (рулит плеером) / add_station ---------------------------------


def _stations_module():
    return _load("stations", BRIDGE / "stations.py")


def test_stations_btplayer_room_not_player() -> None:
    """«рулит плеером» — только плеер из привязки комната→плеер.

    bt.conf default хранит КОМНАТУ УДЯ (пишет room_sync), поэтому значение
    из bt.conf в поле плеера попадать не должно (кейс .115: при пустой
    привязке показывалось «рулит плеером: Гостиная» — комната вместо плеера).
    """
    stations = _stations_module()
    root = stations.parse_stations_root('{"stations": [], "sshPassword": "1234"}')
    st = dict(stations.EMPTY_STATION, ip="192.168.1.115")
    res = (
        "MAC=b8:87:6e:2b:d4:b4\nSERIAL=SN115\nROOM=Гостиная\nWP_INST=1\nWP_RUN=1\n"
        "BT_CONF=server 1.2.3.4:8888|default Гостиная|\n"
    )
    # без привязки комната→плеер поле пустое — и НЕ комната из bt.conf
    stations.set_context(types.SimpleNamespace(rooms={}, mass=None))
    stations.apply_status_sync(root, st, res, None)
    assert st["btPlayer"] == "", (
        "комната из bt.conf (default Гостиная) не должна попадать в «рулит плеером»"
    )
    # с привязкой комната→плеер — имя плеера комнаты
    mass = types.SimpleNamespace(players=types.SimpleNamespace(
        get_player=lambda pid: types.SimpleNamespace(name="HomePod1")))
    stations.set_context(types.SimpleNamespace(rooms={"Гостиная": "p1"}, mass=mass))
    stations.apply_status_sync(root, st, res, None)
    assert st["btPlayer"] == "HomePod1", "в «рулит плеером» — плеер комнаты"


def test_stations_add_station_probes_and_names() -> None:
    """add_station: сразу опрос статуса + имя/комната из УДЯ — строка без
    «анонима» до «обновить всё»; повторное добавление — не дубликат."""
    stations = _stations_module()

    class _Prov:
        def __init__(self) -> None:
            self.raw = json.dumps({"stations": [], "sshPassword": "1234"})

        def stations_raw(self) -> str:
            return self.raw

        async def set_stations_root(self, raw: str) -> None:
            self.raw = raw

        def get_config_value(self, key: str) -> str:
            return "tok" if key == "cloud_token" else ""

    provider = _Prov()
    ctx = types.SimpleNamespace(provider=provider, rooms={}, mass=None)
    stations.set_context(ctx)
    mgr = stations.StationsManager(ctx)
    mgr.last_scan_rooted = ["192.168.1.115"]
    status = (
        "MAC=b8:87:6e:2b:d4:b4\nSERIAL=SN115\nROOM=Гостиная\nWP_INST=1\nWP_RUN=1\n"
        "BT_CONF=server 1.2.3.4:8888|default Гостиная|\n"
    )

    async def fake_ssh_run(ip, port, password, script, timeout=35):
        return status

    async def fake_yinfo(token):
        assert token == "tok", "матч по УДЯ идёт с OAuth-токеном облака (CONF_CLOUD_TOKEN)"
        return {
            "devices": [
                {"name": "Гостиная", "room": "r1",
                 "quasar_info": {"device_id": "SN115"}},
            ],
            "rooms": [{"id": "r1", "name": "Гостиная"}],
        }

    orig = (stations.ssh_run, stations.fetch_yandex_info)
    stations.ssh_run = fake_ssh_run
    stations.fetch_yandex_info = fake_yinfo
    try:
        out = asyncio.run(mgr.add_station("192.168.1.115"))
    finally:
        (stations.ssh_run, stations.fetch_yandex_info) = orig
    assert "Гостиная" in out, "имя станции подтянуто сразу при добавлении"
    st = stations.find_by_ip(
        json.loads(provider.raw)["stations"], "192.168.1.115")
    assert st is not None and st["name"] == "Гостиная" and st["room"] == "Гостиная"
    assert st["services"]["wp"]["inst"] is True, "фичи с станции прочитаны при добавлении"
    out2 = asyncio.run(mgr.add_station("192.168.1.115"))
    assert "Новых станций нет" in out2, "повторное добавление не создаёт дубликат"


# --- диагностика УДЯ (op=udja) -----------------------------------------------


def test_stations_udja_debug_reports_missing() -> None:
    """Диагностика УДЯ: матч по серийнику виден построчно; серийники вне УДЯ
    помечены явно; quasar-устройства УДЯ вне списка станций перечислены."""
    stations = _stations_module()
    root = {"stations": [
        dict(stations.EMPTY_STATION, ip="192.168.1.115",
             name="Гостиная", serial="SN115"),
        dict(stations.EMPTY_STATION, ip="192.168.1.117",
             name="Спальня", serial="SN117"),
    ], "sshPassword": "1234"}

    class _Prov:
        def stations_raw(self) -> str:
            return json.dumps(root)

        async def set_stations_root(self, raw: str) -> None:
            pass

        def get_config_value(self, key: str) -> str:
            return "tok" if key == "cloud_token" else ""

    ctx = types.SimpleNamespace(provider=_Prov(), rooms={}, mass=None)
    stations.set_context(ctx)
    mgr = stations.StationsManager(ctx)

    async def fake_yinfo(token):
        return {
            "devices": [
                {"name": "Гостиная", "room": "r1",
                 "quasar_info": {"device_id": "SN115"}},
                {"name": "Кухня-гость", "room": "r2",
                 "quasar_info": {"device_id": "OTHER1"}},
            ],
            "rooms": [{"id": "r1", "name": "Гостиная"},
                      {"id": "r2", "name": "Кухня"}],
        }

    orig = stations.fetch_yandex_info
    stations.fetch_yandex_info = fake_yinfo
    try:
        out = asyncio.run(mgr.udja_debug())
    finally:
        stations.fetch_yandex_info = orig
    assert "УДЯ: «Гостиная», комната «Гостиная»" in out, "матч .115 по серийнику"
    assert "В УДЯ НЕ НАЙДЕН" in out, "серийник .117 вне УДЯ помечен явно"
    assert "вне списка станций" in out and "Кухня-гость" in out, (
        "чужие quasar-устройства УДЯ перечислены отдельным блоком"
    )


def test_stations_op_udja_dispatch() -> None:
    """op=udja → mgr.udja_debug() (кнопка «диагностика УДЯ» на /stations)."""
    provider = _FakeProviderForPages()
    calls: list[str] = []

    async def fake_udja() -> str:
        calls.append("udja")
        return "УДЯ: устройств 1"

    mgr = types.SimpleNamespace(
        last_round_at="", last_scan_at="", last_scan_rows=[],
        udja_debug=fake_udja,
    )
    srv = _server(_FakeCtx(provider=provider, players=[]))
    srv.stations_mgr = mgr

    class _Prov(_FakeProviderForPages):
        def stations_raw(self) -> str:
            return json.dumps({"stations": [], "sshPassword": "1234"})

    srv.ctx.provider = _Prov()
    asyncio.run(srv._handle_stations(
        _FakeRequest({"op": "udja"}, method="POST")))
    assert calls == ["udja"], "op=udja диспетчерится в udja_debug()"


def test_stations_server_ip_prefers_request_host() -> None:
    """_server_ip: адрес из запроса пользователя ПЕРВЫЙ (кнопки /stations
    ходят на статический .112); base_url (старый DHCP .123) и UDP-проба
    его не перебивают."""
    stations = _stations_module()
    streams = types.SimpleNamespace(base_url="http://192.168.1.123:8888")
    ctx = types.SimpleNamespace(mass=types.SimpleNamespace(streams=streams), provider=None)
    stations.set_context(ctx)
    mgr = stations.StationsManager(ctx)

    async def fake_local():
        return "192.168.1.123"

    orig = stations.local_ip
    stations.local_ip = fake_local
    try:
        mgr.last_request_host = "192.168.1.112"
        assert asyncio.run(mgr._server_ip()) == "192.168.1.112", (
            "request host сильнее base_url (.123)"
        )
        mgr.last_request_host = ""
        assert asyncio.run(mgr._server_ip()) == "192.168.1.123", (
            "без request host — base_url"
        )
        streams.base_url = ""
        assert asyncio.run(mgr._server_ip()) == "192.168.1.123", (
            "без request host и base_url — UDP-проба"
        )
        mgr.last_request_host = "127.0.0.1"
        assert asyncio.run(mgr._server_ip()) == "192.168.1.123", (
            "loopback request host игнорируется"
        )
    finally:
        stations.local_ip = orig


def test_stations_wp_script_phrases_trimmed() -> None:
    """commandslistener v8 (репо): урезанные триггеры — без «включи колонку»,
    «найди файл», «диск», «установи/ограничение/громкость», «какая громкость»;
    установщик не перезаписывает bt.conf целиком (бонды пультов сохраняются).
    """
    script = (BRIDGE / "station_features" / "wp" / "commandslistener.sh").read_text(
        encoding="utf-8")
    for gone in ("включи колонку", "найди файл", '"диск', "ограничение",
                 "установи лимит", "какая громкость", "какое ограничение",
                 '"канал "*'):
        assert gone not in script, f"лишний триггер в репо-скрипте: {gone}"
    for kept in ("выбери колонку", '"файл "*', '"лимит "*', '"какой лимит"*',
                 "hook_bind", "hook_find_file", "hook_volume", "hook_volume_get",
                 "v8"):
        assert kept in script, f"нужный триггер отсутствует: {kept}"
    src = (BRIDGE / "stations.py").read_text(encoding="utf-8")
    assert "sed -i 's|^server .*|server" in src and "cat > /data/opt/bt.conf" not in src, (
        "установка wp/bt обновляет в bt.conf только server/default — "
        "строки привязок пультов не затираются"
    )


def test_stations_wp_commands_list_matches_script() -> None:
    """ПРАВИЛО: меняем фичу (commandslistener.sh) — обновляем таблицу команд
    на странице /stations (WP_COMMANDS). Тест ловит расхождение в обе стороны:
    каждое базовое слово кейзов dispatch() должно быть в таблице на странице,
    и каждый триггер из таблицы должен существовать в скрипте.
    """
    import re as _re

    stations = _stations_module()
    script = (BRIDGE / "station_features" / "wp" / "commandslistener.sh").read_text(
        encoding="utf-8")
    body = script.split("dispatch(){", 1)[1].split("\n}", 1)[0]
    script_words = {
        m.group(1).split()[0].lower().rstrip("*")
        for m in _re.finditer(r'"([А-Яа-яA-Za-z][^"]*?)\*?"', body)
    }
    page_text = " ".join(ph for ph, _ in stations.WP_COMMANDS).lower()
    missing_on_page = sorted(
        w for w in script_words if w not in page_text
    )
    assert not missing_on_page, (
        "в dispatch() есть триггеры, которых нет в WP_COMMANDS на /stations: "
        + ", ".join(missing_on_page)
    )
    page_words = {ph.split()[0].lower() for ph, _ in stations.WP_COMMANDS}
    missing_in_script = sorted(w for w in page_words if w not in script_words)
    assert not missing_in_script, (
        "WP_COMMANDS рекламирует триггеры, которых нет в dispatch(): "
        + ", ".join(missing_in_script)
    )
    root = {"stations": [], "sshPassword": "1234", "yandexOui": []}
    html = stations.render_page(
        types.SimpleNamespace(
            last_round_at="", last_scan_at="", last_scan_rows=[]),
        root,
    )
    assert "Голосовые команды лок.команд" in html, "блок команд на /stations"
    assert "<th>Фраза</th><th>Что делает</th>" in html, "таблица Фраза/Что делает"
    assert "«Алиса, что играет»" in html, "префикс «Алиса,» в каждой фразе"
    assert "«Алиса, выбери колонку Имя»" in html and "«Алиса, лимит N»" in html
    assert "class='cmdt'" in html, "команды — таблицей, основным шрифтом"
    assert html.index("Голосовые команды лок.команд") < html.index("<table class='st'>"), (
        "блок команд стоит после описания и ПЕРЕД таблицей станций"
    )


if __name__ == "__main__":
    main()

