"""Тесты приёмника фраз /cmd (phrases.py) — порт sa_client на python.

phrases.handle_phrase: spotify_*/favorite_name → ma_api (search/top_tracks/favorites),
toggle/next/prev/volume/whats_playing/switch_room → ma_api + transfer_queue,
ma_* команды (порт MaCommands.java). ma_api/context/phrases грузятся по файлу
(вне MA-окружения), приём tests/test_channel_radio.py.
Запуск: python3 tests/test_phrases.py  (или pytest)
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
BRIDGE = BASE / "yandex_bridge"
sys.path.insert(0, str(BRIDGE))  # from config import ... в phrases.py (standalone-режим)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, BRIDGE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # обязателен для fallback-импортов (context→ma_api)
    spec.loader.exec_module(module)
    return module


ma_api = _load("ma_api")
# ретрай пустого поиска (Spotify Rate Limiter) — в тестах без реальной паузы
ma_api._SEARCH_RETRY_PAUSE_S = 0.01
device_ids = _load("device_ids")
context = _load("context")
phrases = _load("phrases")

handle_phrase = phrases.handle_phrase
MassBridgeContext = context.MassBridgeContext


class _State:
    def __init__(self, value: str) -> None:
        self.value = value


class _FakePlayer:
    def __init__(self, pid: str, name: str, playback: str = "idle",
                 available: bool = True, volume: int = 10,
                 synced_to: str | None = None) -> None:
        self.player_id = pid
        self.name = name
        self.available = available
        self.volume_level = volume
        self.playback_state = _State(playback)
        self.synced_to = synced_to


class _FakePlayers:
    def __init__(self, players: list[_FakePlayer]) -> None:
        self._players = {p.player_id: p for p in players}
        self.next_calls: list[str] = []
        self.prev_calls: list[str] = []
        self.play_pause_calls: list[str] = []
        self.pause_calls: list[str] = []
        self.play_calls: list[str] = []
        self.stop_calls: list[str] = []
        self.volume_calls: list[tuple[str, int]] = []
        self.ungroup_calls: list[str] = []
        self.index_calls: list[tuple[str, int]] = []
        self.remove_group_calls: list[str] = []
        self.index_calls: list[tuple[str, int]] = []

    def all_players(self) -> list[_FakePlayer]:
        return list(self._players.values())

    def get_player(self, pid: str):
        return self._players.get(pid)

    async def cmd_next_track(self, pid: str) -> None:
        self.next_calls.append(pid)

    async def cmd_previous_track(self, pid: str) -> None:
        self.prev_calls.append(pid)

    async def cmd_ungroup(self, pid: str) -> None:
        self.ungroup_calls.append(pid)

    async def cmd_play_pause(self, pid: str) -> None:
        self.play_pause_calls.append(pid)

    async def cmd_play(self, pid: str) -> None:
        self.play_calls.append(pid)

    async def cmd_pause(self, pid: str) -> None:
        self.pause_calls.append(pid)

    async def cmd_stop(self, pid: str) -> None:
        self.stop_calls.append(pid)

    async def cmd_volume_set(self, pid: str, level: int) -> None:
        self.volume_calls.append((pid, level))

    async def play_index(self, pid: str, index: int) -> None:
        self.index_calls.append((pid, index))

    async def remove_group_player(self, pid: str) -> None:
        self.remove_group_calls.append(pid)

    async def remove_group_player(self, pid: str) -> None:
        self.remove_group_calls.append(pid)


class _FakeArtist:
    def __init__(self, name: str, uri: str, item_id: str = "a1",
                 provider: str = "spotify", mappings=None) -> None:
        self.name = name
        self.uri = uri
        self.item_id = item_id
        self.provider = provider
        self.provider_mappings = list(mappings or [])


class _FakeMapping:
    def __init__(self, provider_instance: str, available: bool = True) -> None:
        self.provider_instance = provider_instance
        self.available = available


class _FakeProvInst:
    def __init__(self, available: bool = True) -> None:
        self.available = available


class _FakeTrack:
    def __init__(self, name: str, uri: str) -> None:
        self.name = name
        self.uri = uri


class _FakeResults:
    def __init__(self, artists=None, tracks=None, albums=None, playlists=None) -> None:
        self.artists = artists or []
        self.tracks = tracks or []
        self.albums = albums or []
        self.playlists = playlists or []


class _FakeArtists:
    def __init__(self, by_id: dict) -> None:
        self._by_id = by_id

    async def top_tracks(self, item_id: str, provider: str) -> list[_FakeTrack]:
        return self._by_id.get((item_id, provider), [])


class _FakeLibraryCtl:
    """Контроллер favorites (library_items): playlists/radios/tracks/albums."""

    def __init__(self, items: list) -> None:
        self._items = items
        self.calls: list[dict] = []

    async def library_items(self, favorite=None, **kwargs):
        self.calls.append({"favorite": favorite, **kwargs})
        return list(self._items)


class _FakeMusic:
    def __init__(self, search_results: _FakeResults, top_by_id: dict, favorites: dict,
                 disk_results: _FakeResults | None = None) -> None:
        self.search_results = search_results
        self.disk_results = disk_results
        self.artists = _FakeArtists(top_by_id)
        self.playlists = _FakeLibraryCtl(favorites.get("playlists", []))
        self.radios = _FakeLibraryCtl(favorites.get("radios", []))
        self.tracks = _FakeLibraryCtl(favorites.get("tracks", []))
        self.albums = _FakeLibraryCtl(favorites.get("albums", []))

    async def search(self, search_query, media_types=None, limit=None, **kwargs):
        self.last_search_kwargs = kwargs
        # find_media_play: шаг «только на диске» (providers=filesystem_*)
        # может отдавать пусто — для теста фолбэка диск_results отдельный
        if kwargs.get("providers") and self.disk_results is not None:
            return self.disk_results
        return self.search_results


class _FakeQueue:
    def __init__(self, current_item=None, items=None) -> None:
        self.current_item = current_item
        # MA ≥ 2026-12: items — ЧИСЛО элементов очереди (int); старые MA — список
        self.items = items if isinstance(items, int) else list(items or [])


class _FakeQueueItem:
    def __init__(self, name: str, artist: str = "", uri: str = "") -> None:
        self.name = name
        self.artist = artist
        self.uri = uri


class _FakeQueues:
    def __init__(self) -> None:
        self.cleared: list[str] = []
        self.index_calls: list[tuple[str, int]] = []
        self.played: list[tuple[str, object]] = []
        self.transfers: list[tuple[str, str, bool]] = []
        self.queue: _FakeQueue | None = None
        self.by_id: dict[str, _FakeQueue | None] = {}  # per-pid (тесты эха переноса)
        self.repeats: dict[str, str] = {}
        self.shuffles: dict[str, bool] = {}

    async def play_media(self, queue_id: str, media, option=None) -> None:
        self.played.append((queue_id, media))

    async def transfer_queue(self, source: str, target: str, auto_play=None) -> None:
        self.transfers.append((source, target, auto_play))

    async def play_index(self, queue_id: str, index: int, **kwargs) -> None:
        self.index_calls.append((queue_id, index))

    async def set_repeat(self, player_id: str, mode) -> None:
        self.repeats[player_id] = str(mode)

    async def set_shuffle(self, player_id: str, enabled: bool) -> None:
        self.shuffles[player_id] = enabled

    def get_active_queue(self, player_id: str):  # СИНХРОННЫЙ, как в MA
        return self.by_id.get(player_id, self.queue)

    def clear(self, queue_id: str, skip_stop: bool = False) -> None:
        self.cleared.append(queue_id)

class _FakeMass:
    def __init__(self, players: list[_FakePlayer], search_results=None,
                 top_by_id=None, favorites=None, providers=None,
                 disk_results=None) -> None:
        self.players = _FakePlayers(players)
        self.music = _FakeMusic(
            search_results or _FakeResults(), top_by_id or {}, favorites or {},
            disk_results=disk_results,
        )
        self.player_queues = _FakeQueues()
        self.providers_by_id = dict(providers or {})

    def get_provider(self, instance_id: str):
        """Как mass.get_provider (без return_unavailable): нет/недоступен → None."""
        prov = self.providers_by_id.get(instance_id)
        if prov is not None and getattr(prov, "available", True) is False:
            return None
        return prov


class _FakeProvider:
    def __init__(self, mass) -> None:
        self.id_gen_uid = "409821939"
        self.mass = mass

    def _collect_rooms(self):
        return {"Душ": "p1", "Гараж": "p2"}


def _ctx(mass) -> MassBridgeContext:
    return MassBridgeContext(_FakeProvider(mass))


def _search_ctx():
    """Mass: плееры p1(Душ)/p2(Гараж), поиск артист+топ-3 (один трек без uri)."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(artists=[_FakeArtist("Depeche Mode", "spotify://artist/dm")]),
        top_by_id={("a1", "spotify"): [
            _FakeTrack("T1", "spotify://t1"),
            _FakeTrack("bad", ""),
            _FakeTrack("T2", "spotify://t2"),
        ]},
    )
    return mass, _ctx(mass)


