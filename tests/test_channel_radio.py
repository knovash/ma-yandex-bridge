"""Тесты цифровых каналов УДЯ 1..9 → Избранное радио MA (Discover → Favorite Radio station).

ma_api.play_radio_channel: N-е radio из library_items(favorite=True) → play_media(uri).
context.do_command("channel"): absolute → запись источника, relative ±1 → листание
источника (последний канал комнаты ± 1, кламп 1..размер, память per комнату).
Запуск: python3 tests/test_channel_radio.py  (или pytest)

ma_api/context грузятся по файлу (вне MA-окружения), приём scripts/local_run.py.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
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

play_radio_channel = ma_api.play_radio_channel
MassBridgeContext = context.MassBridgeContext


class _FakeRadio:
    def __init__(self, name: str, uri: str) -> None:
        self.name = name
        self.uri = uri


class _FakePlayer:
    def __init__(self, pid: str, available: bool = True) -> None:
        self.player_id = pid
        self.available = available
        self.name = "Fake"


class _FakePlayers:
    def __init__(self, players: dict[str, _FakePlayer]) -> None:
        self._players = players
        self.next_calls: list[str] = []
        self.prev_calls: list[str] = []

    def get_player(self, pid: str):
        return self._players.get(pid)

    async def cmd_next_track(self, pid: str) -> None:
        self.next_calls.append(pid)

    async def cmd_previous_track(self, pid: str) -> None:
        self.prev_calls.append(pid)


class _FakeRadios:
    def __init__(self, favorites: list[_FakeRadio]) -> None:
        self._favorites = favorites
        self.last_order_by: str | None = None  # для проверки прокидывания порядка

    async def library_items(self, favorite=None, **kwargs):
        assert favorite is True, "радио-избранное должно запрашиваться с favorite=True"
        self.last_order_by = kwargs.get("order_by")
        return list(self._favorites)


class _FakeQueues:
    def __init__(self) -> None:
        self.cleared: list[str] = []
        self.played: list[tuple[str, str]] = []
        self.current: dict[str, object] = {}  # queue_id → current_item (якорь по факту)

    def get_active_queue(self, queue_id: str):
        cur = self.current.get(queue_id)
        if cur is None:
            return None
        return types.SimpleNamespace(current_item=cur)

    async def play_media(self, queue_id: str, media, option=None) -> None:
        self.played.append((queue_id, str(media)))

    def clear(self, queue_id: str, skip_stop: bool = False) -> None:
        self.cleared.append(queue_id)

class _FakeMusic:
    def __init__(self, radios: _FakeRadios) -> None:
        self.radios = radios


class _FakeMass:
    def __init__(self, players: dict[str, _FakePlayer], favorites: list[_FakeRadio]) -> None:
        self.players = _FakePlayers(players)
        self.music = _FakeMusic(_FakeRadios(favorites))
        self.player_queues = _FakeQueues()


class _FakeProvider:
    def __init__(self, mass) -> None:
        self.id_gen_uid = "409821939"
        self.mass = mass

    def _collect_rooms(self):
        return {"Душ": "p1"}


def _mass_with_favorites(n: int):
    favorites = [_FakeRadio(f"Radio {i + 1}", f"radio://fav/{i + 1}") for i in range(n)]
    mass = _FakeMass({"p1": _FakePlayer("p1")}, favorites)
    return mass, favorites


def test_channel_plays_nth_favorite() -> None:
    mass, favorites = _mass_with_favorites(9)
    assert asyncio.run(play_radio_channel(mass, "p1", 1)) is True
    assert asyncio.run(play_radio_channel(mass, "p1", 5)) is True
    assert mass.player_queues.played == [
        ("p1", favorites[0].uri),
        ("p1", favorites[4].uri),
    ]


def test_channel_clamps_to_available_favorites() -> None:
    mass, favorites = _mass_with_favorites(5)
    assert asyncio.run(play_radio_channel(mass, "p1", 7)) is True
    assert asyncio.run(play_radio_channel(mass, "p1", 99)) is True
    assert mass.player_queues.played == [
        ("p1", favorites[4].uri),
        ("p1", favorites[4].uri),
    ]


def test_channel_out_of_range_and_empty_favorites() -> None:
    mass, _ = _mass_with_favorites(9)
    assert asyncio.run(play_radio_channel(mass, "p1", 0)) is False
    assert asyncio.run(play_radio_channel(mass, "p1", -3)) is False
    empty, _ = _mass_with_favorites(0)
    assert asyncio.run(play_radio_channel(empty, "p1", 1)) is False
    assert empty.player_queues.played == []


def test_channel_beyond_nine_plays_nth_favorite() -> None:
    mass, favorites = _mass_with_favorites(12)
    assert asyncio.run(play_radio_channel(mass, "p1", 12)) is True
    assert mass.player_queues.played == [("p1", favorites[11].uri)]


def _install_models_stub() -> None:
    """Заглушка music_assistant_models.enums (в тестовом окружении пакет не установлен)."""
    import types

    enums = types.ModuleType("music_assistant_models.enums")

    class _MediaType:
        RADIO = "radio"

    enums.MediaType = _MediaType
    models = types.ModuleType("music_assistant_models")
    models.enums = enums
    sys.modules.setdefault("music_assistant_models", models)
    sys.modules.setdefault("music_assistant_models.enums", enums)


class _FakeServerMusic:
    """Серверный MusicController: атрибута .radios НЕТ, есть get_controller(MediaType.RADIO)."""

    def __init__(self, radios: _FakeRadios) -> None:
        self._radios = radios

    def get_controller(self, media_type):
        return self._radios


def test_radio_favorites_server_mode() -> None:
    """Интегрированный режим: масс без .music.radios → get_controller(MediaType.RADIO)."""
    _install_models_stub()
    favorites = [_FakeRadio("Radio server", "radio://srv/1")]
    mass = _FakeMass({"p1": _FakePlayer("p1")}, [])
    mass.music = _FakeServerMusic(_FakeRadios(favorites))
    assert asyncio.run(play_radio_channel(mass, "p1", 1)) is True
    assert mass.player_queues.played == [("p1", "radio://srv/1")]


def test_channel_order_by_passthrough() -> None:
    """play_radio_channel прокидывает order_by в library_items (сортировка MA)."""
    mass, _ = _mass_with_favorites(9)
    assert asyncio.run(play_radio_channel(mass, "p1", 1)) is True
    assert mass.music.radios.last_order_by == "sort_name"  # значение по умолчанию
    mass2, _ = _mass_with_favorites(9)
    assert (
        asyncio.run(
            play_radio_channel(mass2, "p1", 1, order_by="timestamp_added_desc")
        )
        is True
    )
    assert mass2.music.radios.last_order_by == "timestamp_added_desc"


def test_config_radio_order_key() -> None:
    """config.radio_order_key: настройка → ключ SORT_KEYS сервера MA."""
    config = _load("config")
    assert config.radio_order_key(None) == "sort_name"
    assert config.radio_order_key("") == "sort_name"
    assert config.radio_order_key("name") == "sort_name"
    assert config.radio_order_key("added_desc") == "timestamp_added_desc"
    assert config.radio_order_key("  added_desc ") == "timestamp_added_desc"
    assert config.radio_order_key("мусор") == "sort_name"  # неизвестное → дефолт


class _FakeProviderWithOrder(_FakeProvider):
    """Провайдер с настройкой порядка каналов (как после чтения конфига)."""

    def __init__(self, mass, radio_order: str) -> None:
        super().__init__(mass)
        self.radio_order = radio_order


def test_do_command_channel_uses_provider_radio_order() -> None:
    """do_command(channel, absolute) берёт порядок из provider.radio_order."""
    mass, _ = _mass_with_favorites(9)
    ctx = MassBridgeContext(_FakeProviderWithOrder(mass, "added_desc"))
    assert asyncio.run(ctx.do_command("Душ", "channel", 1, False)) is True
    assert mass.music.radios.last_order_by == "timestamp_added_desc"
    # провайдер без атрибута (старый код/тесты) → алфавит по умолчанию
    mass2, _ = _mass_with_favorites(9)
    ctx2 = MassBridgeContext(_FakeProvider(mass2))
    assert asyncio.run(ctx2.do_command("Душ", "channel", 1, False)) is True
    assert mass2.music.radios.last_order_by == "sort_name"


def test_do_command_absolute_channel_routes_to_radio() -> None:
    mass, favorites = _mass_with_favorites(9)
    ctx = MassBridgeContext(_FakeProvider(mass))
    assert asyncio.run(ctx.do_command("Душ", "channel", 2, False)) is True
    assert mass.player_queues.played == [("p1", favorites[1].uri)]
    assert mass.players.next_calls == [] and mass.players.prev_calls == []


def test_do_command_relative_channel_steps_source() -> None:
    """relative ±1 листает источник: последний канал комнаты ± 1 (кламп 1..N)."""
    mass, favorites = _mass_with_favorites(3)
    ctx = MassBridgeContext(_FakeProvider(mass))
    # «вперёд» до любого канала → канал 1
    assert asyncio.run(ctx.do_command("Душ", "channel", 1, True)) is True
    assert mass.player_queues.played == [("p1", favorites[0].uri)]
    assert ctx.current_channel("Душ") == 1
    # вперёд → 2, назад → 1
    assert asyncio.run(ctx.do_command("Душ", "channel", 1, True)) is True
    assert mass.player_queues.played[-1] == ("p1", favorites[1].uri)
    assert ctx.current_channel("Душ") == 2
    assert asyncio.run(ctx.do_command("Душ", "channel", -1, True)) is True
    assert mass.player_queues.played[-1] == ("p1", favorites[0].uri)
    assert ctx.current_channel("Душ") == 1
    # вниз от первого — кламп: остаёмся на канале 1
    assert asyncio.run(ctx.do_command("Душ", "channel", -1, True)) is True
    assert ctx.current_channel("Душ") == 1
    # вверх до конца списка и дальше — кламп на последнюю запись
    assert asyncio.run(ctx.do_command("Душ", "channel", 5, False)) is True
    assert asyncio.run(ctx.do_command("Душ", "channel", 1, True)) is True
    assert asyncio.run(ctx.do_command("Душ", "channel", 1, True)) is True
    assert ctx.current_channel("Душ") == 3
    assert mass.player_queues.played[-1] == ("p1", favorites[2].uri)
    # очередь (next/prev треков) листанием каналов не задевается
    assert mass.players.next_calls == [] and mass.players.prev_calls == []


def test_do_command_absolute_updates_channel_memory() -> None:
    """Абсолютный «канал N» запоминается per комнату (для /query и ±1)."""
    mass, favorites = _mass_with_favorites(9)
    ctx = MassBridgeContext(_FakeProvider(mass))
    assert asyncio.run(ctx.do_command("Душ", "channel", 2, False)) is True
    assert ctx.current_channel("Душ") == 2
    assert asyncio.run(ctx.do_command("Душ", "channel", 5, False)) is True
    assert ctx.current_channel("Душ") == 5
    assert mass.player_queues.played[-1] == ("p1", favorites[4].uri)


def test_do_command_relative_channel_per_room_memory() -> None:
    """Память канала per комнату: листание в одной не двигает другую."""
    mass, favorites = _mass_with_favorites(9)
    provider = _FakeProvider(mass)
    provider._collect_rooms = lambda: {"Душ": "p1", "Улица": "p2"}  # type: ignore[method-assign]
    mass.players._players["p2"] = _FakePlayer("p2")
    ctx = MassBridgeContext(provider)
    assert asyncio.run(ctx.do_command("Улица", "channel", 3, False)) is True
    assert asyncio.run(ctx.do_command("Улица", "channel", 1, True)) is True
    assert ctx.current_channel("Улица") == 4
    assert ctx.current_channel("Душ") == 1  # «Душ» не задета
    assert mass.player_queues.played[-1] == ("p2", favorites[3].uri)


def test_do_command_relative_empty_source_fails() -> None:
    """Пустой источник каналов: relative ±1 → False, без падений."""
    mass, _ = _mass_with_favorites(0)
    ctx = MassBridgeContext(_FakeProvider(mass))
    assert asyncio.run(ctx.do_command("Душ", "channel", 1, True)) is False


def test_do_command_relative_anchor_from_playback() -> None:
    """ЯКОРЬ ПО ФАКТУ (бэклог 17.12): якоря нет (рестарт MA) — база берётся
    с того, что играет: играет №5 → «вперёд» = №6, «назад» = №4."""
    mass, favorites = _mass_with_favorites(9)
    ctx = MassBridgeContext(_FakeProvider(mass))
    mass.player_queues.current["p1"] = _FakeRadio("Radio 5", "radio://fav/5")
    assert asyncio.run(ctx.do_command("Душ", "channel", 1, True)) is True
    assert mass.player_queues.played[-1] == ("p1", favorites[5].uri)
    assert ctx.current_channel("Душ") == 6
    assert asyncio.run(ctx.do_command("Душ", "channel", -1, True)) is True
    assert mass.player_queues.played[-1] == ("p1", favorites[4].uri)
    assert ctx.current_channel("Душ") == 5


def test_do_command_relative_anchor_overrides_memory() -> None:
    """ЯКОРЬ ПО ФАКТУ: ручное включение (MA UI) переопределяет сохранённый
    канал — memory 1, играет №4 → «вперёд» = №5 (а не №2)."""
    mass, favorites = _mass_with_favorites(9)
    ctx = MassBridgeContext(_FakeProvider(mass))
    assert asyncio.run(ctx.do_command("Душ", "channel", 1, False)) is True
    assert ctx.current_channel("Душ") == 1
    mass.player_queues.current["p1"] = _FakeRadio("Radio 4", "radio://fav/4")
    assert asyncio.run(ctx.do_command("Душ", "channel", 1, True)) is True
    assert mass.player_queues.played[-1] == ("p1", favorites[4].uri)
    assert ctx.current_channel("Душ") == 5


def test_do_command_relative_anchor_not_in_list_uses_memory() -> None:
    """Играющее не из источника каналов (не найдено) — берём сохранённый
    якорь; без якоря «вперёд» = канал 1."""
    mass, favorites = _mass_with_favorites(9)
    ctx = MassBridgeContext(_FakeProvider(mass))
    mass.player_queues.current["p1"] = _FakeRadio("Просто музыка", "spotify://track/1")
    assert asyncio.run(ctx.do_command("Душ", "channel", 1, True)) is True
    assert mass.player_queues.played[-1] == ("p1", favorites[0].uri)
    # якорь от ручного канала сохраняется, если играющее не совпало
    assert asyncio.run(ctx.do_command("Душ", "channel", 3, False)) is True
    mass.player_queues.current["p1"] = _FakeRadio("Просто музыка", "spotify://track/2")
    assert asyncio.run(ctx.do_command("Душ", "channel", 1, True)) is True
    assert mass.player_queues.played[-1] == ("p1", favorites[3].uri)


def test_do_command_relative_anchor_name_fallback() -> None:
    """Фолбэк якоря: uri пустой/иной — матч по точному имени записи."""
    mass, favorites = _mass_with_favorites(9)
    ctx = MassBridgeContext(_FakeProvider(mass))
    mass.player_queues.current["p1"] = _FakeRadio("Radio 7", "http://stream/?t=now")
    assert asyncio.run(ctx.do_command("Душ", "channel", -1, True)) is True
    assert mass.player_queues.played[-1] == ("p1", favorites[5].uri)
    assert ctx.current_channel("Душ") == 6
    assert mass.player_queues.played == []


# --- источник Shortcuts (закладки пользователя MA, prefs sidebar.shortcuts) ----


class _FakeRole:
    def __init__(self, value: str) -> None:
        self.value = value


class _FakeUser:
    def __init__(self, prefs: dict, role: str = "admin") -> None:
        self.preferences = prefs
        self.role = _FakeRole(role)


class _FakeAuth:
    def __init__(self, users: list[_FakeUser]) -> None:
        self._users = users

    async def list_users(self) -> list[_FakeUser]:
        return list(self._users)


class _ShortcutMusic:
    """music для shortcut-пути: get_item_by_uri (radio_favorites не задевается)."""

    def __init__(self, resolver) -> None:
        self._resolver = resolver
        self.resolved: list[str] = []  # все URI, пришедшие на разрешение

    async def get_item_by_uri(self, uri: str):
        self.resolved.append(uri)
        item = self._resolver(uri)
        if item is None:
            raise LookupError(uri)
        return item


def _shortcut_mass(users: list[_FakeUser], resolver) -> _FakeMass:
    mass = _FakeMass({"p1": _FakePlayer("p1")}, [])  # избранного нет — путь другой
    mass.webserver = types.SimpleNamespace(auth=_FakeAuth(users))
    mass.music = _ShortcutMusic(resolver)
    return mass


def test_channel_shortcuts_source_plays_nth_shortcut() -> None:
    """source=shortcuts: канал N = N-я закладка (Home → Shortcuts, порядок как в UI)."""
    uris = [f"library://radio/{n}" for n in (1, 5, 16, 7, 40, 12, 22, 27, 39)]
    resolver = lambda uri: _FakeRadio(
        f"Short {uri.rsplit('/', 1)[1]}", f"radio://real/{uri.rsplit('/', 1)[1]}"
    )
    mass = _shortcut_mass([_FakeUser({"sidebar.shortcuts": uris})], resolver)
    assert asyncio.run(play_radio_channel(mass, "p1", 3, source="shortcuts")) is True
    assert mass.player_queues.played == [("p1", "radio://real/16")]
    assert mass.music.resolved == uris, "закладки запрашиваются по порядку prefs"


def test_channel_shortcuts_admin_user_first() -> None:
    """Несколько пользователей: берётся admin с непустым списком (первым)."""
    uris = ["library://radio/1", "library://radio/5"]

    def resolver(uri):
        return _FakeRadio(uri, f"radio://real/{uri.rsplit('/', 1)[1]}")

    mass = _shortcut_mass(
        [
            _FakeUser({}, role="service"),  # пусто — пропускается
            _FakeUser({}, role="user"),  # пусто — пропускается
            _FakeUser({"sidebar.shortcuts": uris}, role="admin"),
        ],
        resolver,
    )
    assert asyncio.run(play_radio_channel(mass, "p1", 2, source="shortcuts")) is True
    assert mass.player_queues.played == [("p1", "radio://real/5")]


def test_channel_shortcuts_hole_keeps_numbering() -> None:
    """Неразрешившаяся закладка = дыра: номера остальных каналов не сдвигаются."""
    uris = ["library://radio/1", "library://radio/5", "library://radio/16"]
    resolver = lambda uri: (
        None if uri.endswith("/5") else _FakeRadio(uri, uri)
    )
    mass = _shortcut_mass([_FakeUser({"sidebar.shortcuts": uris})], resolver)
    assert asyncio.run(play_radio_channel(mass, "p1", 2, source="shortcuts")) is False
    assert asyncio.run(play_radio_channel(mass, "p1", 3, source="shortcuts")) is True
    assert mass.player_queues.played == [("p1", "library://radio/16")]


def test_channel_shortcuts_missing_prefs_fails_clean() -> None:
    """Ни у одного пользователя нет sidebar.shortcuts → False, без падений."""
    mass = _shortcut_mass([_FakeUser({"sidebar.menu": {}})], lambda uri: None)
    assert asyncio.run(play_radio_channel(mass, "p1", 1, source="shortcuts")) is False
    assert mass.player_queues.played == []


def test_config_channel_source() -> None:
    """config.channel_source: настройка → favorite_radios|shortcuts (неизвестное → дефолт)."""
    config = _load("config")
    assert config.channel_source(None) == "favorite_radios"
    assert config.channel_source("") == "favorite_radios"
    assert config.channel_source("shortcuts") == "shortcuts"
    assert config.channel_source(" favorite_radios ") == "favorite_radios"
    assert config.channel_source("мусор") == "favorite_radios"
    assert set(config.CHANNEL_SOURCES) == {"favorite_radios", "shortcuts"}


class _FakeProviderWithSource(_FakeProvider):
    """Провайдер с выбором источника каналов (как после чтения конфига)."""

    def __init__(self, mass, channel_source: str) -> None:
        super().__init__(mass)
        self.channel_source = channel_source


def test_do_command_channel_uses_provider_source() -> None:
    """do_command(channel, absolute) берёт источник из provider.channel_source."""
    uris = ["library://radio/1", "library://radio/5"]

    def resolver(uri):
        return _FakeRadio(uri, f"radio://real/{uri.rsplit('/', 1)[1]}")

    mass = _shortcut_mass([_FakeUser({"sidebar.shortcuts": uris})], resolver)
    ctx = MassBridgeContext(_FakeProviderWithSource(mass, "shortcuts"))
    assert asyncio.run(ctx.do_command("Душ", "channel", 2, False)) is True
    assert mass.player_queues.played == [("p1", "radio://real/5")]
    # избранное при этом не запрашивается
    assert getattr(getattr(mass.music, "radios", None), "last_order_by", None) is None


def test_do_command_relative_steps_shortcuts() -> None:
    """±1 листает Shortcuts-источник так же, как избранное радио."""
    uris = ["library://radio/1", "library://radio/5", "library://radio/16"]

    def resolver(uri):
        return _FakeRadio(uri, f"radio://real/{uri.rsplit('/', 1)[1]}")

    mass = _shortcut_mass([_FakeUser({"sidebar.shortcuts": uris})], resolver)
    ctx = MassBridgeContext(_FakeProviderWithSource(mass, "shortcuts"))
    assert asyncio.run(ctx.do_command("Душ", "channel", 1, True)) is True  # → канал 1
    assert mass.player_queues.played == [("p1", "radio://real/1")]
    assert asyncio.run(ctx.do_command("Душ", "channel", 1, True)) is True  # → канал 2
    assert mass.player_queues.played[-1] == ("p1", "radio://real/5")
    assert asyncio.run(ctx.do_command("Душ", "channel", -1, True)) is True  # → канал 1
    assert mass.player_queues.played[-1] == ("p1", "radio://real/1")
    assert ctx.current_channel("Душ") == 1


def test_favorite_name_play_radio_server_mode() -> None:
    """MA 2.x: у MusicController НЕТ .radios → радио-избранное в
    favorite_name_play ищется через get_controller(MediaType.RADIO)
    (кейс владельца 15.12: «избранное deep space» → «не найдено в
    Избранном», т.к. ветка radios падала AttributeError и молча
    пропускалась)."""
    _install_models_stub()
    favorites = [
        _FakeRadio("SomaFM: Groove Salad", "somafm://radio/groovesalad"),
        _FakeRadio("SomaFM: Deep Space One", "somafm://radio/deepspaceone"),
    ]
    mass = _FakeMass({"p1": _FakePlayer("p1")}, [])
    mass.music = _FakeServerMusic(_FakeRadios(favorites))

    async def _flow():
        text = await ma_api.favorite_name_play(mass, "p1", "deep space")
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if pending:
            await asyncio.gather(*pending)  # фоновое включение (ответ уже ушёл)
        return text

    text = asyncio.run(_flow())
    assert text == "SomaFM: Deep Space One"
    assert mass.player_queues.played == [("p1", "somafm://radio/deepspaceone")]


class _FakeShortcutsMusic(_FakeServerMusic):
    """Music с резолвом URI закладок Home→Shortcuts (get_item_by_uri)."""

    def __init__(self, items: dict[str, _FakeRadio]) -> None:
        super().__init__(_FakeRadios([]))  # библиотечное Избранное ПУСТО
        self._items = items

    async def get_item_by_uri(self, uri: str):
        return self._items[uri]


class _FakeFavAuthUser:
    role_value = "admin"
    # 11 закладок: целевая станция ЗА пределами лимита каналов 1..9
    # (кейс владельца 15.12: deep space = #11, не находилась при limit=9)
    preferences = {"sidebar.shortcuts": [f"library://radio/{i}" for i in range(1, 12)]}

    @property
    def role(self):
        return type("R", (), {"value": self.role_value})()


class _FakeFavAuth:
    async def list_users(self):
        return [_FakeFavAuthUser()]


class _FakeFavWebserver:
    auth = _FakeFavAuth()


def test_favorite_name_play_shortcuts_source() -> None:
    """source=shortcuts: «избранное X» ищет в закладках Home→Shortcuts
    (кейс владельца 15.12: deep space заведена в Shortcuts, в библиотечном
    Избранном пусто — без ветки shortcuts ответ был «не найдено»)."""
    _install_models_stub()
    items = {
        **{f"library://radio/{i}": _FakeRadio(f"Filler {i}", f"somafm://radio/filler{i}")
           for i in range(1, 11)},
        "library://radio/11": _FakeRadio("SomaFM: Deep Space One", "somafm://radio/deepspaceone"),
    }
    mass = _FakeMass({"p1": _FakePlayer("p1")}, [])
    mass.music = _FakeShortcutsMusic(items)
    mass.webserver = _FakeFavWebserver()

    async def _flow_sc():
        text = await ma_api.favorite_name_play(mass, "p1", "deep space", source="shortcuts")
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if pending:
            await asyncio.gather(*pending)
        return text

    text = asyncio.run(_flow_sc())
    assert text == "SomaFM: Deep Space One"
    assert mass.player_queues.played == [("p1", "somafm://radio/deepspaceone")]


def test_favorite_name_play_fuzzy_matching() -> None:
    """Матчинг избранного (кейсы владельца 15.12, все 4 промаха): слитное имя
    («vapor waves»→Vaporwaves), дефис («10 33»→SF 10-33), оговорка
    («groovy salad»→Groove Salad, фаззи), кириллица («дабстеп»→Dub Step
    Beyond, транслит+фаззи). Плюс анти-кейс без ложного срабатывания."""
    _install_models_stub()
    items = {
        "library://radio/1": _FakeRadio("SomaFM: Vaporwaves", "somafm://radio/vaporwaves"),
        "library://radio/2": _FakeRadio("SomaFM: SF 10-33", "somafm://radio/sf1033"),
        "library://radio/3": _FakeRadio("SomaFM: Groove Salad", "somafm://radio/groovesalad"),
        "library://radio/4": _FakeRadio("SomaFM: Dub Step Beyond", "somafm://radio/dubstep"),
    }
    for query, expected_name, expected_uri in (
        ("vapor waves", "SomaFM: Vaporwaves", "somafm://radio/vaporwaves"),
        ("10 33", "SomaFM: SF 10-33", "somafm://radio/sf1033"),
        ("groovy salad", "SomaFM: Groove Salad", "somafm://radio/groovesalad"),
        ("дабстеп", "SomaFM: Dub Step Beyond", "somafm://radio/dubstep"),
    ):
        mass = _FakeMass({"p1": _FakePlayer("p1")}, [])
        mass.music = _FakeShortcutsMusic(items)
        mass.webserver = _FakeFavWebserver()

        async def _flow(q=query):
            text = await ma_api.favorite_name_play(mass, "p1", q, source="shortcuts")
            pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            if pending:
                await asyncio.gather(*pending)
            return text

        assert asyncio.run(_flow()) == expected_name, query
        assert mass.player_queues.played == [("p1", expected_uri)], query

    # анти-кейс: нерелевантный запрос — ничего не играет
    mass = _FakeMass({"p1": _FakePlayer("p1")}, [])
    mass.music = _FakeShortcutsMusic(items)
    mass.webserver = _FakeFavWebserver()
    text = asyncio.run(ma_api.favorite_name_play(mass, "p1", "свари суп", source="shortcuts"))
    assert "не найдено" in text
    assert mass.player_queues.played == []


def test_play_media_clears_queue_toggle() -> None:
    """Тогл «Чистить очередь перед включением» (дефолт ВКЛ): play_media
    сначала чистит очередь плеера, потом включает новое; ВЫКЛ — не чистит;
    «включи музыку» (resume через cmd_play) чистки не делает вообще."""
    # ВКЛ (дефолт)
    mass = _FakeMass({"p1": _FakePlayer("p1")}, [])
    assert asyncio.run(ma_api.play_media(mass, "p1", "spotify://x")) is True
    assert mass.player_queues.cleared == ["p1"]
    assert mass.player_queues.played == [("p1", "spotify://x")]
    # ВЫКЛ
    ma_api.CLEAR_QUEUE_ENABLED = False
    try:
        mass = _FakeMass({"p1": _FakePlayer("p1")}, [])
        assert asyncio.run(ma_api.play_media(mass, "p1", "spotify://y")) is True
        assert mass.player_queues.cleared == []
        assert mass.player_queues.played == [("p1", "spotify://y")]
    finally:
        ma_api.CLEAR_QUEUE_ENABLED = True


def test_clear_queue_config_parsing() -> None:
    """RAW-нормализатор тогла: пустое/неизвестное → дефолт ВКЛ."""
    config = _load("config")
    assert config.clear_queue_enabled(None) is True
    assert config.clear_queue_enabled("") is True
    assert config.clear_queue_enabled("on") is True
    assert config.clear_queue_enabled("true") is True
    assert config.clear_queue_enabled("false") is False
    assert config.clear_queue_enabled("0") is False


if __name__ == "__main__":
    test_play_media_clears_queue_toggle()
    test_clear_queue_config_parsing()
    test_favorite_name_play_fuzzy_matching()
    test_favorite_name_play_shortcuts_source()
    test_favorite_name_play_radio_server_mode()
    test_channel_plays_nth_favorite()
    test_channel_clamps_to_available_favorites()
    test_channel_out_of_range_and_empty_favorites()
    test_channel_beyond_nine_plays_nth_favorite()
    test_radio_favorites_server_mode()
    test_channel_order_by_passthrough()
    test_config_radio_order_key()
    test_channel_shortcuts_source_plays_nth_shortcut()
    test_channel_shortcuts_admin_user_first()
    test_channel_shortcuts_hole_keeps_numbering()
    test_channel_shortcuts_missing_prefs_fails_clean()
    test_config_channel_source()
    test_do_command_absolute_channel_routes_to_radio()
    test_do_command_relative_channel_steps_source()
    test_do_command_absolute_updates_channel_memory()
    test_do_command_relative_channel_per_room_memory()
    test_do_command_relative_empty_source_fails()
    test_do_command_channel_uses_provider_radio_order()
    test_do_command_channel_uses_provider_source()
    test_do_command_relative_steps_shortcuts()
    print(
        "OK: каналы УДЯ 1..9 → источник (favorite_radios: порядок-настройка | "
        "shortcuts: закладки Home→Shortcuts как в UI); relative ±1 → листание "
        "источника (память канала per комнату, кламп 1..N)"
    )
