"""Тесты «Время-Громкость» (timevol.py, phrases.py, __init__.py).

Паритет Player.schedule sa_client: строка «22:3,08:5» = в 22:00 громкость 3,
в 08:00 громкость 5 — ступенчатые пресеты по часам (valueVolumeByTime).
UI: колонка «Время-Громкость» на General (POST /timevol) + глобальный тумблер
под таблицей (POST /timevol_on, выкл = фича заблокирована для всех плееров).
Применение — ТОЛЬКО при включении плеера (apply_for_player, паритет
wakeAndSetVolume sa_client): точки включения = УДЯ on/channel (context.do_command)
и фразы play/search/spotify (phrases.py). Шедулера нет.
Провайдер тестируется на реальном классе с подменой music_assistant*-модулей.
Запуск: python3 tests/test_timevol.py  (или pytest)
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from datetime import datetime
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
    """instance_id/get_config_value/_update_config_value (как в MA 2.10.15)."""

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

_bridge_pkg = _load("yandex_bridge", BRIDGE / "__init__.py", package=True)
config_mod = _load("config", BRIDGE / "config.py")
_load("ma_api", BRIDGE / "ma_api.py")
timevol_mod = _load("timevol", BRIDGE / "timevol.py")
_load("context", BRIDGE / "context.py")
phrases = _load("phrases", BRIDGE / "phrases.py")

YandexBridgeProvider = _bridge_pkg.YandexBridgeProvider
PhraseServer = phrases.PhraseServer
parse_timevol = timevol_mod.parse_timevol
timevol_string = timevol_mod.timevol_string
expected_volume = timevol_mod.expected_volume


# --- фейки --------------------------------------------------------------------


class _FakePlayer:
    def __init__(self, pid: str, name: str, playback: str = "idle", volume: int = 10) -> None:
        self.player_id = pid
        self.name = name
        self.volume_level = volume
        self.playback_state = playback
        self.available = True
        self.is_web_player = False


class _FakePlayers:
    def __init__(self, players: list[_FakePlayer]) -> None:
        self._players = players

    def all_players(self) -> list[_FakePlayer]:
        return list(self._players)

    def get_player(self, pid: str) -> _FakePlayer | None:
        return next((p for p in self._players if p.player_id == pid), None)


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
    """Стаб провайдера для HTTP-тестов страницы (timevol-часть)."""

    def __init__(
        self,
        token: str = "tok",
        by_pid: dict[str, str] | None = None,
        timevol_by_pid: dict[str, str] | None = None,
        timevol_on: bool = False,
    ) -> None:
        self._token = token
        self._by_pid = dict(by_pid or {})
        self._connector = None
        self._timevol_by_pid = dict(timevol_by_pid or {})
        self._timevol_on = timevol_on
        self.timevol_set_calls: list[tuple[str, str]] = []
        self.timevol_toggle_calls: list[bool] = []

    def get_config_value(self, key: str, default=None):
        return self._token if key == "cloud_token" else default

    def player_rooms_raw(self) -> dict[str, str]:
        return dict(self._by_pid)

    def player_timevol_raw(self) -> dict[str, str]:
        return dict(self._timevol_by_pid)

    async def set_player_timevol(self, player_id: str, value: str) -> str:
        self.timevol_set_calls.append((player_id, value))
        normalized = timevol_string(parse_timevol(value))
        if normalized:
            self._timevol_by_pid[player_id] = normalized
        else:
            # пустое/битое = вернуть дефолт sa_client (как реальный провайдер)
            self._timevol_by_pid[player_id] = config_mod.TIMEVOL_DEFAULT
        return normalized

    def timevol_enabled(self) -> bool:
        return self._timevol_on

    async def set_timevol_enabled(self, enabled: bool) -> bool:
        self.timevol_toggle_calls.append(bool(enabled))
        self._timevol_on = bool(enabled)
        return bool(enabled)


class _FakeCtx:
    def __init__(self, provider=None, players: list[_FakePlayer] | None = None) -> None:
        self.provider = provider
        self.mass = _FakeMass(players or [])
        self.rooms: dict[str, str] = {}
        self.uid = "409821939"


class _FakeRequest:
    def __init__(self, form: dict[str, str] | None = None) -> None:
        self._form = form or {}

    async def post(self) -> dict[str, str]:
        return dict(self._form)


def _server(ctx) -> PhraseServer:
    srv = PhraseServer(ctx, port=0)
    srv._check_yandex_name = lambda token: asyncio.sleep(0, result="Константин")
    return srv


# --- parse_timevol / timevol_string -------------------------------------------


def test_parse_timevol_owner_format() -> None:
    """Формат владельца «22:3,08:5» → {22: 3, 8: 5} (час:громкость)."""
    assert parse_timevol("22:3,08:5") == {22: 3, 8: 5}


def test_parse_timevol_sa_client_default() -> None:
    """Пресет по умолчанию sa_client (0:10,7:15,9:20,20:15,22:10)."""
    assert parse_timevol("0:10,9:20,20:15,22:10,7:15") == {
        0: 10, 7: 15, 9: 20, 20: 15, 22: 10,
    }


def test_parse_timevol_drops_garbage() -> None:
    assert parse_timevol("22:3, abc, 25:5, 8:101, 9:20, x:y, :,") == {22: 3, 9: 20}
    assert parse_timevol("") == {}
    assert parse_timevol(None) == {}
    assert parse_timevol("22 : 3 , 08 : 5 ") == {22: 3, 8: 5}, "пробелы tolerated"
    assert parse_timevol("8:5,22:3,8:7") == {8: 7, 22: 3}, "дубликат часа: последнее"


def test_timevol_string_sorted_by_hour() -> None:
    assert timevol_string({22: 3, 8: 5}) == "8:5,22:3"
    assert timevol_string({}) == ""


# --- expected_volume (ступенчатые пресеты по часам) ---------------------------


def _at(h: int, m: int = 0) -> datetime:
    return datetime(2026, 12, 14, h, m)


def test_expected_volume_night_morning_evening() -> None:
    sched = parse_timevol("22:3,08:5")
    assert expected_volume(sched, _at(23, 30)) == 3, "после 22 — ночной пресет"
    assert expected_volume(sched, _at(22, 0)) == 3, "ровно в 22:00 уже ночной"
    assert expected_volume(sched, _at(21, 59)) == 5, "до 22 — утренний пресет"
    assert expected_volume(sched, _at(10, 0)) == 5
    assert expected_volume(sched, _at(3, 0)) == 3, "до 08 — последняя граница вчера"
    assert expected_volume(sched, _at(8, 0)) == 5, "ровно в 08:00 — утренний"


def test_expected_volume_sa_client_default_semantics() -> None:
    sched = parse_timevol("0:10,7:15,9:20,20:15,22:10")
    assert expected_volume(sched, _at(1, 0)) == 10
    assert expected_volume(sched, _at(8, 0)) == 15
    assert expected_volume(sched, _at(12, 0)) == 20
    assert expected_volume(sched, _at(21, 0)) == 15
    assert expected_volume(sched, _at(23, 59)) == 10


def test_expected_volume_empty_none() -> None:
    assert expected_volume({}, _at(12, 0)) is None


# --- реальный провайдер: персист timevol_<pid> + тумблер -----------------------


def _provider(players: list[_FakePlayer]) -> YandexBridgeProvider:
    return YandexBridgeProvider(_FakeMass(players), None, _ProviderConfig(), set())


def test_provider_timevol_persist_and_canonical() -> None:
    prov = _provider([_FakePlayer("ap1", "HomePod2"), _FakePlayer("ap2", "JBL")])
    default = config_mod.TIMEVOL_DEFAULT
    assert default == "0:10,7:15,9:20,20:15,22:5", "дефолт = поле по умолчанию sa_client"
    norm = asyncio.run(prov.set_player_timevol("ap1", "22:3,08:5"))
    assert norm == "8:5,22:3", "канонизация: сортировка по часу"
    assert prov.mass.config.store["timevol_ap1"] == "8:5,22:3"
    assert prov.player_timevol_raw() == {"ap1": "8:5,22:3", "ap2": default}, (
        "плеер без ключа получает дефолт sa_client"
    )
    # пустое значение = вернуть дефолт (расписания «нет» не бывает, как в sa)
    asyncio.run(prov.set_player_timevol("ap1", ""))
    assert prov.player_timevol_raw() == {"ap1": default, "ap2": default}
    # битая строка тоже откатывает к дефолту
    asyncio.run(prov.set_player_timevol("ap1", "мусор"))
    assert prov.player_timevol_raw() == {"ap1": default, "ap2": default}


def test_provider_timevol_global_toggle() -> None:
    prov = _provider([_FakePlayer("ap1", "HomePod2")])
    assert prov.timevol_enabled() is False, "дефолт — ВЫКЛ (opt-in)"
    assert asyncio.run(prov.set_timevol_enabled(True)) is True
    assert prov.timevol_enabled() is True
    assert prov.mass.config.store["timevol_on"] == "true"
    asyncio.run(prov.set_timevol_enabled(False))
    assert prov.timevol_enabled() is False
    assert prov.mass.config.store["timevol_on"] == "false"


def test_provider_timevol_web_player_skipped() -> None:
    web_player = _FakePlayer("web_x", "Browser")
    web_player.is_web_player = True
    prov = _provider([web_player, _FakePlayer("ap1", "HomePod2")])
    prov.mass.config.store["timevol_web_x"] = "22:3"
    assert prov.player_timevol_raw() == {"ap1": config_mod.TIMEVOL_DEFAULT}, (
        "web-плеер не цель фичи; обычный — дефолт"
    )


# --- apply_for_player: пресет ТОЛЬКО при включении плеера (wake sa_client) -----


def test_apply_on_play_sets_preset() -> None:
    """Включение плеера с расписанием и включённым тумблером → громкость = пресет."""
    timevol_mod._LAST_PLAY.clear()  # гигиена: note из предыдущих тестов
    target = expected_volume(parse_timevol("22:3,08:5"))
    prov = _provider([_FakePlayer("ap1", "HomePod2", volume=target + 7)])
    prov.mass.config.store["timevol_ap1"] = "22:3,08:5"
    prov.mass.config.store["timevol_on"] = "true"
    ctx = _FakeCtx(prov, prov.mass.players.all_players())

    calls: list[tuple[str, int]] = []

    async def _fake_volume_set(mass, player_id, level):
        calls.append((player_id, level))
        mass.players.get_player(player_id).volume_level = level
        return True

    import ma_api  # standalone-модуль, уже загружен харнесом

    ma_api.volume_set = _fake_volume_set
    assert asyncio.run(timevol_mod.apply_for_player(ctx, "ap1")) is True
    assert calls == [("ap1", target)], "громкость = пресет текущего часа"
    assert prov.mass.players.get_player("ap1").volume_level == target
    assert "ap1" in timevol_mod._LAST_PLAY, "успешное включение = активность записана"


def test_apply_on_play_skips_when_disabled() -> None:
    """Тумблер ВЫКЛ = фича заблокирована глобально — громкость не трогается."""
    timevol_mod._LAST_PLAY.clear()
    prov = _provider([_FakePlayer("ap1", "HomePod2", volume=10)])
    prov.mass.config.store["timevol_ap1"] = "22:3,08:5"
    prov.mass.config.store["timevol_on"] = "false"
    ctx = _FakeCtx(prov, prov.mass.players.all_players())

    calls: list[tuple[str, int]] = []

    async def _fake_volume_set(mass, player_id, level):
        calls.append((player_id, level))
        return True

    import ma_api

    ma_api.volume_set = _fake_volume_set
    assert asyncio.run(timevol_mod.apply_for_player(ctx, "ap1")) is False
    assert calls == [], "при выключенном тумблере громкость не меняется"


def test_apply_on_play_skips_when_played_recently() -> None:
    """Плеер играл ≤5 мин назад (checkLastPlayTimeExpired sa_client: NOT expired)
    → включается на текущей громкости, пресет не применяется."""
    timevol_mod._LAST_PLAY.clear()
    prov = _provider([_FakePlayer("ap1", "HomePod2", volume=10)])
    prov.mass.config.store["timevol_ap1"] = "22:3,08:5"
    prov.mass.config.store["timevol_on"] = "true"
    ctx = _FakeCtx(prov, prov.mass.players.all_players())

    calls: list[tuple[str, int]] = []

    async def _fake_volume_set(mass, player_id, level):
        calls.append((player_id, level))
        return True

    import ma_api

    ma_api.volume_set = _fake_volume_set
    timevol_mod.note_playing("ap1")  # играл только что
    assert timevol_mod.played_recently("ap1") is True
    assert asyncio.run(timevol_mod.apply_for_player(ctx, "ap1")) is False, (
        "играл ≤5 мин назад — включается на текущей громкости"
    )
    assert calls == [] and prov.mass.players.get_player("ap1").volume_level == 10


def test_apply_repeats_after_recent_window_manually_expired() -> None:
    """После успешного применения активность записана: пока она «свежая»,
    повторное включение не меняет громкость (имитация: ручная смена громкости
    сразу после включения сохраняется при переподключении в течение 5 мин)."""
    timevol_mod._LAST_PLAY.clear()
    target = expected_volume(parse_timevol("22:3,08:5"))
    prov = _provider([_FakePlayer("ap1", "HomePod2", volume=target + 7)])
    prov.mass.config.store["timevol_ap1"] = "22:3,08:5"
    prov.mass.config.store["timevol_on"] = "true"
    ctx = _FakeCtx(prov, prov.mass.players.all_players())

    calls: list[tuple[str, int]] = []

    async def _fake_volume_set(mass, player_id, level):
        calls.append((player_id, level))
        mass.players.get_player(player_id).volume_level = level
        return True

    import ma_api

    ma_api.volume_set = _fake_volume_set
    assert asyncio.run(timevol_mod.apply_for_player(ctx, "ap1")) is True
    # пользователь вручную сделал громче (не через мост) и переподключился
    prov.mass.players.get_player("ap1").volume_level = target + 5
    assert asyncio.run(timevol_mod.apply_for_player(ctx, "ap1")) is False, (
        "играл только что — ручная громкость сохраняется"
    )
    assert prov.mass.players.get_player("ap1").volume_level == target + 5
    # «прошло больше 5 минут» — вручную протухаем метку и пресет применяется
    timevol_mod._LAST_PLAY["ap1"] -= timevol_mod.RECENT_PLAY_WINDOW_S + 1
    assert asyncio.run(timevol_mod.apply_for_player(ctx, "ap1")) is True
    assert calls == [("ap1", target), ("ap1", target)]


def test_apply_default_schedule_for_player_without_key() -> None:
    """Плеер без явного ключа получает дефолт sa_client: включение ставит
    пресет дефолтного расписания (как поле по умолчанию Player.schedule)."""
    timevol_mod._LAST_PLAY.clear()
    default_target = expected_volume(parse_timevol(config_mod.TIMEVOL_DEFAULT))
    prov = _provider([_FakePlayer("ap_d", "HomePod2", volume=default_target + 3)])
    prov.mass.config.store["timevol_on"] = "true"
    assert prov.player_timevol_raw() == {"ap_d": config_mod.TIMEVOL_DEFAULT}
    ctx = _FakeCtx(prov, prov.mass.players.all_players())

    calls: list[tuple[str, int]] = []

    async def _fake_volume_set(mass, player_id, level):
        calls.append((player_id, level))
        mass.players.get_player(player_id).volume_level = level
        return True

    import ma_api

    ma_api.volume_set = _fake_volume_set
    assert asyncio.run(timevol_mod.apply_for_player(ctx, "ap_d")) is True
    assert calls == [("ap_d", default_target)], "пресет дефолтного расписания"


def test_apply_on_play_skips_when_equal() -> None:
    """Громкость уже на пресете — без установки."""
    timevol_mod._LAST_PLAY.clear()
    preset = expected_volume(parse_timevol("22:3,08:5"))  # зависит от часа
    prov = _provider([_FakePlayer("ap_eq", "JBL", volume=preset)])
    prov.mass.config.store["timevol_on"] = "true"
    prov.mass.config.store["timevol_ap_eq"] = "22:3,08:5"
    ctx = _FakeCtx(prov, prov.mass.players.all_players())

    calls: list[tuple[str, int]] = []

    async def _fake_volume_set(mass, player_id, level):
        calls.append((player_id, level))
        return True

    import ma_api

    ma_api.volume_set = _fake_volume_set
    assert asyncio.run(timevol_mod.apply_for_player(ctx, "ap_eq")) is False, (
        "громкость уже на пресете — не трогается"
    )
    assert calls == []


def test_apply_on_play_sim_provider_none() -> None:
    """Без провайдера (sim) — тихий no-op."""
    ctx = _FakeCtx(provider=None, players=[_FakePlayer("ap1", "HomePod2")])
    assert asyncio.run(timevol_mod.apply_for_player(ctx, "ap1")) is False


# --- страница General: колонка + глобальный тумблер ----------------------------


def test_root_renders_timevol_column_and_toggle() -> None:
    provider = _FakeProvider(
        by_pid={"ap1": "Душ"},
        timevol_by_pid={"ap1": "8:5,22:3"},
        timevol_on=False,
    )
    ctx = _FakeCtx(provider, [_FakePlayer("ap1", "HomePod2", volume=10)])
    srv = _server(ctx)
    srv._yandex_iot_info = lambda token: asyncio.sleep(0, result=[])
    page = asyncio.run(srv._handle_root(_FakeRequest())).text
    assert "<th>Время-Громкость</th>" in page, "колонка «Время-Громкость»"
    assert "action='/timevol'" in page, "форма сохранения расписания на строке"
    assert "name='timevol'" in page and "placeholder='22:3,08:5'" in page
    assert "value='8:5,22:3'" in page, "текущее расписание в поле"
    assert "action='/timevol_on'" in page, "глобальный тумблер под таблицей"
    assert "Время-Громкость: ВЫКЛ" in page, "состояние тумблера на странице"
    assert ">Включить</button>" in page
    assert "name='enabled' value='true'" in page, "следующий шаг тумблера = вкл"


def test_root_timevol_toggle_on_state() -> None:
    provider = _FakeProvider(by_pid={"ap1": "Душ"}, timevol_on=True)
    ctx = _FakeCtx(provider, [_FakePlayer("ap1", "HomePod2")])
    srv = _server(ctx)
    srv._yandex_iot_info = lambda token: asyncio.sleep(0, result=[])
    page = asyncio.run(srv._handle_root(_FakeRequest())).text
    assert "Время-Громкость: ВКЛ" in page
    assert ">Выключить</button>" in page, "кнопка предлагает выключить"
    assert "name='enabled' value='false'" in page


def test_root_sim_provider_without_timevol_methods() -> None:
    """Старый/стаб-провайдер без timevol-методов — страница не падает."""

    class _NoTimevolProvider(_FakeProvider):
        player_timevol_raw = None  # not callable → страница деградирует на «—»
        timevol_enabled = None

    provider = _NoTimevolProvider(by_pid={"ap1": "Душ"})
    ctx = _FakeCtx(provider, [_FakePlayer("ap1", "HomePod2")])
    page = asyncio.run(_server(ctx)._handle_root(_FakeRequest())).text
    assert "<th>Время-Громкость</th>" in page
    assert "Время-Громкость: ВЫКЛ" in page, "нет методов → тумблер считается выкл"


# --- POST /timevol и /timevol_on ------------------------------------------------


def _post(srv: PhraseServer, handler: str, form: dict[str, str]) -> str:
    try:
        asyncio.run(getattr(srv, handler)(_FakeRequest(form)))
    except web.HTTPFound as found:
        return found.headers["Location"]
    raise AssertionError(f"{handler} должен редиректить (HTTPFound)")


def test_post_timevol_calls_provider() -> None:
    provider = _FakeProvider(by_pid={"ap1": "Душ"})
    srv = _server(_FakeCtx(provider, [_FakePlayer("ap1", "HomePod2")]))
    back = _post(srv, "_handle_player_timevol", {
        "player_id": "ap1", "timevol": "22:3,08:5", "back": "/",
    })
    assert back == "/"
    assert provider.timevol_set_calls == [("ap1", "22:3,08:5")]
    assert provider._timevol_by_pid == {"ap1": "8:5,22:3"}, "канонизовано при сохранении"


def test_post_timevol_empty_clears() -> None:
    provider = _FakeProvider(by_pid={"ap1": "Душ"}, timevol_by_pid={"ap1": "8:5,22:3"})
    srv = _server(_FakeCtx(provider, [_FakePlayer("ap1", "HomePod2")]))
    _post(srv, "_handle_player_timevol", {"player_id": "ap1", "timevol": "", "back": "/x"})
    assert provider._timevol_by_pid == {"ap1": config_mod.TIMEVOL_DEFAULT}, (
        "пустое поле = вернуть дефолт sa_client"
    )


def test_post_timevol_on_toggles() -> None:
    provider = _FakeProvider()
    srv = _server(_FakeCtx(provider, []))
    assert _post(srv, "_handle_timevol_on", {"enabled": "true", "back": "/"}) == "/"
    assert provider.timevol_toggle_calls == [True]
    assert provider._timevol_on is True
    _post(srv, "_handle_timevol_on", {"enabled": "false", "back": "/y"})
    assert provider.timevol_toggle_calls == [True, False]


def test_post_timevol_sim_provider_none() -> None:
    """Без провайдера (sim) — просто редирект, без падений."""
    srv = _server(_FakeCtx(provider=None, players=[]))
    assert _post(srv, "_handle_timevol_on", {"enabled": "true"}) == "/"
    assert _post(srv, "_handle_timevol_on", {"enabled": "x", "back": "http://evil"}) == "/", (
        "внешний back подменяется на /"
    )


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