def test_spotify_artist_plays_all_top_tracks() -> None:
    mass, ctx = _search_ctx()
    text = asyncio.run(handle_phrase(ctx, {
        "action": "spotify_artist", "room": "Душ", "value": "Depeche Mode",
    }))
    assert text == "Depeche Mode", "короткий ответ: только имя артиста"
    assert mass.player_queues.played == [("p1", ["spotify://t1", "spotify://t2"])]


def test_spotify_artist_fallback_to_artist_uri() -> None:
    mass, ctx = _search_ctx()
    mass.music.artists = _FakeArtists({})  # топ не находится
    text = asyncio.run(handle_phrase(ctx, {
        "action": "spotify_artist", "room": "Душ", "value": "Depeche Mode",
    }))
    assert text == "Depeche Mode", "фолбэк: тоже только имя артиста"
    assert mass.player_queues.played == [("p1", "spotify://artist/dm")]


def test_artist_not_found() -> None:
    mass, ctx = _search_ctx()
    mass.music.search_results = _FakeResults(artists=[])
    text = asyncio.run(handle_phrase(ctx, {
        "action": "spotify_artist", "room": "Душ", "value": "Nobody",
    }))
    assert text == "не нашла артиста «Nobody»", "голосовой формат «не нашла*»"


def test_artist_skips_dead_provider_mapping() -> None:
    """Первый кандидат мёртв (Spotify выкл, available=False) → играет второго живого.

    Фолбэк пункта 1 бэклога: «спотифай X» при выключенном спотифай — артист
    из другого источника (вся библиотека + все провайдеры).
    """
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(artists=[
            _FakeArtist("Old Lib", "library://artist/x", item_id="a0",
                        mappings=[_FakeMapping("spotify--4wy8ABSF", available=False)]),
            _FakeArtist("Depeche Mode", "yandex://artist/dm", item_id="a1",
                        provider="yandex--y",
                        mappings=[_FakeMapping("yandex--y", available=True)]),
        ]),
        top_by_id={("a1", "yandex--y"): [_FakeTrack("T1", "yandex://t1")]},
    )
    mass.providers_by_id = {"yandex--y": _FakeProvInst(True)}
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "spotify_artist", "room": "Душ", "value": "Depeche Mode",
    }))
    assert text == "Depeche Mode"
    assert mass.player_queues.played == [("p1", ["yandex://t1"])]


def test_artist_all_dead_not_found() -> None:
    """Все кандидаты с мёртвыми маппингами → «не нашла артиста», без play_media."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(artists=[
            _FakeArtist("Old Lib", "library://artist/x", item_id="a0",
                        mappings=[_FakeMapping("spotify--4wy8ABSF", available=False)]),
            _FakeArtist("Another", "library://artist/y", item_id="a2",
                        provider="spotify--4wy8ABSF",
                        mappings=[_FakeMapping("spotify--4wy8ABSF", False)]),
        ]),
        top_by_id={("a2", "spotify--4wy8ABSF"): [_FakeTrack("T", "spotify://t")]},
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "spotify_artist", "room": "Душ", "value": "Depeche Mode",
    }))
    assert text == "не нашла артиста «Depeche Mode»"
    assert mass.player_queues.played == []


def test_artist_without_mappings_still_played() -> None:
    """Без provider_mappings играбельность неизвестна — пробуем, как раньше."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(
            artists=[_FakeArtist("Depeche Mode", "spotify://artist/dm")]
        ),
        top_by_id={("a1", "spotify"): [_FakeTrack("T1", "spotify://t1")]},
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "spotify_artist", "room": "Душ", "value": "Depeche Mode",
    }))
    assert text == "Depeche Mode"
    assert mass.player_queues.played == [("p1", ["spotify://t1"])]


def test_find_artist_alias() -> None:
    """«найди X» (find_artist) — единый поиск Excel «(найди | файл | диск)»:
    шаг 1 — ТОЛЬКО диски (providers filesystem_*), bare = исполнитель,
    играет ПЕРВЫЙ результат (uri артиста → MA играет артиста)."""
    mass, ctx = _search_ctx()
    text = asyncio.run(handle_phrase(ctx, {
        "action": "find_artist", "room": "Душ", "value": "найди Depeche Mode",
    }))
    assert text == "Depeche Mode"
    assert mass.player_queues.played == [("p1", "spotify://artist/dm")]
    providers = (mass.music.last_search_kwargs or {}).get("providers") or []
    assert set(providers) == {"filesystem_local", "filesystem_smb", "filesystem_nfs"}, (
        "шаг 1 find_media_play — поиск только на дисках"
    )


def test_find_artist_all_dead_not_found() -> None:
    """«найди X»: живых артистов нет → «не нашла артиста» (фолбэк пункта 1)."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(artists=[
            _FakeArtist("Old Lib", "library://artist/x", item_id="a0",
                        mappings=[_FakeMapping("spotify--4wy8ABSF", available=False)]),
        ]),
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "find_artist", "room": "Душ", "value": "Depeche Mode",
    }))
    assert text == "не нашла артиста «Depeche Mode»"
    assert mass.player_queues.played == []


def test_find_file_play_restricts_to_filesystem() -> None:
    """«найди файл X» (find_file): поиск треков ТОЛЬКО по файловым доменам
    (providers filesystem_local/smb/nfs), префиксы «найди файл на диске» срезаны.

    Пункт 3 бэклога.
    """
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(
            tracks=[_FakeTrack("demo.mp3", "filesystem_local/track/1")]
        ),
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "find_file",
        "room": "Душ",
        "value": "найди файл на диске demo.mp3",
    }))
    assert text == "demo.mp3"
    assert mass.player_queues.played == [("p1", "filesystem_local/track/1")]
    providers = (mass.music.last_search_kwargs or {}).get("providers") or []
    assert set(providers) == {"filesystem_local", "filesystem_smb", "filesystem_nfs"}, (
        "find_file ищет только на локальных дисках"
    )


def test_find_file_not_found() -> None:
    """«найди файл»: файловых треков нет (диски не подключены) → «не нашла файл»."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(tracks=[]),
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "find_file", "room": "Душ", "value": "demo.mp3",
    }))
    assert text == "не нашла файл «demo.mp3»"
    assert mass.player_queues.played == []


def test_find_media_global_fallback() -> None:
    """«найди файл X»: на дисках пусто → шаг 2 — глобальный поиск по MA."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(
            tracks=[_FakeTrack("Global Mix", "spotify://track/g1")]
        ),
        disk_results=_FakeResults(tracks=[]),
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "find_file", "room": "Душ", "value": "demo mix",
    }))
    assert text == "Global Mix"
    assert mass.player_queues.played == [("p1", "spotify://track/g1")]


def test_find_media_kind_album() -> None:
    """«диск альбом X» — вид разбирается (альбом, не артист)."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер")],
        search_results=_FakeResults(
            albums=[_FakeTrack("Violator", "filesystem_local/album/1")]
        ),
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "find_artist", "room": "Душ",
        "value": "диск альбом depechemode violator",
    }))
    assert text == "Violator"
    assert mass.player_queues.played == [("p1", "filesystem_local/album/1")]


