"""Тесты шедуллера неактивных групп: ma_api.dissolve_idle_groups (21.12).

Политика владельца: паузу НЕ трогаем; группа разбирается только если
групповой плеер и ВСЕ члены idle/stopped. Лок команд: commands_running
пока выполняется команда моста (см. backlog «Шедуллер разбора
неактивных групп»). Запуск: python3 tests/test_idle_dissolve.py
"""
import asyncio
import importlib.util
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
BRIDGE = BASE / "yandex_bridge"
sys.path.insert(0, str(BRIDGE))  # from config/timevol import … (standalone-режим)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, BRIDGE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # обязателен для fallback-импортов ma_api
    spec.loader.exec_module(module)
    return module


ma_api = _load("ma_api")


class _State:
    """playback_state-заглушка: enum-совместимая (.value)."""

    def __init__(self, value: str) -> None:
        self.value = value


class _FakePlayer:
    def __init__(
        self, pid: str, name: str, provider: str = "", members=None, state: str = "idle"
    ) -> None:
        self.player_id = pid
        self.name = name
        self.provider_id = provider
        self.available = True
        self.playback_state = _State(state)
        self.group_members = list(members or [])
        self.synced_to = None


class _FakePlayers:
    def __init__(self, players: list) -> None:
        self._players = players
        self.removed: list[str] = []

    def all_players(self) -> list:
        return self._players

    def get_player(self, pid: str):
        for p in self._players:
            if p.player_id == pid:
                return p
        return None

    async def remove_group_player(self, pid: str) -> None:
        self.removed.append(pid)


class _FakeMass:
    def __init__(self, players: list) -> None:
        self.players = _FakePlayers(players)
        self.player_queues = type("Q", (), {"get_active_queue": staticmethod(lambda pid: None)})


def test_idle_group_dissolved() -> None:
    """Группа idle, все члены stopped/idle → разобрана."""
    grp = _FakePlayer("grp1", "Спальня + Гостиная", provider="universal_group",
                      members=["sp", "gos"])
    sp = _FakePlayer("sp", "HomePod3", state="idle")
    gos = _FakePlayer("gos", "HomePod1", state="idle")
    mass = _FakeMass([grp, sp, gos])
    dissolved = asyncio.run(ma_api.dissolve_idle_groups(mass))
    assert dissolved == ["Спальня + Гостиная"], dissolved
    assert mass.players.removed == ["grp1"]


def test_playing_group_not_dissolved() -> None:
    """Группа играет → не трогаем."""
    grp = _FakePlayer("grp1", "Спальня + Гостиная", provider="universal_group",
                      members=["sp", "gos"], state="playing")
    sp = _FakePlayer("sp", "HomePod3", state="playing")
    gos = _FakePlayer("gos", "HomePod1", state="playing")
    mass = _FakeMass([grp, sp, gos])
    dissolved = asyncio.run(ma_api.dissolve_idle_groups(mass))
    assert dissolved == []
    assert mass.players.removed == []


def test_paused_member_skips() -> None:
    """Паузированный член группы → группу не разбираем (решение владельца)."""
    grp = _FakePlayer("grp1", "Спальня + Гостиная", provider="universal_group",
                      members=["sp", "gos"], state="idle")
    sp = _FakePlayer("sp", "HomePod3", state="paused")
    gos = _FakePlayer("gos", "HomePod1", state="idle")
    mass = _FakeMass([grp, sp, gos])
    dissolved = asyncio.run(ma_api.dissolve_idle_groups(mass))
    assert dissolved == []
    assert mass.players.removed == []


def test_paused_group_skips() -> None:
    """Групповой плеер на паузе → не трогаем (resume сохраняется)."""
    grp = _FakePlayer("grp1", "Спальня + Гостиная", provider="universal_group",
                      members=["sp", "gos"], state="paused")
    sp = _FakePlayer("sp", "HomePod3", state="idle")
    gos = _FakePlayer("gos", "HomePod1", state="idle")
    mass = _FakeMass([grp, sp, gos])
    dissolved = asyncio.run(ma_api.dissolve_idle_groups(mass))
    assert dissolved == []


def test_non_universal_groups_untouched() -> None:
    """Синхрогруппа (не universal_group) шедуллером не разбирается."""
    sync_grp = _FakePlayer("sync1", "Sync group", provider="sync_group",
                           members=["a", "b"], state="idle")
    a = _FakePlayer("a", "A", state="idle")
    b = _FakePlayer("b", "B", state="idle")
    mass = _FakeMass([sync_grp, a, b])
    dissolved = asyncio.run(ma_api.dissolve_idle_groups(mass))
    assert dissolved == []
    assert mass.players.removed == []


def test_commands_running_flag() -> None:
    """Лок: begin/end ведут счётчик активных команд."""
    assert not ma_api.commands_running()
    ma_api.cmd_begin()
    assert ma_api.commands_running()
    ma_api.cmd_begin()
    ma_api.cmd_end()
    assert ma_api.commands_running()  # вторая команда ещё выполняется
    ma_api.cmd_end()
    assert not ma_api.commands_running()


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print(f"OK: {len(tests)} тестов dissolve_idle прошли")
