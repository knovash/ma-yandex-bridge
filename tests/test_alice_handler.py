"""Тесты навыка «Раз Два» (alice_handler.py) — порт HandleVoiceAlice sa_client.

Проверки: формат ответа Диалогов (response/end_session/version + correlationId),
рекурсивный парс command/application_id, привязка «это комната X [с колонкой Y]»
(персист RAW-ключа alice_rooms), «выбери/включи колонку», фаззи комнат/колонок,
что играет / какая громкость / лимит / включи артиста-альбом-канал, отказы
(пульт/файл), fallback при исключении, маршрут /alice в yandex_handler.
Модули грузятся по файлу вне MA-окружения (приём tests/test_phrases.py).
Запуск: python3 tests/test_alice_handler.py  (или pytest)
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "yandex_bridge"))  # from config import ... (standalone-режим)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, BASE / "yandex_bridge" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # обязателен для fallback-импортов
    spec.loader.exec_module(module)
    return module


ma_api = _load("ma_api")
# ретрай пустого поиска (Spotify Rate Limiter) — в тестах без реальной паузы
ma_api._SEARCH_RETRY_PAUSE_S = 0.01
device_ids = _load("device_ids")
context = _load("context")
alice_handler = _load("alice_handler")
yandex_handler = _load("yandex_handler")

handle_alice = alice_handler.handle_alice
MassBridgeContext = context.MassBridgeContext


# --- фейки MA (как в test_phrases.py) ----------------------------------------


class _State:
    def __init__(self, value: str) -> None:
        self.value = value


class _FakePlayer:
    def __init__(self, pid: str, name: str, playback: str = "idle",
                 available: bool = True, volume: int = 10,
                 provider_id: str = "airplay",
                 group_members: list[str] | None = None) -> None:
        self.player_id = pid
        self.name = name
        self.available = available
        self.volume_level = volume
        self.playback_state = _State(playback)
        self.provider_id = provider_id
        self.group_members = list(group_members or [])
        self.set_calls: list[dict] = []

    async def set_members(self, player_ids_to_add=None,
                          player_ids_to_remove=None) -> None:
        """Universal Group Player: смена членов группы (16.12)."""
        self.set_calls.append({
            "add": list(player_ids_to_add or []),
            "remove": list(player_ids_to_remove or []),
        })
        if player_ids_to_add:
            self.group_members.extend(player_ids_to_add)
        if player_ids_to_remove:
            self.group_members = [
                m for m in self.group_members if m not in player_ids_to_remove
            ]


class _FakePlayers:
    def __init__(self, players: list[_FakePlayer]) -> None:
        self._players = {p.player_id: p for p in players}
        self.volume_calls: list[tuple[str, int]] = []
        self.play_calls: list[str] = []
        self.stop_calls: list[str] = []
        self.next_calls: list[str] = []
        self.prev_calls: list[str] = []
        self.group_calls: list[tuple[str, str]] = []
        self.ungroup_calls: list[str] = []
        self.power_calls: list[tuple[str, bool]] = []
        self.created: list[tuple] = []
        self.removed: list[str] = []

    def all_players(self) -> list[_FakePlayer]:
        return list(self._players.values())

    def get_player(self, pid: str):
        return self._players.get(pid)

    async def cmd_volume_set(self, pid: str, level: int) -> None:
        self.volume_calls.append((pid, level))

    async def cmd_play(self, pid: str) -> None:
        self.play_calls.append(pid)

    async def cmd_next_track(self, pid: str) -> None:
        self.next_calls.append(pid)

    async def cmd_previous_track(self, pid: str) -> None:
        self.prev_calls.append(pid)

    async def cmd_group(self, pid: str, target: str) -> None:
        self.group_calls.append((pid, target))

    async def cmd_ungroup(self, pid: str) -> None:
        self.ungroup_calls.append(pid)

    async def cmd_power(self, pid: str, powered: bool) -> None:
        self.power_calls.append((pid, powered))

    async def cmd_stop(self, pid: str) -> None:
        self.stop_calls.append(pid)

    async def create_group_player(self, provider: str, name: str,
                                  members: list[str], dynamic: bool = True):
        """Universal Group Player: создание группы (16.12)."""
        self.created.append((provider, name, list(members), dynamic))
        grp = _FakePlayer(
            f"ug{len(self.created)}", name, provider_id="universal_group",
            group_members=list(members),
        )
        self._players[grp.player_id] = grp
        return grp

    async def remove_group_player(self, pid: str) -> None:
        self.removed.append(pid)
        self._players.pop(pid, None)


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
    def __init__(self, items: list) -> None:
        self._items = items

    async def library_items(self, favorite=None, **kwargs):
        return list(self._items)


class _FakeMusic:
    def __init__(self, search_results: _FakeResults, top_by_id: dict,
                 favorites: dict) -> None:
        self.search_results = search_results
        self.artists = _FakeArtists(top_by_id)
        self.playlists = _FakeLibraryCtl(favorites.get("playlists", []))
        self.radios = _FakeLibraryCtl(favorites.get("radios", []))
        self.tracks = _FakeLibraryCtl(favorites.get("tracks", []))
        self.albums = _FakeLibraryCtl(favorites.get("albums", []))

    async def search(self, search_query, media_types=None, limit=None, **kwargs):
        self.last_search_kwargs = kwargs  # для проверки providers-шага find
        return self.search_results


class _FakeQueue:
    def __init__(self, current_item, items=None, state=None) -> None:
        self.current_item = current_item
        self.items = items  # MA 2.x: int; None → «пусто» (queue_has_items)
        self.state = _State(state) if state is not None else None


class _FakeQueueItem:
    def __init__(self, name: str, artist: str = "") -> None:
        self.name = name
        self.artist = artist


class _FakeQueues:
    def __init__(self) -> None:
        self.cleared: list[str] = []
        self.played: list[tuple[str, object]] = []
        self.transfers: list[tuple[str, str, bool]] = []
        self.queue: _FakeQueue | None = None
        self.queues: dict[str, _FakeQueue] = {}  # per-player (universal-группы)
        self.repeats: dict[str, str] = {}
        self.shuffles: dict[str, bool] = {}

    async def play_media(self, queue_id: str, media, option=None) -> None:
        self.played.append((queue_id, media))

    async def transfer_queue(self, source: str, target: str, auto_play=None) -> None:
        self.transfers.append((source, target, auto_play))

    async def set_repeat(self, player_id: str, mode) -> None:
        self.repeats[player_id] = str(mode)

    async def set_shuffle(self, player_id: str, enabled: bool) -> None:
        self.shuffles[player_id] = enabled

    def get_active_queue(self, player_id: str):  # СИНХРОННЫЙ, как в MA
        return self.queues.get(player_id, self.queue)

    def clear(self, queue_id: str, skip_stop: bool = False) -> None:
        self.cleared.append(queue_id)

class _FakeConfig:
    """mass.config: RAW-чтение alice_rooms + запись конфига групп (UGP)."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.saved_player: list[tuple[str, dict]] = []

    def get_raw_provider_config_value(self, instance_id: str, key: str, default=None):
        return self.store.get(key, default)

    async def save_player_config(self, player_id: str, values: dict) -> None:
        self.saved_player.append((player_id, dict(values)))