def test_find_media_kind_track() -> None:
    """«найди трек X» — трек, не артист (Excel: вид после триггера)."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер")],
        search_results=_FakeResults(tracks=[_FakeTrack("Лошадка", "fs://t1")]),
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "find_artist", "room": "Душ",
        "value": "найди трек найк борзов лошадка",
    }))
    assert text == "Лошадка"
    assert mass.player_queues.played == [("p1", "fs://t1")]


def test_cmd_repeat_shuffle_toggle() -> None:
    """Тумблеры для станционного скрипта v6: repeat_toggle/shuffle_toggle —
    состояние очереди читает мост (queue_flags), LMS-jstat станции не нужен."""
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер")])
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "repeat_toggle", "room": "Душ"}))
    assert text == "повтор включён"
    assert mass.player_queues.repeats == {"p1": "all"}
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "shuffle_toggle", "room": "Душ"}))
    assert text == "рандом включён"
    assert mass.player_queues.shuffles == {"p1": True}


def test_cmd_repeat_shuffle_set() -> None:
    """Явные set-команды java-контракта (repeat_on/repeat_off/shuffle_on/
    shuffle_off) — их шлют Tasker-виджеты и пульты (кейс владельца 17.12
    07:40-41: «ERROR unknown action: shuffle_on» / «repeat_on»)."""
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер")])
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "shuffle_on", "room": "Душ"}))
    assert text == "рандом включён"
    assert mass.player_queues.shuffles == {"p1": True}
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "shuffle_off", "room": "Душ"}))
    assert text == "рандом выключен"
    assert mass.player_queues.shuffles == {"p1": False}
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "repeat_on", "room": "Душ"}))
    assert text == "повтор включён"
    assert mass.player_queues.repeats == {"p1": "all"}
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "repeat_off", "room": "Душ"}))
    assert text == "повтор выключен"
    assert mass.player_queues.repeats == {"p1": "off"}


def test_spotify_artist_retries_after_empty_search() -> None:
    """Пустой первый поиск при Spotify Rate Limiter (кейс владельца 17.12
    07:42: «включи nine inch nails» → 429 → «не нашла артиста») — мост
    повторяет запрос один раз после паузы; второй поиск с артистом играет."""
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер")])
    full = _FakeResults(artists=[_FakeArtist("Nine Inch Nails", "spotify://nin")])
    calls: list[str] = []

    async def flaky_search(search_query, media_types=None, limit=None, **kwargs):
        calls.append(search_query)
        return full if len(calls) > 1 else _FakeResults()

    mass.music.search = flaky_search
    ma_api._SEARCH_RETRY_PAUSE_S = 0.05
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "spotify_artist", "room": "Душ", "value": "nine inch nails",
    }))
    assert text == "Nine Inch Nails"
    assert calls == ["nine inch nails", "nine inch nails"], "поиск должен повториться один раз"
    assert mass.player_queues.played == [("p1", "spotify://nin")]


def test_unknown_room_includes_players_list() -> None:
    _, ctx = _search_ctx()
    text = asyncio.run(handle_phrase(ctx, {
        "action": "spotify_artist", "room": "Спальня", "value": "X",
    }))
    assert text.startswith("ERROR: комната не найдена или плеер недоступен (room=Спальня)")
    assert "Душ-спикер" in text and "Гараж-спикер" in text


def test_no_action() -> None:
    _, ctx = _search_ctx()
    assert asyncio.run(handle_phrase(ctx, {})) == "BAD REQUEST NO ACTION IN QUERY"


def test_spotify_track_plays_first_result() -> None:
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер")],
        search_results=_FakeResults(tracks=[_FakeTrack("Enjoy The Silence", "spotify://ets")]),
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "spotify_track", "room": "Душ", "value": "Enjoy+The Silence",
    }))
    assert text == "Enjoy The Silence", "трек без артиста в фейке → название"
    assert mass.player_queues.played == [("p1", "spotify://ets")]


def test_favorite_name_finds_radio() -> None:
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер")],
        favorites={"radios": [_FakeTrack("Европа Плюс", "radio://europa")]},
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "favorite_name", "room": "Душ", "value": "европа",
    }))
    assert text == "Европа Плюс", "избранное-радио: только название"
    assert mass.player_queues.played == [("p1", "radio://europa")]
    assert mass.music.radios.calls[0]["favorite"] is True


def test_favorite_name_strips_keyword_value() -> None:
    """«Избранное chillout» одним value (кейс владельца 17.12, станция Лайт:
    срез «избранное » в слушателе станции регистрозависим — value пришёл
    целиком, сервер искал закладку с именем «Избранное chillout»). Сервер
    срезает ключевое слово сам, как для радио/найди/файл."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер")],
        favorites={"radios": [_FakeTrack("1. Chillout", "radio://chillout")]},
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "favorite_name", "room": "Душ", "value": "Избранное chillout",
    }))
    assert text == "1. Chillout"
    assert mass.player_queues.played == [("p1", "radio://chillout")]


def test_favorite_name_strips_keyword_vkluchi_capital() -> None:
    """«Включи Избранное электропоп» — «включи» + «избранное» вместе, обе
    заглавные (кейс владельца 17.12 06:47)."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер")],
        favorites={"radios": [_FakeTrack(">2. Электропоп", "radio://electropop")]},
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "favorite_name", "room": "Душ",
        "value": "Включи Избранное электропоп",
    }))
    assert text == ">2. Электропоп"
    assert mass.player_queues.played == [("p1", "radio://electropop")]


def test_favorite_name_not_found() -> None:
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер")],
        favorites={"radios": [_FakeTrack("Ретро FM", "radio://retro")]},
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "favorite_name", "room": "Душ", "value": "джаз",
    }))
    assert text == "ERROR ma favorites: «джаз» не найдено в Избранном"
    assert mass.player_queues.played == []


def test_search_room_accepts_player_name() -> None:
    """room может быть именем ПЛЕЕРА MA, а не только комнатой УДЯ (кейс
    владельца 17.12: HA-дашборд «Музыка» шлёт название плеера в поле room)."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер")],
        search_results=_FakeResults(artists=[_FakeArtist("Kraftwerk", "spotify://artist/kw")]),
        top_by_id={("a1", "spotify"): [_FakeTrack("Das Model", "spotify://t1")]},
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "spotify_artist", "room": "Душ-спикер", "value": "kraftwerk",
    }))
    assert text == "Kraftwerk", text
    assert mass.player_queues.played == [("p1", ["spotify://t1"])]


def test_whats_playing_room_accepts_player_name() -> None:
    """«что играет» по имени плеера — тот же фолбэк, что и для поиска."""
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер", playback="playing")])
    mass.player_queues.queue = _FakeQueue(_FakeQueueItem("Das Model", "Kraftwerk"))
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "whats_playing", "room": "Душ-спикер",
    }))
    assert "Das Model" in text


def test_toggle_music_stops_when_playing() -> None:
    """toggle_music на играющем = «выключи музыку» (music_off → стоп),
    прямых pause плеера не юзаем (правило владельца 30.12)."""
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер", playback="playing")])
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "toggle_music", "room": "Душ"}))
    assert text == "MA: выключаю"
    assert mass.players.stop_calls == ["p1"], "music_off → стоп"
    assert mass.players.pause_calls == [] and mass.players.play_calls == []


def test_toggle_music_plays_when_paused() -> None:
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер", playback="paused")])
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "toggle_music", "room": "Душ"}))
    assert text == "MA: играем"
    assert mass.players.play_calls == ["p1"]


def test_whats_playing() -> None:
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер", playback="playing")])
    mass.player_queues.queue = _FakeQueue(_FakeQueueItem("Personal Jesus", "Depeche Mode"))
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "whats_playing", "room": "Душ"}))
    assert text == "Сейчас играет Personal Jesus — Depeche Mode, громкость 10"


def test_whats_playing_nothing() -> None:
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер")])
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "title", "room": "Душ"}))
    assert text == "Сейчас Душ-спикер не играет"


def test_switch_source_idle_player_queue_playing() -> None:
    """DLNA/WiiM-кейс владельца (15.12): Radiotechnika/Smart TV реально играют,
    но playback_state=idle — источник находится по состоянию очереди."""
    mass = _FakeMass([
        _FakePlayer("p1", "Душ-спикер"),
        _FakePlayer("p3", "Radiotechnika"),
    ])
    ctx = _ctx(mass)
    ctx.provider._collect_rooms = lambda: {"Душ": "p1", "Веранда": "p3"}
    q = _FakeQueue(_FakeQueueItem("Radio Paradise", uri="file://rp"))
    q.state = "playing"
    mass.player_queues.queue = q
    text = asyncio.run(handle_phrase(ctx, {"action": "switch_here", "room": "Душ"}))
    assert text == "MA: перенёс воспроизведение из «Radiotechnika» в «Душ»"
    assert mass.player_queues.transfers == [("p3", "p1", None)]


def test_switch_source_stuck_idle_with_queue() -> None:
    """Smart TV кейс (15.12): playback idle И queue.state idle (UPnP state
    застрял), но в очереди есть current_item — такой плеер тоже источник;
    после transfer цель ЗАПУСКАЕТСЯ (play), т.к. источник не отчитался playing."""
    mass = _FakeMass([
        _FakePlayer("p1", "Душ-спикер"),
        _FakePlayer("p3", "Smart TV Pro"),
    ])
    ctx = _ctx(mass)
    ctx.provider._collect_rooms = lambda: {"Душ": "p1", "Веранда": "p3"}
    mass.player_queues.queue = _FakeQueue(_FakeQueueItem("Кино", uri="file://kino"))
    text = asyncio.run(handle_phrase(ctx, {"action": "switch_here", "room": "Душ"}))
    assert text == "MA: перенёс воспроизведение из «Smart TV Pro» в «Душ»"
    assert mass.player_queues.transfers == [("p3", "p1", None)]
    assert mass.players.play_calls == ["p1"]


def test_prev_track_always_previous_via_index() -> None:
    """«назад» = ВСЕГДА предыдущий трек (владелец 15.12): даже при elapsed>5с
    (сток делал перезапуск текущего) — play_index(current−1)."""
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер", playback="playing")])
    q = _FakeQueue(_FakeQueueItem("T4", "spotify://t4"))
    q.current_index = 3
    mass.player_queues.queue = q
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "prev", "room": "Душ"}))
    assert text == "ma prev OK"
    assert mass.player_queues.index_calls == [("p1", 2)]
    assert mass.players.prev_calls == []  # фолбэк не потребовался


def test_prev_track_fallback_without_index() -> None:
    """Индекса нет (очередь не отдала current_index) → штатный prev."""
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер")])
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "prev", "room": "Душ"}))
    assert text == "ma prev OK"
    assert mass.players.prev_calls == ["p1"]


def test_whats_playing_queue_state_playing() -> None:
    """«что играет» на DLNA-плеере: playback idle, очередь PLAYING → играет."""
    mass = _FakeMass([_FakePlayer("p1", "Radiotechnika")])
    q = _FakeQueue(_FakeQueueItem("Radio Paradise", uri="file://rp"))
    q.state = "playing"
    mass.player_queues.queue = q
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "whats_playing", "room": "Душ"}))
    assert text == "Сейчас играет Radio Paradise, громкость 10"


def test_whats_playing_paused_queue() -> None:
    """current_item в очереди есть, но плеер на паузе → «на паузе», не «играет»."""
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер", playback="paused")])
    mass.player_queues.queue = _FakeQueue(_FakeQueueItem("The Model", "Kraftwerk"))
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "whats_playing", "room": "Душ"}))
    assert text == "Сейчас Душ-спикер не играет"


