"""Тесты правил «включи/выключи музыку» v3 с Universal Group Player (ma_api).

Спецификация владельца 16.12.2026:
- включи музыку: другой играющий G (протокол неважен) → H подключается
  К ИГРАЮЩИМ universal-группой (создать/расширить; UGP недоступен — фолбэк
  перенос очереди); нет играющих → своя очередь (play) или первое
  из избранного, если очередь пуста;
- выключи музыку: H выходит из группы (остальные продолжают играть;
  группа из <2 членов удаляется) + стоп; синхрогруппа — cmd_ungroup.
Модуль грузится по файлу вне MA-окружения (приём tests/test_alice_handler.py).
Запуск: python3 tests/test_music_group.py  (или pytest)
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "yandex_bridge"))  # from config import ... (standalone)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, BASE / "yandex_bridge" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # обязателен для fallback-импортов
    spec.loader.exec_module(module)
    return module


ma_api = _load("ma_api")


class _State:
    def __init__(self, value: str) -> None:
        self.value = value


class _FakePlayer:
    """Плеер MA: обычный или universal_group (group_members + set_members)."""

    def __init__(self, pid: str, name: str, playback: str = "idle",
                 available: bool = True, provider_id: str = "airplay",
                 group_members: list[str] | None = None) -> None:
        self.player_id = pid
        self.name = name
        self.available = available
        self.provider_id = provider_id
        self.group_members = list(group_members or [])
        self.playback_state = _State(playback)
        self.set_calls: list[dict] = []

    async def set_members(self, player_ids_to_add=None,
                          player_ids_to_remove=None) -> None:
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


class _FakeRadio:
    def __init__(self, name: str, uri: str) -> None:
        self.name = name
        self.uri = uri


class _FakeRadios:
    def __init__(self, items: list[_FakeRadio]) -> None:
        self._items = items

    async def library_items(self, favorite=None, **kwargs):
        return list(self._items)


class _FakeQueue:
    """items — int, как в MA 2.x (регрессия items:int); state — перечисление."""

    def __init__(self, items: int = 0, state: str = "idle",
                 current_item=None) -> None:
        self.items = items
        self.state = _State(state)
        self.current_item = current_item


class _FakeQueues:
    def __init__(self, queues: dict[str, _FakeQueue] | None = None) -> None:
        self._queues = dict(queues or {})
        self.transfers: list[tuple[str, str, object]] = []
        self.played: list[tuple[str, object]] = []
        self.cleared: list[str] = []

    def get_active_queue(self, pid: str):  # СИНХРОННЫЙ, как в MA
        return self._queues.get(pid)

    async def transfer_queue(self, source: str, target: str, auto_play=None) -> None:
        self.transfers.append((source, target, auto_play))

    async def play_media(self, queue_id: str, media, option=None) -> None:
        self.played.append((queue_id, media))

    def clear(self, queue_id: str, skip_stop: bool = False) -> None:
        self.cleared.append(queue_id)


class _FakePlayers:
    def __init__(self, players: list[_FakePlayer]) -> None:
        self._players = {p.player_id: p for p in players}
        self.play_calls: list[str] = []
        self.stop_calls: list[str] = []
        self.ungroup_calls: list[str] = []
        self.power_calls: list[tuple[str, bool]] = []
        self.created: list[tuple] = []
        self.removed: list[str] = []
        self.fail_create = False  # имитация «UGP не установлен»

    def all_players(self) -> list[_FakePlayer]:
        return list(self._players.values())

    def get_player(self, pid: str):
        return self._players.get(pid)

    async def cmd_play(self, pid: str) -> None:
        self.play_calls.append(pid)

    async def cmd_stop(self, pid: str) -> None:
        self.stop_calls.append(pid)

    async def cmd_ungroup(self, pid: str) -> None:
        self.ungroup_calls.append(pid)

    async def cmd_power(self, pid: str, powered: bool) -> None:
        self.power_calls.append((pid, powered))

    async def create_group_player(self, provider: str, name: str,
                                  members: list[str], dynamic: bool = True):
        if self.fail_create:
            raise RuntimeError("no universal_group provider")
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


class _FakeConfig:
    def __init__(self) -> None:
        self.saved: list[tuple[str, dict]] = []

    async def save_player_config(self, player_id: str, values: dict) -> None:
        self.saved.append((player_id, dict(values)))


class _FakeMass:
    def __init__(self, players: list[_FakePlayer],
                 queues: dict[str, _FakeQueue] | None = None,
                 radios: list[_FakeRadio] | None = None) -> None:
        self.players = _FakePlayers(players)
        self.player_queues = _FakeQueues(queues)
        self.music = type("M", (), {})()
        self.music.radios = _FakeRadios(radios or [])
        self.config = _FakeConfig()


# --- включи музыку -------------------------------------------------------------


def test_on_other_playing_creates_universal_group() -> None:
    """Правило 1: G играет (airplay), H (dlna) нет → universal-группа [G, H]."""
    m = _FakeMass([
        _FakePlayer("pG", "Гостиная", playback="playing", provider_id="airplay"),
        _FakePlayer("pH", "Душ", playback="idle", provider_id="dlna"),
    ])
    ok = asyncio.run(ma_api.music_on(m, "pH"))
    assert ok is True
    assert m.players.created == [
        ("universal_group", "Гостиная + Душ", ["pG", "pH"], True)
    ]
    assert m.player_queues.transfers == [("pG", "ug1", None)], (
        "очередь G перенесена на группу: группа стартует у всех членов"
    )
    assert m.players.play_calls == [], "своя очередь не запускается"
    assert m.players.power_calls == [("ug1", True)], (
        "fake power группе: idle-grace не распустит её"
    )


def test_on_other_playing_extends_existing_group() -> None:
    """Правило 1: universal-группа с G уже есть → H добавляется членом."""
    grp = _FakePlayer("ug1", "Гостиная + Веранда", provider_id="universal_group",
                      group_members=["pG"])
    m = _FakeMass([
        _FakePlayer("pG", "Гостиная", playback="playing"),
        grp,
        _FakePlayer("pH", "Душ", provider_id="dlna"),
    ])
    ok = asyncio.run(ma_api.music_on(m, "pH"))
    assert ok is True
    assert grp.set_calls == [{"add": ["pH"], "remove": []}]
    assert m.players.created == []
    assert m.player_queues.transfers == [("pG", "ug1", None)], (
        "группа молчала (G играл своим плеером) → очередь G на группу"
    )
    assert m.config.saved == [("ug1", {"group_members": ["pG", "pH"]})], (
        "статичный состав группы дополнен (иначе idle откатит состав)"
    )
    assert m.players.power_calls == [("ug1", True)], "fake power группе"


def test_on_existing_playing_group_no_transfer() -> None:
    """Группа УЖЕ играет (своя сессия) → только добавить H, без переноса."""
    grp = _FakePlayer("ug1", "Гостиная + Веранда", provider_id="universal_group",
                      group_members=["pG"])
    m = _FakeMass(
        [
            _FakePlayer("pG", "Гостиная", playback="idle"),
            grp,
            _FakePlayer("pH", "Душ"),
        ],
        queues={"ug1": _FakeQueue(items=2, state="playing")},
    )
    ok = asyncio.run(ma_api.music_on(m, "pH"))
    assert ok is True
    assert grp.set_calls == [{"add": ["pH"], "remove": []}]
    assert m.player_queues.transfers == [], "сессия группы идёт — не трогаем"
    assert m.config.saved == [("ug1", {"group_members": ["pG", "pH"]})], (
        "статичный состав дополнен и при живой сессии"
    )
    assert m.players.power_calls == [("ug1", True)], "fake power группе"


def test_on_group_player_playing_extends_it() -> None:
    """Правило 1: играет сам universal-групп плеер → H добавляется в него."""
    grp = _FakePlayer("ug1", "Гостиная", playback="playing",
                      provider_id="universal_group", group_members=["pG"])
    m = _FakeMass([grp, _FakePlayer("pH", "Душ")])
    ok = asyncio.run(ma_api.music_on(m, "pH"))
    assert ok is True
    assert grp.set_calls == [{"add": ["pH"], "remove": []}]
    assert m.players.created == []
    assert m.player_queues.transfers == [], "играющая группа — без переноса"
    assert m.players.power_calls == [("ug1", True)], "fake power группе"


def test_on_ugp_missing_solo_play_group_untouched() -> None:
    """UGP не установлен → автономное включение H, очередь группы не трогаем."""
    m = _FakeMass([
        _FakePlayer("pG", "Гостиная", playback="playing"),
        _FakePlayer("pH", "Душ"),
    ])
    m.players.fail_create = True
    ok = asyncio.run(ma_api.music_on(m, "pH"))
    assert ok is True
    assert m.player_queues.transfers == [], (
        "перенос очереди убивал играющую группу — больше не делаем"
    )
    assert m.players.play_calls == ["pH"], "автономное включение H (избранное пусто)"


def test_on_join_fails_solo_play_group_intact() -> None:
    """Подключение сломанного плеера к группе не удалось (AirPlay down):
    группа с G не затрагивается, H включается автономно."""

    class _BrokenGrp(_FakePlayer):
        async def set_members(self, player_ids_to_add=None,
                              player_ids_to_remove=None) -> None:
            raise RuntimeError("Playback failed to start")

    grp = _BrokenGrp("ug1", "Гостиная + Веранда", provider_id="universal_group",
                     group_members=["pG"])
    m = _FakeMass([
        _FakePlayer("pG", "Гостиная", playback="playing"),
        grp,
        _FakePlayer("pH", "Улица"),
    ])
    ok = asyncio.run(ma_api.music_on(m, "pH"))
    assert ok is True
    assert m.player_queues.transfers == [], (
        "кейс 16.12 12:10: перенос очереди группы на сломанную Улицу убивал группу"
    )
    assert grp.group_members == ["pG"], "группа не изменилась"
    assert m.players.play_calls == ["pH"], "H включается автономно"
    assert m.players.power_calls == [], "группы нет — power не вызывается"


def test_on_idle_empty_queue_plays_first_favorite() -> None:
    """Правило 2: никто не играет, очередь H пуста → ПЕРВАЯ запись избранного."""
    m = _FakeMass(
        [_FakePlayer("pH", "Душ")],
        radios=[_FakeRadio("Radio Paradise", "radio://rp")],
    )
    ok = asyncio.run(ma_api.music_on(m, "pH"))
    assert ok is True
    assert m.player_queues.played == [("pH", "radio://rp")], "избранное №1"
    assert m.players.created == [] and m.players.play_calls == []


def test_on_idle_nonempty_queue_resumes() -> None:
    """Правило 3: никто не играет, очередь H не пуста → просто play (resume)."""
    m = _FakeMass(
        [_FakePlayer("pH", "Душ")],
        queues={"pH": _FakeQueue(items=3, state="paused",
                                 current_item="track")},
    )
    ok = asyncio.run(ma_api.music_on(m, "pH"))
    assert ok is True
    assert m.players.play_calls == ["pH"], "продолжить свою очередь"
    assert m.player_queues.played == [] and m.players.created == []


def test_on_idle_queue_empty_no_favorites_falls_back_to_play() -> None:
    """Очередь пуста и избранного нет → обычный play (не молчание)."""
    m = _FakeMass([_FakePlayer("pH", "Душ")], radios=[])
    ok = asyncio.run(ma_api.music_on(m, "pH"))
    assert ok is True
    assert m.players.play_calls == ["pH"]


# --- выключи музыку ------------------------------------------------------------


def test_off_member_removed_group_survives() -> None:
    """H в universal-группе из 3 → выход set_members, группа живёт, стоп H."""
    grp = _FakePlayer("ug1", "Гостиная + Душ", provider_id="universal_group",
                      group_members=["pG", "pH", "pX"])
    m = _FakeMass([grp, _FakePlayer("pH", "Душ")])
    ok = asyncio.run(ma_api.music_off(m, "pH"))
    assert ok is True
    assert grp.set_calls == [{"add": [], "remove": ["pH"]}]
    assert grp.group_members == ["pG", "pX"], "остальные продолжают играть"
    assert m.players.removed == [] and m.players.stop_calls == ["pH"]
    assert m.config.saved == [("ug1", {"group_members": ["pG", "pX"]})], (
        "выключенный плеер исключён и из статичного состава "
        "(иначе idle откатит состав и он «вернётся»)"
    )
    assert m.players.play_calls == [], (
        "нет очереди у группы — resume не нужен"
    )


def test_off_last_but_one_removes_group() -> None:
    """H в universal-группе из 2 → после выхода остался 1 → группа удаляется."""
    grp = _FakePlayer("ug1", "Гостиная + Душ", provider_id="universal_group",
                      group_members=["pG", "pH"])
    m = _FakeMass(
        [grp, _FakePlayer("pH", "Душ")],
        queues={"ug1": _FakeQueue(items=2, state="playing")},
    )
    ok = asyncio.run(ma_api.music_off(m, "pH"))
    assert ok is True
    assert m.player_queues.transfers == [("ug1", "pG", None)], (
        "очередь группы возвращена оставшемуся — он продолжит играть"
    )
    assert m.players.removed == ["ug1"], "группа из одного не нужна"
    assert m.players.stop_calls == ["pH"]
    assert m.config.saved == [], "группа удалена — конфиг не пишем"


def test_off_resume_replays_group_current_item() -> None:
    """Выход члена обрывает UGP-поток → сессия группы пересобирается
    перезапуском текущего элемента очереди (как переключение канала)."""
    grp = _FakePlayer("ug1", "Grp", provider_id="universal_group",
                      group_members=["pG", "pH", "pX"])
    m = _FakeMass(
        [grp, _FakePlayer("pH", "Душ")],
        queues={"ug1": _FakeQueue(
            items=1, state="playing",
            current_item=type("CI", (), {"uri": "library://radio/57"})(),
        )},
    )
    ok = asyncio.run(ma_api.music_off(m, "pH"))
    assert ok is True
    assert grp.set_calls == [{"add": [], "remove": ["pH"]}]
    assert m.player_queues.played == [("ug1", "library://radio/57")], (
        "сессия группы пересобрана перезапуском текущего элемента"
    )
    assert m.players.play_calls == [], "cmd_play не нужен (play_media надёжнее)"
    assert m.players.power_calls == [("ug1", True)], "fake power перед resume"
    assert m.players.removed == [], "остались ≥2 — группа живёт"


def test_off_not_grouped_ungroup_then_stop() -> None:
    """H не в universal-группе: cmd_ungroup (синхро/не в группе) + стоп."""
    m = _FakeMass([_FakePlayer("pH", "Душ", playback="playing")])
    ok = asyncio.run(ma_api.music_off(m, "pH"))
    assert ok is True
    assert m.players.ungroup_calls == ["pH"]
    assert m.players.stop_calls == ["pH"]
    assert m.players.removed == []


# --- play_media: прямое включение на играющей группе ----------------------------


def test_play_media_redirects_to_playing_group() -> None:
    """«Канал 2» в члене играющей группы → медиа на ГРУППОВОМ плеере."""
    grp = _FakePlayer("ug1", "Grp", provider_id="universal_group",
                      group_members=["pG", "pH"])
    m = _FakeMass(
        [grp, _FakePlayer("pH", "Душ")],
        queues={"ug1": _FakeQueue(items=1, state="playing")},
    )
    ok = asyncio.run(ma_api.play_media(m, "pH", "radio://rp"))
    assert ok is True
    assert m.player_queues.played == [("ug1", "radio://rp")], (
        "медиа включается на группе — услышат все члены"
    )
    assert m.player_queues.cleared == [], (
        "очередь группы НЕ чистится: clear стопит сессию → idle-grace"
    )
    assert m.players.power_calls == [("ug1", True)], "fake power группе"


def test_play_media_no_redirect_when_group_idle() -> None:
    """Группа молчит → включение на самом плеере (без захвата группы)."""
    grp = _FakePlayer("ug1", "Grp", provider_id="universal_group",
                      group_members=["pG", "pH"])
    m = _FakeMass([grp, _FakePlayer("pH", "Душ")])
    ok = asyncio.run(ma_api.play_media(m, "pH", "radio://rp"))
    assert ok is True
    assert m.player_queues.played == [("pH", "radio://rp")]


def test_play_media_no_redirect_not_member() -> None:
    """Плеер не в группе → включение на самом плеере."""
    grp = _FakePlayer("ug1", "Grp", provider_id="universal_group",
                      group_members=["pG"])
    m = _FakeMass(
        [grp, _FakePlayer("pH", "Душ")],
        queues={"ug1": _FakeQueue(items=1, state="playing")},
    )
    ok = asyncio.run(ma_api.play_media(m, "pH", "radio://rp"))
    assert ok is True
    assert m.player_queues.played == [("pH", "radio://rp")]


# --- УДЯ on для члена играющей группы ------------------------------------------


def test_ugp_playing_for_member() -> None:
    """УДЯ on=true: член играющей universal-группы (Веранда-кейс 16.12)."""
    grp = _FakePlayer("ug1", "Grp", provider_id="universal_group",
                      group_members=["pG", "pH"])
    m = _FakeMass(
        [grp, _FakePlayer("pH", "Душ")],
        queues={"ug1": _FakeQueue(items=1, state="playing")},
    )
    assert ma_api.universal_group_playing_for(m, "pH") is True


def test_ugp_playing_for_not_member() -> None:
    """Не член группы → on по собственному состоянию (False)."""
    grp = _FakePlayer("ug1", "Grp", provider_id="universal_group",
                      group_members=["pG"])
    m = _FakeMass(
        [grp, _FakePlayer("pH", "Душ")],
        queues={"ug1": _FakeQueue(items=1, state="playing")},
    )
    assert ma_api.universal_group_playing_for(m, "pH") is False


def test_ugp_playing_false_when_group_idle() -> None:
    """Группа не играет → False (член не «включён»)."""
    grp = _FakePlayer("ug1", "Grp", provider_id="universal_group",
                      group_members=["pG", "pH"])
    m = _FakeMass([grp, _FakePlayer("pH", "Душ")])
    assert ma_api.universal_group_playing_for(m, "pH") is False


def test_ugp_playing_false_for_group_itself() -> None:
    """Сам групповой плеер → False (у него своё состояние)."""
    grp = _FakePlayer("ug1", "Grp", playback="playing",
                      provider_id="universal_group", group_members=["pG"])
    m = _FakeMass([grp])
    assert ma_api.universal_group_playing_for(m, "ug1") is False


if __name__ == "__main__":
    import inspect

    failed = 0
    for nm, fn in sorted(globals().items()):
        if nm.startswith("test_") and inspect.isfunction(fn):
            try:
                fn()
                print(f"OK {nm}")
            except AssertionError as exc:
                failed += 1
                print(f"FAIL {nm}: {exc}")
    raise SystemExit(1 if failed else 0)