class _FakeMass:
    def __init__(self, players: list[_FakePlayer], search_results=None,
                 top_by_id=None, favorites=None, providers=None) -> None:
        self.players = _FakePlayers(players)
        self.music = _FakeMusic(
            search_results or _FakeResults(), top_by_id or {}, favorites or {}
        )
        self.player_queues = _FakeQueues()
        self.config = _FakeConfig()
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
        self.instance_id = "inst1"
        self.mass = mass
        self.room_calls: list[tuple[str, str]] = []
        self.config_writes: list[tuple[str, str]] = []

    def _collect_rooms(self):
        return {"Душ": "p1", "Гараж": "p2"}

    async def set_player_room(self, player_id: str, room: str) -> None:
        self.room_calls.append((player_id, room))

    def _update_config_value(self, key: str, value, encrypted=False,
                             immediate=False) -> None:
        self.mass.config.store[key] = str(value)
        self.config_writes.append((key, str(value)))


def _ctx(mass) -> MassBridgeContext:
    return MassBridgeContext(_FakeProvider(mass))


def _envelope(command, alice_id="AAA", correlation="c1") -> dict:
    """Конверт облака как для вебхука Диалогов (рекурсивная структура Яндекса)."""
    body: dict = {}
    if command is not None:
        body["request"] = {"type": "SimpleUtterance", "command": command}
    if alice_id is not None:
        body["session"] = {
            "session_id": "s1",
            "application": {"application_id": alice_id},
            "user": {"user_id": "u1", "access_token": "y0_Aa"},
        }
    return {
        "correlationId": correlation,
        "request": {
            "method": "POST",
            "path": "/alice",
            "headers": "content-type=[application/json]",
            "body": json.dumps(body, ensure_ascii=False),
        },
    }