def test_ma_next_by_player_name() -> None:
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер")])
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "ma_next", "player": "Душ-спикер"}))
    assert text == "ma next OK (Душ-спикер)"
    assert mass.players.next_calls == ["p1"]


def test_ma_volume_set_and_bounds() -> None:
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер")])
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "ma_volume", "player": "p1", "value": "30",
    }))
    assert text == "ma volume_set 30 OK (Душ-спикер)"
    assert mass.players.volume_calls == [("p1", 30)]
    bad = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "ma_volume", "player": "p1", "value": "150",
    }))
    assert bad.startswith("ERROR ma_volume")


def test_ma_vol_up_dn_step() -> None:
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер", volume=15)])
    up = asyncio.run(handle_phrase(_ctx(mass), {"action": "ma_vol_up", "player": "p1"}))
    dn = asyncio.run(handle_phrase(_ctx(mass), {"action": "ma_vol_dn", "player": "p1"}))
    assert "15→25" in up and "15→5" in dn
    assert mass.players.volume_calls == [("p1", 25), ("p1", 5)]


def test_switch_here_dissolves_ma_group_player() -> None:
    """MA 2.11 group player («HomePod2 + HomePod3» с group_members): цель —
    член группы -> группу разбираем (cmd_ungroup по каждому члену, кроме
    цели), цель продолжает играть свою очередь. Кейс 18.12/19.12."""
    grp = _FakePlayer("grp1", "HomePod2 + HomePod3", playback="playing")
    grp.group_members = ["ph2", "ph3"]
    mass = _FakeMass([
        grp,
        _FakePlayer("ph2", "HomePod2", playback="playing"),
        _FakePlayer("ph3", "HomePod3", playback="playing"),
    ])
    item = _FakeQueueItem("Depeche Mode")
    for qid in ("grp1", "ph2", "ph3"):
        q = _FakeQueue(item)
        q.state = "playing"
        mass.player_queues.by_id[qid] = q
    ctx = _ctx(mass)
    ctx.provider._collect_rooms = lambda: {"Душ": "ph2", "Спальня": "ph3"}
    text = asyncio.run(handle_phrase(ctx, {
        "action": "switch_here", "room": "Спальня",
    }))
    assert "группу разобрал" in text, text
    print("DEBUG text:", text)
    print("DEBUG ungroup_calls:", mass.players.ungroup_calls)
    # 21.12: цель НЕ выгоняем — ungroup статического члена завершает сессию
    # группы (музыка обрывалась). Группа сужается до цели и играет дальше.
    assert sorted(mass.players.ungroup_calls) == ["ph2"], (
        mass.players.ungroup_calls
    )
    assert "вышли: ph2" in text, text


def test_switch_here_dissolves_group_when_target_playing() -> None:
    """«Переключи сюда» при цели, играющей в синхрогруппе: группа разбирается,
    остальные уходят к своим очередям, цель продолжает играть.
    Кейс владельца 19.12: Спальня+Улица вместе — «сюда» на Спальню оставляло
    пару играть вместе."""
    mass = _FakeMass([
        _FakePlayer("p1", "Улица-спикер", playback="playing", synced_to="p2"),
        _FakePlayer("p2", "Спальня-колонка", playback="playing"),
    ])
    item = _FakeQueueItem("LoFi Hip-Hop", uri="library://radio/21")
    for qid in ("p1", "p2"):
        q = _FakeQueue(item)
        q.state = "playing"
        mass.player_queues.by_id[qid] = q
    ctx = _ctx(mass)
    ctx.provider._collect_rooms = lambda: {"Улица": "p1", "Спальня": "p2"}
    text = asyncio.run(handle_phrase(ctx, {
        "action": "switch_here", "room": "Спальня",
    }))
    assert "группу разобрал" in text, text
    assert mass.players.ungroup_calls == ["p1"], mass.players.ungroup_calls


def test_whats_playing_echo_of_transfer() -> None:
    """ЭХО ПЕРЕНОСА (кейс Веранды 18.12): залипшая очередь UPnP-плеера держит
    трек, который РЕАЛЬНО играет другой плеер (тот же label) — запрошенная
    комната должна ответить «не играет, играет <живой плеер>», а живая —
    обычным «Сейчас играет …» (без дубля в «еще играет»)."""
    mass = _FakeMass([
        _FakePlayer("p1", "Гостиная-колонка", playback="playing"),
        _FakePlayer("p2", "Веранда-спикер"),
    ])
    item = _FakeQueueItem("Personal Jesus", "Depeche Mode")
    live = _FakeQueue(item)
    live.state = "playing"
    stale = _FakeQueue(item)
    stale.state = "playing"
    mass.player_queues.queue = live
    mass.player_queues.by_id = {"p1": live, "p2": stale}
    ctx = _ctx(mass)
    ctx.provider._collect_rooms = lambda: {"Гостиная": "p1", "Веранда": "p2"}
    text = asyncio.run(handle_phrase(ctx, {
        "action": "whats_playing", "room": "Веранда",
    }))
    assert "не играет" in text and "Гостиная-колонка" in text, text
    text2 = asyncio.run(handle_phrase(ctx, {
        "action": "whats_playing", "room": "Гостиная",
    }))
    assert text2.startswith("Сейчас играет") and "еще играет" not in text2, text2


def test_whats_playing_follower_reports_leader_queue() -> None:
    """Подписчик синхрогруппы с пустой своей очередью: «что играет» по очереди
    лидера (иначе на подписчике v2 врал «ничего не играет»)."""
    mass = _FakeMass([
        _FakePlayer("p1", "Душ-спикер", playback="playing"),
        _FakePlayer("p2", "Гараж-спикер", playback="playing", synced_to="p1"),
    ])
    mass.player_queues.queue = _FakeQueue(current_item=_FakeQueueItem("Лошадка"))
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "whats_playing", "room": "Гараж"}))
    assert text == "Сейчас играет Лошадка, громкость 10"


def test_switch_room_resolves_player_by_soft_translit() -> None:
    """«переключи музыку на Стрит» -> плеер «Street»: имена ПЛЕЕРОВ матчятся
    с мягким порогом (транслит «стрит»->strit vs street = 0.77 >= 0.75).
    Кейс владельца 19.12: «нет такой комнаты или плеера: стрит»."""
    mass = _FakeMass([
        _FakePlayer("p1", "Душ-спикер", playback="playing"),
        _FakePlayer("p2", "Street"),
    ])
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "switch_room", "room": "Душ", "value": "стрит",
    }))
    assert "перенёс" in text.lower(), text
    assert mass.player_queues.transfers == [("p1", "p2", None)]


def test_switch_room_transfers_playing() -> None:
    mass = _FakeMass([
        _FakePlayer("p1", "Душ-спикер", playback="playing"),
        _FakePlayer("p2", "Гараж-спикер"),
    ])
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "switch_room", "room": "Душ", "value": "Гараж",
    }))
    assert text == "MA: перенёс воспроизведение из «Душ-спикер» в «Гараж»"
    assert mass.player_queues.transfers == [("p1", "p2", None)]


def test_switch_room_no_playing_noop() -> None:
    """Никто не играет → переключать нечего (спецификация 2026-12-14)."""
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")])
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "switch_room", "room": "Душ", "value": "Гараж",
    }))
    assert text == "MA: сейчас ничего не играет — переключать нечего"
    assert mass.player_queues.transfers == []


def test_switch_here_transfers_from_playing_other() -> None:
    """Переключи сюда v3: источник = другой играющий → transfer(auto_play=None)."""
    mass = _FakeMass([
        _FakePlayer("p1", "Душ-спикер"),
        _FakePlayer("p2", "Гараж-спикер", playback="playing"),
    ])
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "switch_here", "room": "Душ",
    }))
    assert text == "MA: перенёс воспроизведение из «Гараж-спикер» в «Душ»"
    assert mass.player_queues.transfers == [("p2", "p1", None)]


def test_switch_here_radio_queue_transfer_no_queueempty() -> None:
    """Радио-кейс v3: transfer_queue c auto_play=None НЕ бросает QueueEmpty
    (регрессия 14.12: «Resume queue requested but queue … is empty»)."""
    mass = _FakeMass([
        _FakePlayer("p1", "Душ-спикер"),
        _FakePlayer("p2", "Гараж-спикер", playback="playing"),
    ])
    mass.player_queues.queue = _FakeQueue(
        current_item=_FakeQueueItem("SomaFM", uri="somafm://radio/deepspace"), items=0,
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "switch_here", "room": "Душ",
    }))
    assert text == "MA: перенёс воспроизведение из «Гараж-спикер» в «Душ»"
    assert mass.player_queues.transfers == [("p2", "p1", None)]


def test_unknown_action() -> None:
    _, ctx = _search_ctx()
    text = asyncio.run(handle_phrase(ctx, {"action": "favorites_add", "room": "Душ"}))
    assert text == "ERROR unknown action: favorites_add"


