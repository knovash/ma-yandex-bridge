"""Тесты цифровых каналов УДЯ 1..9 → Избранное радио MA (Discover → Favorite Radio station).

ma_api.play_radio_channel: N-е radio из library_items(favorite=True) → play_media(uri).
context.do_command("channel"): absolute → радио, relative ±1 → next/prev трека.
Запуск: python3 tests/test_channel_radio.py  (или pytest)

ma_api/context грузятся по файлу (вне MA-окружения), приём scripts/local_run.py.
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
        self.played: list[tuple[str, str]] = []

    async def play_media(self, queue_id: str, media, option=None) -> None:
        self.played.append((queue_id, str(media)))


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


def test_do_command_relative_channel_keeps_next_prev() -> None:
    mass, _ = _mass_with_favorites(9)
    ctx = MassBridgeContext(_FakeProvider(mass))
    assert asyncio.run(ctx.do_command("Душ", "channel", 1, True)) is True
    assert asyncio.run(ctx.do_command("Душ", "channel", -1, True)) is True
    assert mass.players.next_calls == ["p1"]
    assert mass.players.prev_calls == ["p1"]
    assert mass.player_queues.played == []  # радио не задевается


if __name__ == "__main__":
    test_channel_plays_nth_favorite()
    test_channel_clamps_to_available_favorites()
    test_channel_out_of_range_and_empty_favorites()
    test_channel_beyond_nine_plays_nth_favorite()
    test_radio_favorites_server_mode()
    test_channel_order_by_passthrough()
    test_config_radio_order_key()
    test_do_command_absolute_channel_routes_to_radio()
    test_do_command_relative_channel_keeps_next_prev()
    test_do_command_channel_uses_provider_radio_order()
    print("OK: каналы УДЯ 1..9 → Избранное радио MA (клиент и сервер); relative ±1 → next/prev трека; порядок — настройка")