def _mass() -> _FakeMass:
    """Плееры p1 «Душ-спикер» / p2 «Гараж-спикер»; комнаты: Душ→p1, Гараж→p2."""
    return _FakeMass([_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")])


# --- тесты -------------------------------------------------------------------


def test_response_format_dialogs() -> None:
    """Ответ строго в формате Диалогов: response.text/end_session + version."""
    resp = asyncio.run(handle_alice(_envelope("помощь"), _ctx(_mass())))
    assert resp["correlationId"] == "c1"
    assert resp["version"] == "1.0"
    assert resp["response"]["end_session"] is True
    assert "Music Assistant" in resp["response"]["text"]
    assert "payload" not in resp  # текст в payload Яндекс игнорировал (эталон)


def test_no_command() -> None:
    """Пустое тело/нет command → «я не поняла команду» (как в sa_client)."""
    resp = asyncio.run(handle_alice(_envelope(None), _ctx(_mass())))
    assert resp["response"]["text"] == "я не поняла команду"


def test_unbound_station_prompt() -> None:
    """Станция без привязки → подсказка «это комната …» (HandleVoiceAlice)."""
    ctx = _ctx(_mass())
    resp = asyncio.run(handle_alice(_envelope("что играет"), ctx))
    assert resp["response"]["text"] == "скажите навыку: это комната и название комнаты"


def test_bind_room_and_persist() -> None:
    """«это комната душ» → привязка AAA→Душ в RAW-ключе + ответ с колонкой."""
    mass = _mass()
    ctx = _ctx(mass)
    resp = asyncio.run(handle_alice(_envelope("это комната душ"), ctx))
    assert resp["response"]["text"] == "это комната Душ с колонкой Душ-спикер"
    saved = json.loads(mass.config.store["alice_rooms"])
    assert saved == {"AAA": "Душ"}
    # вторая фраза той же станции уже работает без повторной привязки
    resp2 = asyncio.run(handle_alice(_envelope("какая громкость"), ctx))
    assert resp2["response"]["text"] == "громкость 10"


def test_bind_room_fuzzy_case() -> None:
    """«это комната гараж» (регистр) → комната Гараж."""
    ctx = _ctx(_mass())
    resp = asyncio.run(handle_alice(_envelope("это комната Гараж"), ctx))
    assert "комната Гараж" in resp["response"]["text"]


def test_bind_room_unknown() -> None:
    ctx = _ctx(_mass())
    resp = asyncio.run(handle_alice(_envelope("это комната марс"), ctx))
    assert resp["response"]["text"] == "нет такой комнаты"


def test_bind_with_speaker() -> None:
    """«это комната Душ с колонкой Гараж-спикер» → комната + перепривязка плеера."""
    mass = _mass()
    ctx = _ctx(mass)
    resp = asyncio.run(handle_alice(
        _envelope("это комната Душ с колонкой Гараж-спикер"), ctx))
    assert resp["response"]["text"] == "это комната Душ с колонкой Гараж-спикер"
    assert ctx.provider.room_calls == [("p2", "Душ")]
    assert json.loads(mass.config.store["alice_rooms"]) == {"AAA": "Душ"}


def test_bind_with_unknown_speaker() -> None:
    ctx = _ctx(_mass())
    resp = asyncio.run(handle_alice(
        _envelope("это комната Душ с колонкой бумбокс"), ctx))
    assert resp["response"]["text"] == "нет такой колонки"


def test_select_speaker_in_room() -> None:
    """«выбери колонку …» — привязка плеера к уже привязанной комнате."""
    ctx = _ctx(_mass())
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = asyncio.run(handle_alice(_envelope("выбери колонку Гараж-спикер"), ctx))
    assert resp["response"]["text"] == "в комнате Душ выбрана колонка Гараж-спикер"
    assert ctx.provider.room_calls == [("p2", "Душ")]


def test_select_speaker_translit() -> None:
    """«выбери колонку радиотехника» → плеер Radiotechnika: кириллица против
    латиницы (транслит + фаззи; кейс владельца 15.12 — было «нет такой
    колонки», хотя плеер в MA есть)."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Radiotechnika")]
    )
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = asyncio.run(handle_alice(_envelope("выбери колонку радиотехника"), ctx))
    assert resp["response"]["text"] == "в комнате Душ выбрана колонка Radiotechnika"
    assert ctx.provider.room_calls == [("p2", "Душ")]


def test_alice_vkluchi_muzyku_bound() -> None:
    """«включи музыку» на привязанной станции = turnOnMusic (on=True):
    другой плеер не играет → своя очередь/избранное; здесь очереди нет и
    избранного нет → обычный play, озвучка — «включаю»."""
    mass = _mass()
    mass.player_queues.queue = _FakeQueue(_FakeQueueItem("Personal Jesus", "Depeche Mode"))
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = asyncio.run(handle_alice(_envelope("включи музыку"), ctx))
    assert resp["response"]["text"] == "включаю"
    assert mass.player_queues.cleared == [], (
        "простое «включи музыку» очередь НЕ чистит (resume)"
    )


def test_alice_vkluchi_muzyku_group_join() -> None:
    """«включи музыку» при играющем другом плеере (16.12, Universal Group
    Player): H подключается К ИГРАЮЩИМ — создаётся universal-группа [G, H],
    перенос очереди не выполняется."""
    mass = _mass()
    mass.players._players = {
        "p1": _FakePlayer("p1", "Душ-спикер"),
        "p2": _FakePlayer("p2", "Гараж-спикер", playback="playing"),
    }
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = asyncio.run(handle_alice(_envelope("включи музыку"), ctx))
    assert resp["response"]["text"] == "включаю"
    assert mass.players.created == [
        ("universal_group", "Гараж-спикер + Душ-спикер", ["p2", "p1"], True)
    ], "H подключён universal-группой к играющему G"
    assert mass.player_queues.transfers == [("p2", "ug1", None)], (
        "очередь G перенесена на группу — группа стартует у обоих"
    )
    assert mass.players.power_calls == [("ug1", True)], "fake power группе"


def test_alice_vykluchi_muzyku_ungroup() -> None:
    """«выключи музыку» при членстве в universal-группе (16.12): H исключается
    (остальные продолжают играть), затем стоп на H."""
    grp = _FakePlayer("ug1", "Группа", provider_id="universal_group",
                      group_members=["p1", "p2", "p3"])
    mass = _mass()
    mass.players._players = {
        "p1": _FakePlayer("p1", "Душ-спикер"),
        "p2": _FakePlayer("p2", "Гараж-спикер", playback="playing"),
        "ug1": grp,
    }
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = asyncio.run(handle_alice(_envelope("выключи музыку"), ctx))
    assert resp["response"]["text"] == "выключаю"
    assert grp.set_calls == [{"add": [], "remove": ["p1"]}], "H исключён из группы"
    assert mass.players.removed == [], "в группе остались ≥2 — группа живёт"
    assert mass.players.stop_calls == ["p1"]
    assert mass.players.play_calls == [], (
        "очереди у группы нет — resume не требуется"
    )
    assert mass.config.saved_player == [("ug1", {"group_members": ["p2", "p3"]})], (
        "выключенный плеер исключён и из статичного состава группы"
    )


def test_query_group_member_on() -> None:
    """УДЯ /query: член играющей universal-группы = on (Веранда-кейс 16.12:
    UPnP/DLNA-член с собственным idle играет поток группы)."""
    grp = _FakePlayer("ug1", "Группа", provider_id="universal_group",
                      group_members=["p1", "p2"])
    mass = _mass()
    mass.players._players = {
        "p1": _FakePlayer("p1", "Душ-спикер"),
        "p2": _FakePlayer("p2", "Гараж-спикер"),
        "ug1": grp,
    }
    mass.player_queues.queues = {
        "ug1": _FakeQueue(_FakeQueueItem("Personal Jesus", "Depeche Mode"),
                           items=1, state="playing"),
    }
    ctx = _ctx(mass)
    st = asyncio.run(ctx.get_state("Душ"))
    assert st["playback"] == "playing", (
        "член играющей universal-группы: УДЯ on=true"
    )
    st2 = asyncio.run(ctx.get_state("Гараж"))
    assert st2["playback"] == "playing", "p2 тоже член той же группы"


def test_alice_prefix_skaz_raz_stripped() -> None:
    """Слитное произношение: «скажи раз 2 …» — префикс активации срезается,
    команда выполняется (кейс владельца 15.12: «скажи раз 2 переключи
    музыку в душ» → «я не поняла команду»)."""
    mass = _mass()
    mass.players._players = {
        "p1": _FakePlayer("p1", "Душ-спикер", playback="playing"),
        "p2": _FakePlayer("p2", "Гараж-спикер", playback="idle"),
    }
    mass.player_queues.queue = _FakeQueue(_FakeQueueItem("Personal Jesus", "Depeche Mode"))
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = asyncio.run(handle_alice(_envelope("скажи раз 2 что играет"), ctx))
    assert resp["response"]["text"] == (
        "сейчас играет «Personal Jesus — Depeche Mode» (Душ-спикер)"
    ), "список играющих плееров: имя трека + имя плеера"
    resp = _run_with_bg(handle_alice(_envelope("скажи раз два переключи музыку в гараж"), ctx))
    assert resp["response"]["text"] == "Переключаю", "transfer в фоне, ответ сразу"
    assert mass.player_queues.transfers == [("p1", "p2", None)]


def test_whats_playing() -> None:
    """«что играет» — текст из очереди, префикс «MA: » убран для Алисы."""
    mass = _mass()
    mass.player_queues.queue = _FakeQueue(_FakeQueueItem("Personal Jesus", "Depeche Mode"))
    mass.players._players = {
        "p1": _FakePlayer("p1", "Душ-спикер", playback="playing"),
        "p2": _FakePlayer("p2", "Гараж-спикер"),
    }
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = asyncio.run(handle_alice(_envelope("что играет"), ctx))
    assert resp["response"]["text"] == (
        "сейчас играет «Personal Jesus — Depeche Mode» (Душ-спикер)"
    )


def test_volume_limit_set_and_query() -> None:
    """«установи лимит 40» → громкость 40; «какой лимит» → ответ громкостью
    (владелец 2026-12-12: установка и ответ — разные команды)."""
    mass = _mass()
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = asyncio.run(handle_alice(_envelope("установи лимит 40"), ctx))
    assert resp["response"]["text"] == "лимит громкости 40"
    assert mass.players.volume_calls == [("p1", 40)]
    resp = asyncio.run(handle_alice(_envelope("установи ограничение 70"), ctx))
    assert resp["response"]["text"] == "лимит громкости 70"
    assert mass.players.volume_calls == [("p1", 40), ("p1", 70)]
    # чтение: ответ = текущая громкость (лимит = громкость)
    mass.players._players["p1"].volume_level = 70
    resp = asyncio.run(handle_alice(_envelope("какой лимит"), ctx))
    assert resp["response"]["text"] == "громкость 70"
    resp = asyncio.run(handle_alice(_envelope("какое ограничение"), ctx))
    assert resp["response"]["text"] == "громкость 70"


async def _drain_bg() -> None:
    """Дождаться фоновых задач alice_bg_search (мгновенный ответ + работа в фоне)."""
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    if pending:
        await asyncio.gather(*pending)


def _run_with_bg(coro_main):
    """asyncio.run(handle_alice(...)) + drain фоновых задач."""

    async def _inner():
        resp = await coro_main
        await _drain_bg()
        return resp

    return asyncio.run(_inner())


def test_play_artist_top_tracks() -> None:
    """«включи Depeche Mode» → топ-треки артиста (дефолт «включи X» = артист)."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(
            artists=[_FakeArtist("Depeche Mode", "spotify://artist/dm")]
        ),
        top_by_id={("a1", "spotify"): [
            _FakeTrack("T1", "spotify://t1"), _FakeTrack("T2", "spotify://t2")
        ]},
    )
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = _run_with_bg(handle_alice(_envelope("включи Depeche Mode"), ctx))
    assert resp["response"]["text"] == "включаю Spotify", (
        "мгновенный ответ: поиск/включение в фоне (Яндекс не ждёт >5 с)"
    )
    assert mass.player_queues.played == [("p1", ["spotify://t1", "spotify://t2"])]