def test_turn_on_empty_queue_plays_first_favorite() -> None:
    """«включи музыку» при ПУСТОЙ очереди → первое из избранного радио
    (владелец 2026-12-13: «плейлист пустой — включать первое из избранного»;
    источник = Favorite Radio stations / Shortcuts, как каналы УДЯ 1–9)."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер")],
        favorites={"radios": [_FakeTrack("Европа Плюс", "radio://europa")]},
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "play", "room": "Душ"}))
    assert text == "MA: играем"
    assert mass.player_queues.played == [("p1", "radio://europa")]


def test_turn_on_queue_not_empty_just_plays() -> None:
    """Очередь комнаты есть → обычный play (продолжение), избранное не трогаем."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер")],
        favorites={"radios": [_FakeTrack("Европа Плюс", "radio://europa")]},
    )
    mass.player_queues.queue = _FakeQueue(
        current_item=_FakeQueueItem("Трек"), items=[_FakeQueueItem("Трек")]
    )
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "play", "room": "Душ"}))
    assert text == "MA: играем"
    assert mass.player_queues.played == [], "очередь не пуста — play_media не зовём"
    assert mass.players.play_calls == ["p1"]


def test_turn_on_queue_items_int_regression() -> None:
    """Регрессия 2026-12-14 (прод .131, MA 2.x): PlayerQueue.items стал int
    (кол-во элементов) — старый list(queue.items) падал с TypeError
    «'int' object is not iterable», и «включи музыку» после паузы молча
    НЕ включал плеер. Непустая очередь (items=3) → обычный play."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер")],
        favorites={"radios": [_FakeTrack("Европа Плюс", "radio://europa")]},
    )
    mass.player_queues.queue = _FakeQueue(current_item=_FakeQueueItem("Трек"), items=3)
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "play", "room": "Душ"}))
    assert text == "MA: играем"
    assert mass.player_queues.played == [], "очередь не пуста — play_media не зовём"
    assert mass.players.play_calls == ["p1"]


def test_turn_on_queue_items_zero_plays_first_favorite() -> None:
    """MA 2.x: items=0 (int) = очередь пуста → первое из избранного радио."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер")],
        favorites={"radios": [_FakeTrack("Европа Плюс", "radio://europa")]},
    )
    mass.player_queues.queue = _FakeQueue(items=0)
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "play", "room": "Душ"}))
    assert text == "MA: играем"
    assert mass.player_queues.played == [("p1", "radio://europa")]


def test_turn_on_no_favorites_falls_back_to_play() -> None:
    """Избранного/shortcut'ов нет → фолбэк: обычный play (старое поведение)."""
    mass = _FakeMass([_FakePlayer("p1", "Душ-спикер")])
    text = asyncio.run(handle_phrase(_ctx(mass), {"action": "play", "room": "Душ"}))
    assert text == "MA: играем", "фолбэк: обычный play"
    assert mass.players.play_calls == ["p1"]


def test_toggle_music_accepts_player_param_with_room_name() -> None:
    """Tasker-виджеты шлют player=Комната (не room!) — резолвится как room
    (кейс 27.12: %SERVER/cmd?action=toggle_music&player=%WIDGET)."""
    mass = _FakeMass([_FakePlayer("p1", "HomePod3", playback="playing")])
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "toggle_music", "player": "Душ",
    }))
    assert text == "MA: выключаю"
    assert mass.players.stop_calls == ["p1"] and mass.players.play_calls == []


def test_toggle_music_player_param_room_case_insensitive() -> None:
    """player=душ (нижний регистр) — комната «Душ» находится без учёта регистра
    (resolve_player_id регистронезависимый фолбэк)."""
    mass = _FakeMass([_FakePlayer("p1", "HomePod3", playback="paused")])
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "toggle_music", "player": "душ",
    }))
    assert text == "MA: играем"
    assert mass.players.play_calls == ["p1"]


def test_toggle_music_player_param_with_player_name() -> None:
    """player=имя плеера (homepod3 вместо HomePod3) — _player_ref находит
    без учёта регистра (кейс владельца: %WIDGET = homepod3)."""
    mass = _FakeMass([_FakePlayer("p1", "HomePod3", playback="paused")])
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "toggle_music", "player": "homepod3",
    }))
    assert text == "MA: играем"
    assert mass.players.play_calls == ["p1"]


def test_room_param_still_wins_over_player_param() -> None:
    """При обоих параметрах room сильнее player (обратная совместимость)."""
    mass = _FakeMass([
        _FakePlayer("p1", "HomePod3", playback="paused"),
        _FakePlayer("p2", "Гараж-спикер", playback="paused"),
    ])
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "toggle_music", "room": "Душ", "player": "Гараж",
    }))
    assert text == "MA: играем"
    assert mass.players.play_calls == ["p1"], "room=Душ → p1, player проигнорирован"


def test_tasker_refresh_excludes_group_players() -> None:
    """get_refresh_json: группы MA (group_members / авто-имя groupNNNN) не
    попадают в PLAYERS_PLAY/PLAYERS_STOP — только названия плееров
    (кейс 27.12: в списке светилось «group5052»)."""
    mass = _FakeMass([
        _FakePlayer("p1", "HomePod2", playback="playing"),
        _FakePlayer("p2", "HomePod3", playback="playing"),
        _FakePlayer("g50", "group5052", playback="playing"),
    ])
    mass.players._players["g50"].group_members = ["p1", "p2"]
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "get_refresh_json", "player": "HomePod2",
    }))
    assert '"PLAYERS_PLAY": "Душ - 10 - ,Гараж - 10 - "' in text, text[:260]
    assert "group5052" not in text, "группа просочилась в refresh"
    assert "group5052" not in text.split("ROOMSPLAYERS")[1][:200]


def test_tasker_notify_actions_contract() -> None:
    """play/pause/toggle_music шлют рефреш-пинг на Tasker (:1821) после успеха;
    геттеры (get_*/volume_get) — НЕТ (уведомление на get_* = бесконечный цикл).
    Кейс 27.12: pause отсутствовал в списке — Tasker не узнавал о паузе.
    volume/volume_up/volume_dn — исключение: изменение громкости БЕЗ рефреша."""
    for action in ("play", "pause", "play_pause", "toggle_music", "next", "prev",
                   "jump_track", "stop", "switch_here", "switch_room"):
        assert action in phrases.TASKER_NOTIFY_ACTIONS, f"{action} без нотификации"
    for getter in ("volume_get", "get_refresh_json", "get_playlist",
                   "whats_playing", "queue_debug"):
        assert getter not in phrases.TASKER_NOTIFY_ACTIONS, f"{getter} зациклит Tasker"
    for vol in ("volume", "volume_up", "volume_dn"):
        assert vol not in phrases.TASKER_NOTIFY_ACTIONS, \
            f"{vol} — исключение рефреша (27.12: только цифра в ответе)"


def test_tasker_playlist_symmetric_window_default3() -> None:
    """PLAYLIST: симметричное окно вокруг играющего — 3 строки вверх +
    играющий + 3 вниз (дефолт tasker_playlist_lines=3, порт
    Utils.linesFromList sa_client). 10 треков, играющий 5-й."""
    items = [_FakeQueueItem(f"T{i + 1}") for i in range(10)]
    mass = _FakeMass([_FakePlayer("p1", "HomePod2", playback="playing")])
    ctx = _ctx(mass)
    ctx._tasker_raw = {"tasker_playlist_lines": "3"}
    mass.player_queues.by_id["p1"] = _FakeQueue(current_item=items[4], items=items)
    text = asyncio.run(handle_phrase(ctx, {"action": "get_refresh_json", "player": "HomePod2"}))
    import json as _json
    data = _json.loads(text)
    assert data["PLAYLIST"] == ("2. T2, 3. T3, 4. T4, >5. T5, "
                                "6. T6, 7. T7, 8. T8"), text[:200]


def test_tasker_playlist_window_shifts_at_playlist_start() -> None:
    """Играющий у начала плейлиста: окно сдвигается вниз, оставаясь полным."""
    items = [_FakeQueueItem(f"T{i + 1}") for i in range(10)]
    mass = _FakeMass([_FakePlayer("p1", "HomePod2", playback="playing")])
    ctx = _ctx(mass)
    ctx._tasker_raw = {"tasker_playlist_lines": "3"}
    mass.player_queues.by_id["p1"] = _FakeQueue(current_item=items[0], items=items)
    text = asyncio.run(handle_phrase(ctx, {"action": "get_refresh_json", "player": "HomePod2"}))
    import json as _json
    assert _json.loads(text)["PLAYLIST"].startswith(">1. T1, 2. T2, 3. T3, 4. T4, 5. T5, 6. T6, 7. T7"), text[:200]


def test_tasker_refresh_uses_playlist_lines_setting() -> None:
    """get_refresh_json: PLAYLIST строится с настройкой tasker_playlist_lines."""
    items = [_FakeQueueItem(f"T{i + 1}") for i in range(10)]
    mass = _FakeMass([_FakePlayer("p1", "HomePod2", playback="playing")])
    ctx = _ctx(mass)
    ctx._tasker_raw = {"tasker_playlist_lines": "2"}
    mass.player_queues.by_id["p1"] = _FakeQueue(current_item=items[4], items=items)
    text = asyncio.run(handle_phrase(ctx, {"action": "get_refresh_json", "player": "HomePod2"}))
    assert '"PLAYLIST": "3. T3, 4. T4, >5. T5, 6. T6, 7. T7"' in text, text[:260]


def test_tasker_notify_sends_full_refresh_json() -> None:
    """_tasker_notify шлёт ПОЛНЫЙ refresh-JSON (тот же формат, что
    get_refresh_json) + pleer/room — Tasker обновляет виджеты прямо из тела
    пинга, без повторного запроса (кейс 27.12)."""
    mass = _FakeMass([_FakePlayer("p1", "HomePod3", playback="playing")])
    ctx = _ctx(mass)
    ctx._tasker_raw = {"tasker_refresh": "true", "tasker_ip": "10.0.0.9",
                       "tasker_port": "1821", "tasker_delay": "0"}
    phrases._TASKER_LAST_IP = ""  # изоляция module state между тестами
    captured: dict = {}
    log_calls: list = []

    async def fake_post(url, payload, timeout=5.0):
        captured["url"] = url
        captured["payload"] = payload

    orig = phrases._http_post_json
    orig_log = phrases.requests_log.log_event
    phrases._http_post_json = fake_post
    phrases.requests_log.log_event = (
        lambda src, txt, res="": log_calls.append((src, txt, res))
    )
    try:
        asyncio.run(phrases._tasker_notify(
            ctx, "HomePod3", "", reason="после play"))
    finally:
        phrases._http_post_json = orig
        phrases.requests_log.log_event = orig_log

    assert captured.get("url") == "http://10.0.0.9:1821/"
    body = captured.get("payload") or ""
    assert '"PLAYERS_PLAY"' in body and '"PLAYLIST"' in body, "полный refresh-JSON"
    assert '"pleer": "HomePod3"' in body, "pleer для старых тасков"
    assert "HomePod3" in body
    # отправка журналируется в действия (источник tasker_out, с причиной)
    assert log_calls, "отправка на 1821 должна попадать в журнал действий"
    src, txt, _res = log_calls[0]
    assert src == "tasker_out"
    assert "refresh ping 10.0.0.9:1821 (после play)" in txt


def test_tasker_notify_skips_when_disabled() -> None:
    """tasker_refresh=false / нет ip — пинг не уходит (молча)."""
    mass = _FakeMass([_FakePlayer("p1", "HomePod3", playback="playing")])
    ctx = _ctx(mass)
    ctx._tasker_raw = {"tasker_refresh": "false", "tasker_ip": "10.0.0.9",
                       "tasker_port": "1821"}
    captured: dict = {}

    async def fake_post(url, payload, timeout=5.0):
        captured["url"] = url

    orig = phrases._http_post_json
    phrases._http_post_json = fake_post
    try:
        asyncio.run(phrases._tasker_notify(ctx, "HomePod3", ""))
    finally:
        phrases._http_post_json = orig
    assert "url" not in captured, "выключенный Tasker не пингуется"


def test_tasker_notify_uses_learned_ip_first() -> None:
    """Свежий IP, выученный из refresh-запросов, приоритетнее конфига
    tasker_ip (телефон меняет DHCP-адрес — пингуем по актуальному)."""
    mass = _FakeMass([_FakePlayer("p1", "HomePod3", playback="playing")])
    ctx = _ctx(mass)
    ctx._tasker_raw = {"tasker_refresh": "true", "tasker_ip": "10.0.0.9",
                       "tasker_port": "1821", "tasker_delay": "0"}
    captured: dict = {}

    async def fake_post(url, payload, timeout=5.0):
        captured["url"] = url

    orig = phrases._http_post_json
    phrases._http_post_json = fake_post
    phrases._TASKER_LAST_IP = "10.9.8.7"  # выучен из refresh
    try:
        asyncio.run(phrases._tasker_notify(ctx, "HomePod3", ""))
    finally:
        phrases._http_post_json = orig
        phrases._TASKER_LAST_IP = ""
    assert captured.get("url") == "http://10.9.8.7:1821/", "learned IP приоритетнее конфига"


def test_tasker_notify_waits_delay_before_collecting() -> None:
    """tasker_delay — сбор refresh-JSON происходит ПОСЛЕ паузы (MA применяет
    команду асинхронно): при delay=1.0 сбор начинается не раньше ~1с."""
    mass = _FakeMass([_FakePlayer("p1", "HomePod3", playback="playing")])
    ctx = _ctx(mass)
    ctx._tasker_raw = {"tasker_refresh": "true", "tasker_ip": "10.0.0.9",
                       "tasker_port": "1821", "tasker_delay": "1.0"}
    stamps: dict = {}
    orig_collect = phrases._tasker_refresh_data

    async def stamped_collect(c, params):
        stamps["collect_at"] = __import__("time").monotonic()
        return await orig_collect(c, params)

    phrases._tasker_refresh_data = stamped_collect
    t0 = __import__("time").monotonic()
    try:
        asyncio.run(phrases._tasker_notify(ctx, "HomePod3", ""))
    finally:
        phrases._tasker_refresh_data = orig_collect
    assert stamps.get("collect_at", 0) - t0 >= 0.8, "сбор начался раньше задержки"


def test_cmd_returns_before_tasker_ping_completes() -> None:
    """Пинг Tasker фоновый: /cmd отвечает сразу (не ждёт ни delay, ни POST),
    пинг догоняет потом — уже с применившимся состоянием плеера."""
    import time as _time

    mass = _FakeMass([_FakePlayer("p1", "HomePod3", playback="playing")])
    ctx = _ctx(mass)
    ctx._tasker_raw = {"tasker_refresh": "true", "tasker_ip": "10.0.0.9",
                       "tasker_port": "1821", "tasker_delay": "0.6"}
    srv = phrases.PhraseServer(ctx, port=0)
    captured: dict = {}

    async def slow_post(url, payload, timeout=5.0):
        await asyncio.sleep(1.2)
        captured["url"] = url
        captured["payload"] = payload

    orig = phrases._http_post_json
    phrases._http_post_json = slow_post

    class _GetReq:
        query = {"action": "toggle_music", "room": "Душ"}
        query_string = "action=toggle_music&room=Душ"
        remote = "10.9.8.7"
        method = "GET"

    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        t0 = _time.monotonic()
        resp = loop.run_until_complete(srv._handle_cmd(_GetReq()))
        cmd_took = _time.monotonic() - t0
        assert resp.text == "MA: выключаю", f"/cmd вернул: {resp.text[:80]}"
        assert cmd_took < 1.5, f"/cmd ждал пинг ({cmd_took:.2f}s) — должен фоном"
        # пинг уходит фоном: delay 0.6 + POST 1.2 → успевает за 2.5с
        loop.run_until_complete(asyncio.sleep(2.5))
    finally:
        phrases._http_post_json = orig
        loop.close()
    assert captured.get("url") == "http://10.0.0.9:1821/", "фоновый пинг не дошёл"
    assert '"PLAYLIST"' in (captured.get("payload") or ""), "полный JSON в фоне"


def test_learn_tasker_ip() -> None:
    """_learn_tasker_ip: запоминает непустой IP, пустой не затирает."""
    phrases._TASKER_LAST_IP = ""
    assert phrases._learn_tasker_ip("10.9.8.7") is True
    assert phrases._TASKER_LAST_IP == "10.9.8.7"
    assert phrases._learn_tasker_ip("") is False
    assert phrases._TASKER_LAST_IP == "10.9.8.7", "пустой IP не затирает выученный"


def test_cmd_source_recognizes_learned_ip() -> None:
    """Выученный из refresh IP распознаётся как источник tasker (⚪ уходит),
    даже если конфиг tasker_ip протух после смены DHCP."""
    mass = _FakeMass([_FakePlayer("p1", "HomePod3")])
    ctx = _ctx(mass)
    srv = phrases.PhraseServer(ctx, port=0)
    phrases._TASKER_LAST_IP = "10.9.8.7"
    try:
        assert srv._cmd_source("toggle_music", "10.9.8.7") == "tasker"
        assert srv._cmd_source("toggle_music", "192.168.1.131") == "other"
    finally:
        phrases._TASKER_LAST_IP = ""


def test_volume_up_returns_bare_digit_and_no_refresh() -> None:
    """Tasker volume_up: в ответе ТОЛЬКО цифра реальной громкости (кейс 27.12),
    рефреш в Tasker при изменении громкости не отправляется."""
    mass = _FakeMass([_FakePlayer("pvol_up", "HomePod3", playback="playing", volume=29)])
    ctx = _ctx(mass)
    step = phrases._remote_volume_step(ctx)
    phrases._REMOTE_LAST_VOL.clear()
    captured: dict = {}

    async def fake_post(url, payload, timeout=5.0):
        captured["url"] = url

    orig = phrases._http_post_json
    phrases._http_post_json = fake_post
    try:
        text = asyncio.run(handle_phrase(_ctx(mass), {
            "action": "volume_up", "player": "HomePod3",
        }))
    finally:
        phrases._http_post_json = orig
    assert text == str(min(100, max(0, 29 + step))), \
        f"только цифра реальной громкости: {text!r}"
    assert "url" not in captured, "изменение громкости — без рефреша"


def test_volume_dn_returns_bare_digit() -> None:
    mass = _FakeMass([_FakePlayer("pvol_dn", "HomePod3", playback="playing", volume=5)])
    ctx = _ctx(mass)
    step = phrases._remote_volume_step(ctx)
    phrases._REMOTE_LAST_VOL.clear()
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "volume_dn", "player": "HomePod3",
    }))
    assert text == str(max(0, min(100, 5 - step))), f"только цифра: {text!r}"