def test_play_artist_find_prefix() -> None:
    """«найди Depeche Mode» — единый поиск Excel: диск → фолбэк глобально,
    bare = исполнитель; играет uri артиста (первый результат)."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(
            artists=[_FakeArtist("Depeche Mode", "spotify://artist/dm")]
        ),
        top_by_id={("a1", "spotify"): [
            _FakeTrack("T1", "spotify://t1"), _FakeTrack("T2", "spotify://t2")
        ]},
    )
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = _run_with_bg(handle_alice(_envelope("найди Depeche Mode"), ctx))
    assert resp["response"]["text"] == "включаю файлы с диска", (
        "найди/диск — поиск по файлам: свой мгновенный ответ"
    )
    assert mass.player_queues.played == [("p1", "spotify://artist/dm")]
    providers = (mass.music.last_search_kwargs or {}).get("providers") or []
    assert set(providers) == {"filesystem_local", "filesystem_smb", "filesystem_nfs"}, (
        "шаг 1 — поиск только на дисках"
    )


def test_play_artist_find_empty_query() -> None:
    """«найди» без названия — подсказка, не ошибка."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(artists=[]),
    )
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = asyncio.run(handle_alice(_envelope("найди"), ctx))
    assert resp["response"]["text"] == "скажите, кого найти"
    assert mass.player_queues.played == []