def test_volume_set_returns_bare_digit() -> None:
    mass = _FakeMass([_FakePlayer("pvol_set", "HomePod3", playback="playing", volume=10)])
    ctx = _ctx(mass)
    phrases._REMOTE_LAST_VOL.clear()
    text = asyncio.run(handle_phrase(_ctx(mass), {
        "action": "volume", "room": "Душ", "value": "32",
    }))
    assert text == "32", f"только цифра: {text!r}"


def test_tasker_playlist_crops_long_titles() -> None:
    """PLAYLIST: названия позиций обрезаются до tasker_playlist_crop
    (дефолт 50 символов); короткие — не трогаются (кейс 28.12)."""
    long_name = "О" * 80
    items = [_FakeQueueItem(long_name if i == 3 else f"T{i + 1}") for i in range(6)]
    mass = _FakeMass([_FakePlayer("p1", "HomePod2", playback="playing")])
    ctx = _ctx(mass)
    ctx._tasker_raw = {"tasker_playlist_crop": "50"}
    mass.player_queues.by_id["p1"] = _FakeQueue(current_item=items[3], items=items)
    text = asyncio.run(handle_phrase(ctx, {"action": "get_playlist", "room": "Душ"}))
    assert ("4. " + "О" * 50) in text, "длинное название обрезано до 50"
    assert ("4. " + "О" * 51) not in text, "обрезка не сработала"
    assert "1. T1" in text and "6. T6" in text, "короткие названия не тронуты"


def test_get_playlist_window_10_updown_setting() -> None:
    """get_playlist (Tasker): ОТДЕЛЬНОЕ правило окна — 10 строк вверх/вниз
    от играющего (tasker_getplaylist_lines, дефолт 10)."""
    items = [_FakeQueueItem(f"T{i + 1}") for i in range(30)]
    mass = _FakeMass([_FakePlayer("p1", "HomePod2", playback="playing")])
    ctx = _ctx(mass)
    mass.player_queues.by_id["p1"] = _FakeQueue(current_item=items[15], items=items)
    text = asyncio.run(handle_phrase(ctx, {"action": "get_playlist", "room": "Душ"}))
    assert text.startswith("6. T6, 7. T7") and text.endswith("25. T25, 26. T26"), text[:200]
    assert ">16. T16" in text


def test_get_playlist_explicit_value_overrides_setting() -> None:
    """Явный value в запросе перекрывает настройку окна get_playlist."""
    items = [_FakeQueueItem(f"T{i + 1}") for i in range(30)]
    mass = _FakeMass([_FakePlayer("p1", "HomePod2", playback="playing")])
    ctx = _ctx(mass)
    mass.player_queues.by_id["p1"] = _FakeQueue(current_item=items[15], items=items)
    text = asyncio.run(handle_phrase(ctx, {
        "action": "get_playlist", "room": "Душ", "value": "2",
    }))
    assert text.startswith("14. T14, 15. T15, >16. T16, 17. T17, 18. T18"), text[:200]


def test_tasker_refresh_players_format_room_name_volume_title() -> None:
    """PLAYERS_PLAY/STOP: «Комната - Плеер - Громкость - Что играет»
    (кейс 27.12: формат элемента по владельцу)."""
    mass = _FakeMass([
        _FakePlayer("p1", "HomePod2", playback="playing", volume=23),
        _FakePlayer("p2", "HomePod3", playback="idle", volume=4),
    ])
    from types import SimpleNamespace
    mass.player_queues.by_id["p1"] = SimpleNamespace(
        current_item=_FakeQueueItem("Personal Jesus", "Depeche Mode"))
    ctx = _ctx(mass)
    ctx._tasker_raw = {"tasker_playlist_crop": "100"}  # длинный заголовок целиком
    text = asyncio.run(handle_phrase(ctx, {"action": "get_refresh_json", "player": "HomePod2"}))
    assert '"PLAYERS_PLAY": "Душ - 23 - Personal Jesus — Depeche Mode"' in text, text[:300]
    assert '"PLAYERS_STOP": "Гараж - 4 - "' in text, text[:300]


def test_tasker_refresh_syncs_true_for_group_playing() -> None:
    """SYNCS: true для плееров, играющих в составе universal-группы
    (не только sync-слейвы) — кейс 27.12."""
    mass = _FakeMass([
        _FakePlayer("p1", "HomePod2", playback="playing"),
        _FakePlayer("p2", "HomePod3", playback="playing"),
        _FakePlayer("p3", "Гараж-спикер", playback="idle"),
    ])

    ma_api_mod = phrases.ma_api
    orig_ugp = ma_api_mod.universal_group_playing_for
    ma_api_mod.universal_group_playing_for = (
        lambda m, pid: pid in ("p1", "p2")  # p1/p2 играют в universal-группе
    )
    try:
        text = asyncio.run(handle_phrase(_ctx(mass), {
            "action": "get_refresh_json", "player": "HomePod2",
        }))
    finally:
        ma_api_mod.universal_group_playing_for = orig_ugp
    assert '"SYNCS": "true,true,false"' in text, text[:300]


def test_tasker_refresh_players_list_cropped_by_setting() -> None:
    """PLAYERS_PLAY/STOP: строки обрезаются до tasker_playlist_crop
    (здесь 30) — заголовок длиннее порога режется (кейс 28.12)."""
    mass = _FakeMass([
        _FakePlayer("p1", "HomePod2", playback="playing", volume=23),
        _FakePlayer("p2", "HomePod3", playback="idle", volume=4),
    ])
    from types import SimpleNamespace
    mass.player_queues.by_id["p1"] = SimpleNamespace(
        current_item=_FakeQueueItem("Personal Jesus", "Depeche Mode"))
    ctx = _ctx(mass)
    ctx._tasker_raw = {"tasker_playlist_crop": "30"}
    text = asyncio.run(handle_phrase(ctx, {
        "action": "get_refresh_json", "player": "HomePod2",
    }))
    expected = "Душ - 23 - Personal Jesus — Depeche Mode"[:30]
    assert f'"PLAYERS_PLAY": "{expected}"' in text, text[:300]


def test_tasker_add_player_name_icon_format() -> None:
    """tasker_add_player_name=вкл: ROOMSPLAYERS — «Комната - Плеер»
    («Гостиная - HomePod», кейс 28.12 — проверка работы тогла)."""
    mass = _FakeMass([
        _FakePlayer("p1", "HomePod2", playback="playing"),
        _FakePlayer("p2", "HomePod3", playback="idle"),
    ])
    ctx = _ctx(mass)
    ctx._tasker_raw = {"tasker_add_player_name": "true"}
    text = asyncio.run(handle_phrase(ctx, {"action": "get_refresh_json", "player": "HomePod2"}))
    assert '"ROOMSPLAYERS": "Душ - HomePod2,Гараж - HomePod3"' in text, text[:300]


def test_jump_track_plays_1based_index() -> None:
    """jump_track: index из PLAYLIST (1-базный «3. T3») → MA play_index(2)
    (0-базный). Пинг Tasker проверен на уровне /cmd (jump_track в
    TASKER_NOTIFY_ACTIONS)."""
    items = [_FakeQueueItem(f"T{i + 1}") for i in range(10)]
    mass = _FakeMass([_FakePlayer("p1", "HomePod2", playback="playing")])
    ctx = _ctx(mass)
    mass.player_queues.by_id["p1"] = _FakeQueue(current_item=items[0], items=items)
    text = asyncio.run(handle_phrase(ctx, {
        "action": "jump_track", "room": "Душ", "index": "3",
    }))
    assert text == "MA: перешёл на позицию 3"
    assert mass.player_queues.index_calls == [("p1", 2)], "0-базный индекс"


def test_jump_track_accepts_value_param() -> None:
    """value как альтернатива index (пусть Tasker шлёт как удобно)."""
    mass = _FakeMass([_FakePlayer("p1", "HomePod2", playback="playing")])
    ctx = _ctx(mass)
    mass.player_queues.by_id["p1"] = _FakeQueue(items=[_FakeQueueItem(f"T{i + 1}") for i in range(10)])
    text = asyncio.run(handle_phrase(ctx, {
        "action": "jump_track", "room": "Душ", "value": "5",
    }))
    assert text == "MA: перешёл на позицию 5"
    assert mass.player_queues.index_calls == [("p1", 4)]


def test_jump_track_invalid_index() -> None:
    """index=0 и мусор — честная ошибка, play_index не вызывается."""
    mass = _FakeMass([_FakePlayer("p1", "HomePod2", playback="playing")])
    ctx = _ctx(mass)
    mass.player_queues.by_id["p1"] = _FakeQueue(items=[_FakeQueueItem(f"T{i + 1}") for i in range(10)])
    text = asyncio.run(handle_phrase(ctx, {
        "action": "jump_track", "room": "Душ", "index": "0",
    }))
    assert text.startswith("ERROR jump_track: index=1..N, пришло: 0")
    text = asyncio.run(handle_phrase(ctx, {
        "action": "jump_track", "room": "Душ", "index": "abc",
    }))
    assert text.startswith("ERROR jump_track: index не задан")
    assert mass.player_queues.index_calls == [], "мусорный индекс не доходит до MA"