def test_skill_transport_matches_local() -> None:
    """Единый набор со «Своими командами» (владелец 2026-12-12): дальше/назад/
    повтор/рандом/переключи — те же ma_api-вызовы. «Отдельно/Вместе» удалены
    (спецификация 2026-12-14) — навык отвечает «я не поняла команду»;
    «переключи сюда/в X» = ma_api.switch_here (transfer, auto_play=None)."""
    mass = _FakeMass([
        _FakePlayer("ap1", "HomePod2", playback="playing"),
        _FakePlayer("ap2", "JBL white", playback="playing"),
    ])
    ctx = _ctx(mass)
    ctx.provider._collect_rooms = lambda: {"Душ": "ap1", "Гараж": "ap2"}
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    checks = (
        ("дальше", "следующий трек"),
        ("назад", "предыдущий трек"),
        ("отдельно", "я не поняла команду"),
        ("вместе", "я не поняла команду"),
        ("повтор", "повтор включён"),
        ("рандом", "рандом включён"),
        ("переключи сюда", "Переключаю"),
        ("переключи музыку в гараж", "Переключаю"),
        ("переключи в гараж", "Переключаю"),
        ("переключи на гараж", "Переключаю"),
    )
    for phrase, expected in checks:
        resp = _run_with_bg(handle_alice(_envelope(phrase), ctx))
        assert resp["response"]["text"] == expected, phrase
    assert mass.players.next_calls == ["ap1"]
    assert mass.players.prev_calls == ["ap1"]
    assert mass.players.ungroup_calls == []
    assert mass.players.group_calls == []
    assert mass.player_queues.repeats == {"ap1": "all"}
    assert mass.player_queues.shuffles == {"ap1": True}
    assert mass.player_queues.transfers == [
        ("ap2", "ap1", None),   # переключи сюда
        ("ap1", "ap2", None),   # переключи музыку в гараж
        ("ap1", "ap2", None),   # переключи в гараж (алиас)
        ("ap1", "ap2", None),   # переключи на гараж (алиас)
    ]


def test_skill_radio_phrase() -> None:
    """«включи радио X» — radio_search_play (единый набор с /cmd radio_station)."""
    mass = _FakeMass([_FakePlayer("ap1", "HomePod2")])
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    calls: list[str] = []
    saved = alice_handler.ma_api.radio_search_play

    async def fake_radio(_mass, _pid, query):
        calls.append(query)
        return "Включаю радио «Дорожное»"

    alice_handler.ma_api.radio_search_play = fake_radio
    try:
        resp = asyncio.run(handle_alice(_envelope("включи радио Дорожное"), ctx))
    finally:
        alice_handler.ma_api.radio_search_play = saved
    # канал навыка шлёт команду в нижнем регистре (alice_handler:206 cmd.lower())
    assert resp["response"]["text"] == "Включаю радио «Дорожное»"
    assert calls == ["дорожное"]


def test_skill_radio_without_vkluchi() -> None:
    """«радио X» без «включи» — работает (Excel: «(включи) радио X»)."""
    mass = _FakeMass([_FakePlayer("ap1", "HomePod2")])
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    calls: list[str] = []
    saved = alice_handler.ma_api.radio_search_play

    async def fake_radio(_mass, _pid, query):
        calls.append(query)
        return "Включаю радио «Европа Плюс»"

    alice_handler.ma_api.radio_search_play = fake_radio
    try:
        resp = asyncio.run(handle_alice(_envelope("радио Европа Плюс"), ctx))
    finally:
        alice_handler.ma_api.radio_search_play = saved
    assert resp["response"]["text"] == "Включаю радио «Европа Плюс»"
    assert calls == ["европа плюс"]