def test_pause_from_tasker_uses_music_off() -> None:
    """Tasker-pause (learned/конфиг IP) = «выключи музыку» (music_off):
    выход из группы + стоп, а НЕ просто пауза (кейс 28.12)."""
    mass = _FakeMass([_FakePlayer("p1", "HomePod2", playback="playing")])
    ctx = _ctx(mass)
    phrases._TASKER_LAST_IP = "10.9.8.7"
    try:
        text = asyncio.run(handle_phrase(ctx, {
            "action": "pause", "room": "Душ", "_peer": "10.9.8.7",
        }))
    finally:
        phrases._TASKER_LAST_IP = ""
    assert text == "MA: выключаю"
    assert mass.players.stop_calls == ["p1"], "music_off → стоп"
    assert mass.players.pause_calls == [], "не простая пауза"


def test_pause_from_station_uses_music_off() -> None:
    """pause со станции/BT-пульта (peer не Tasker) — ТА ЖЕ логика
    «выключи музыку»: прямых pause плеера не юзаем (правило 30.12)."""
    mass = _FakeMass([_FakePlayer("p1", "HomePod2", playback="playing")])
    ctx = _ctx(mass)
    text = asyncio.run(handle_phrase(ctx, {
        "action": "pause", "room": "Душ", "_peer": "192.168.1.113",
    }))
    assert text == "MA: выключаю"
    assert mass.players.stop_calls == ["p1"]
    assert mass.players.pause_calls == []


def test_stop_from_tasker_uses_music_off() -> None:
    mass = _FakeMass([_FakePlayer("p1", "HomePod2", playback="playing")])
    ctx = _ctx(mass)
    phrases._TASKER_LAST_IP = "10.9.8.7"
    try:
        text = asyncio.run(handle_phrase(ctx, {
            "action": "stop", "room": "Душ", "_peer": "10.9.8.7",
        }))
    finally:
        phrases._TASKER_LAST_IP = ""
    assert text == "MA: выключаю"
    assert mass.players.stop_calls == ["p1"]


def test_music_off_last_member_transfer_with_autoplay() -> None:
    """music_off при одном оставшемся члене группы: очередь переносится
    С автозапуском (auto_play=play) — HomePod1 продолжает играть после
    удаления группы (кейс 28.12 06:54: HomePod1 замолкал)."""
    import types

    grp = types.SimpleNamespace(
        player_id="grp1", name="group6265",
        group_members=["p1", "p2"], available=True,
        playback_state=_State("playing"),
    )
    mass = _FakeMass([
        _FakePlayer("p1", "Душ", playback="playing"),
        _FakePlayer("p2", "Гараж", playback="playing"),
        _FakePlayer("grp1", "group6265", playback="playing"),
    ])
    ctx = _ctx(mass)
    orig_find = ma_api.find_universal_group_with
    orig_iep = ma_api._is_effectively_playing
    orig_stop = ma_api.stop
    stops: list = []

    async def fake_stop(m, pid):
        stops.append(pid)
        return True

    ma_api.find_universal_group_with = lambda m, pid: grp
    ma_api._is_effectively_playing = lambda m, pid: True
    ma_api.stop = fake_stop
    try:
        text = asyncio.run(handle_phrase(ctx, {
            "action": "pause", "room": "Душ", "_peer": "10.9.8.7",
        }))
    finally:
        ma_api.find_universal_group_with = orig_find
        ma_api._is_effectively_playing = orig_iep
        ma_api.stop = orig_stop
    assert text == "MA: выключаю"
    assert mass.player_queues.transfers == [("grp1", "p2", "play")], \
        "перенос очереди С автозапуском"
    assert mass.players.remove_group_calls == ["grp1"], "группа удалена"
    assert stops == ["p1"], "Душ остановлен"
    assert mass.players.pause_calls == [], "не простая пауза"


def test_voice_action_routes_to_skill_handler() -> None:
    """/cmd voice: маршрутизация в alice_handler.process_command с явной
    комнатой (player=/room= из запроса Tasker) — та же логика, что навык."""
    mass = _FakeMass([_FakePlayer("p1", "HomePod3", playback="paused")])
    ctx = _ctx(mass)
    calls: list = []

    async def fake_process(ctx2, alice_id, command, room_override=None):
        calls.append((alice_id, command, room_override))
        return "включаю"

    orig = phrases.alice_handler.process_command
    phrases.alice_handler.process_command = fake_process
    try:
        text = asyncio.run(handle_phrase(ctx, {
            "action": "voice", "player": "Спальня",
            "value": "включи kraftwerk",
        }))
    finally:
        phrases.alice_handler.process_command = orig
    assert text == "включаю"
    assert calls == [(None, "включи kraftwerk", "Спальня")], calls


def test_voice_vkliuchi_muzyka_end_to_end() -> None:
    """voice «включи музыку»: сквозной прогон — do_command(on=True) →
    music_on v3 → play на плеере комнаты."""
    mass = _FakeMass([_FakePlayer("p1", "HomePod3", playback="paused")])
    ctx = _ctx(mass)
    text = asyncio.run(handle_phrase(ctx, {
        "action": "voice", "player": "Душ", "value": "включи музыку",
    }))
    assert text == "включаю"
    assert mass.players.play_calls == ["p1"]
    assert mass.players.pause_calls == []


def test_music_off_paused_group_transfers_without_autoplay() -> None:
    """Группа была на паузе: очередь переносится последнему члену БЕЗ
    автозапуска (контент сохраняется, плеер не стартует сам)."""
    import types

    grp = types.SimpleNamespace(
        player_id="grp9", name="group9999",
        group_members=["p1", "p2"], available=True,
        playback_state=_State("paused"),
    )
    mass = _FakeMass([
        _FakePlayer("p1", "Душ", playback="paused"),
        _FakePlayer("p2", "Гараж", playback="paused"),
    ])
    ctx = _ctx(mass)
    orig_find = ma_api.find_universal_group_with
    orig_iep = ma_api._is_effectively_playing
    ma_api.find_universal_group_with = lambda m, pid: grp
    ma_api._is_effectively_playing = lambda m, pid: False
    try:
        text = asyncio.run(handle_phrase(ctx, {
            "action": "pause", "room": "Душ", "_peer": "10.9.8.7",
        }))
    finally:
        ma_api.find_universal_group_with = orig_find
        ma_api._is_effectively_playing = orig_iep
    assert text == "MA: выключаю"
    assert mass.player_queues.transfers == [("grp9", "p2", None)], \
        "паузная группа переносится без автозапуска"
    assert mass.players.remove_group_calls == ["grp9"]


def test_play_pause_remote_on_group_member_music_off() -> None:
    """⏯ пульта (play_pause, не-Tasker) на плеере В universal-группе:
    участник выходит по УДЯ-семантике (music_off: перенос очереди группы
    оставшимся + удаление группы + стоп вышедшего), остальные играют —
    кейс 30.12 07:18: Улица+Гостиная играли, ⏯ на Улице → MA паузил ВСЮ
    группу, Гостиная замолчала (ждали её продолжения)."""
    import types

    grp = types.SimpleNamespace(
        player_id="grp1", name="group3347",
        group_members=["p1", "p2"], available=True,
        playback_state=_State("playing"),
    )
    mass = _FakeMass([
        _FakePlayer("p1", "Улица", playback="playing"),
        _FakePlayer("p2", "Гостиная", playback="playing"),
        _FakePlayer("grp1", "group3347", playback="playing"),
    ])
    ctx = _ctx(mass)
    orig_find = ma_api.find_universal_group_with
    orig_iep = ma_api._is_effectively_playing
    orig_stop = ma_api.stop
    stops: list = []

    async def fake_stop(m, pid):
        stops.append(pid)
        return True

    ma_api.find_universal_group_with = lambda m, pid: grp
    ma_api._is_effectively_playing = lambda m, pid: True
    ma_api.stop = fake_stop
    try:
        text = asyncio.run(handle_phrase(ctx, {
            "action": "play_pause", "room": "Улица",
        }))
    finally:
        ma_api.find_universal_group_with = orig_find
        ma_api._is_effectively_playing = orig_iep
        ma_api.stop = orig_stop
    assert text == "MA: выключаю"
    assert mass.player_queues.transfers == [("grp1", "p2", "play")], \
        "очередь группы перенесена Гостиной с автозапуском"
    assert mass.players.remove_group_calls == ["grp1"], "группа удалена"
    assert stops == ["p1"], "Улица остановлена"
    assert mass.players.pause_calls == [], "не групповая пауза"


def test_play_pause_remote_standalone_music_off() -> None:
    """⏯ пульта на одиночном играющем плеере — та же логика «выключи
    музыку» (music_off → стоп); прямых pause/play не юзаем (30.12)."""
    mass = _FakeMass([_FakePlayer("p1", "Улица", playback="playing")])
    ctx = _ctx(mass)
    text = asyncio.run(handle_phrase(ctx, {
        "action": "play_pause", "room": "Улица",
    }))
    assert text == "MA: выключаю"
    assert mass.players.stop_calls == ["p1"]
    assert mass.players.pause_calls == [], "прямой pause не зовётся"
    assert mass.players.remove_group_calls == [], "группы нет — удаления нет"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print(f"OK: {len(tests)} тестов handle_phrase (phrases.py) прошли")