def test_skill_favorite_without_vkluchi() -> None:
    """«избранное X» без «включи» — работает (Excel: «(включи) избранное X»)."""
    mass = _FakeMass([_FakePlayer("ap1", "HomePod2")])
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    calls: list[str] = []
    saved = alice_handler.ma_api.favorite_name_play

    async def fake_fav(_mass, _pid, query):
        calls.append(query)
        return "Включаю «Deep Space»"

    alice_handler.ma_api.favorite_name_play = fake_fav
    try:
        resp = asyncio.run(handle_alice(_envelope("избранное deep space"), ctx))
    finally:
        alice_handler.ma_api.favorite_name_play = saved
    assert resp["response"]["text"] == "Включаю «Deep Space»"
    assert calls == ["deep space"]


def test_volume_limit_gromkost_variant() -> None:
    """«(установи) громкость N» — вариант «(громкости)» из Excel таблицы."""
    mass = _mass()
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = asyncio.run(handle_alice(_envelope("установи громкость 55"), ctx))
    assert resp["response"]["text"] == "лимит громкости 55"
    assert mass.players.volume_calls == [("p1", 55)]
    resp = asyncio.run(handle_alice(_envelope("громкость 30"), ctx))
    assert resp["response"]["text"] == "лимит громкости 30"
    assert mass.players.volume_calls == [("p1", 55), ("p1", 30)]


def test_play_find_file_on_disk() -> None:
    """«найди файл на диске X» (пункт 3 бэклога) → файловый трек; ветка
    разбирается РАНЬШЕ generic «найди» (иначе «файл» уш бы в артист-поиск)."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(
            tracks=[_FakeTrack("demo.mp3", "filesystem_local/track/1")]
        ),
    )
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = _run_with_bg(handle_alice(_envelope("найди файл на диске demo.mp3"), ctx))
    assert resp["response"]["text"] == "включаю файлы с диска"
    assert mass.player_queues.played == [("p1", "filesystem_local/track/1")]


def test_play_find_file_empty_query() -> None:
    """«найди файлы на диске» без названия — подсказка."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(tracks=[]),
    )
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = asyncio.run(handle_alice(_envelope("найди файлы на диске"), ctx))
    assert resp["response"]["text"] == "скажите, какой файл найти"
    assert mass.player_queues.played == []


def test_play_artist_skips_dead_provider() -> None:
    """«включи X» (фолбэк пункта 1): первый кандидат с мёртвым маппингом
    (Spotify выкл, available=False) пропускается — играет второй, живой."""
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
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = _run_with_bg(handle_alice(_envelope("включи Depeche Mode"), ctx))
    assert resp["response"]["text"] == "включаю Spotify"
    assert mass.player_queues.played == [("p1", ["yandex://t1"])]


def test_play_artist_all_dead_not_found() -> None:
    """«включи X»: все кандидаты мёртвы → «не нашла артиста», без play_media."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(artists=[
            _FakeArtist("Old Lib", "library://artist/x", item_id="a0",
                        mappings=[_FakeMapping("spotify--4wy8ABSF", available=False)]),
        ]),
        top_by_id={},
    )
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = _run_with_bg(handle_alice(_envelope("включи Depeche Mode"), ctx))
    # канал навыка шлёт команду в нижнем регистре (alice_handler:206 cmd.lower())
    assert resp["response"]["text"] == "включаю Spotify"
    assert mass.player_queues.played == []  # фон: «не нашла артиста» только в лог


def test_play_album() -> None:
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(
            albums=[_FakeTrack("Music for the Masses", "spotify://album/mftm")]
        ),
    )
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = _run_with_bg(handle_alice(_envelope("включи альбом Music for the Masses"), ctx))
    assert resp["response"]["text"] == "включаю Spotify"
    assert mass.player_queues.played == [("p1", "spotify://album/mftm")]


def test_play_favorite_channel() -> None:
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        favorites={"radios": [_FakeTrack("Европа Плюс", "radio://europa")]},
    )
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = _run_with_bg(handle_alice(_envelope("включи канал Европа"), ctx))
    assert resp["response"]["text"] == "Европа Плюс", "радио: только название"
    assert mass.player_queues.played == [("p1", "radio://europa")]


def test_remote_and_file_fallback() -> None:
    """Ветки-отказы удалены (владелец 2026-12-12): «где пульт» → стандартный
    fallback «я не поняла команду»; «включи файл X» → общий путь «включи X»
    (в фейке пустой поиск → «не нашла артиста»)."""
    mass = _FakeMass(
        [_FakePlayer("p1", "Душ-спикер"), _FakePlayer("p2", "Гараж-спикер")],
        search_results=_FakeResults(artists=[]),
    )
    ctx = _ctx(mass)
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    remote = asyncio.run(handle_alice(_envelope("где пульт"), ctx))
    assert remote["response"]["text"] == "я не поняла команду"
    file = _run_with_bg(handle_alice(_envelope("включи файл блюз"), ctx))
    assert file["response"]["text"] == "включаю Spotify"


def test_unknown_command() -> None:
    ctx = _ctx(_mass())
    asyncio.run(handle_alice(_envelope("это комната Душ"), ctx))
    resp = asyncio.run(handle_alice(_envelope("свари суп"), ctx))
    assert resp["response"]["text"] == "я не поняла команду"


def test_fallback_on_error() -> None:
    """Исключение в обработке → запасной текст (не None → нет client timeout)."""

    class _BoomCtx:
        provider = None
        mass = None

        @property
        def rooms(self):
            raise RuntimeError("boom")

    resp = asyncio.run(handle_alice(_envelope("это комната Душ"), _BoomCtx()))
    assert resp["response"]["text"] == "произошла ошибка, попробуйте позже"
    assert resp["correlationId"] == "c1" and resp["version"] == "1.0"


def test_yandex_handler_routes_alice() -> None:
    """yandex_handler.handle_envelope: /alice → формат Диалогов, /v1.0 → УДЯ."""
    ctx = _ctx(_mass())
    resp = asyncio.run(yandex_handler.handle_envelope(_envelope("помощь"), ctx))
    assert "response" in resp and resp["version"] == "1.0"
    udya = asyncio.run(yandex_handler.handle_envelope({
        "correlationId": "c2",
        "request": {"method": "GET", "path": "/v1.0/user/devices",
                    "headers": "", "body": "{}"},
    }, ctx))
    assert "payload" in udya and udya["correlationId"] == "c2"


def test_alice_route_not_caught_by_unlink() -> None:
    """Путь /alice/… не проваливается в УДЯ-ветку unlink."""
    env = _envelope("помощь")
    env["request"]["path"] = "/alice/unlink-similar"
    resp = asyncio.run(yandex_handler.handle_envelope(env, _ctx(_mass())))
    assert "response" in resp  # отвечает навык, а не unlink-ветка


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print(f"OK: {len(tests)} тестов навыка «Раз Два» (alice_handler.py) прошли")




