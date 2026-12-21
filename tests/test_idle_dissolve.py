import asyncio
import importlib.util
import json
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
    def __init__(self, pid, name, provider="", members=None, state="idle"):
        self.player_id = pid
        self.name = name
        self.provider_id = provider
        self.available = True
        self.playback_state = _State(state)
        self.group_members = list(members or [])
        self.synced_to = None


class _FakeConfig:
    """RAW-хранилище конфига MA (get/set_raw_provider_config_value)."""

    def __init__(self) -> None:
        self.raw = {}

    def get_raw_provider_config_value(self, instance_id, key, default=None):
        return self.raw.get(key, default)

    def set_raw_provider_config_value(self, instance_id, key, value):
        self.raw[key] = value


class _FakeProvider:
    instance_id = "inst-test"


class _FakePlayers:
    def __init__(self, players):
        self._players = players
        self.removed = []

    def all_players(self):
        return self._players

    def get_player(self, pid):
        for p in self._players:
            if p.player_id == pid:
                return p
        return None

    async def remove_group_player(self, pid):
        self.removed.append(pid)


class _FakeMass:
    def __init__(self, players):
        self.players = _FakePlayers(players)
        self.config = _FakeConfig()


def _register(mass, pid):
    """Зарегистрировать группу как созданную мостом (RAW bridge_groups)."""
    mass.config.set_raw_provider_config_value(
        "inst-test", "bridge_groups", json.dumps([pid])
    )


def test_idle_bridge_group_dissolved():
    """Группа моста idle, все члены idle → разобрана и убрана из реестра."""
    grp = _FakePlayer("grp1", "Спальня + Гостиная", provider="universal_group",
                      members=["sp", "gos"])
    sp = _FakePlayer("sp", "HomePod3", state="idle")
    gos = _FakePlayer("gos", "HomePod1", state="idle")
    mass = _FakeMass([grp, sp, gos])
    _register(mass, "grp1")
    dissolved = asyncio.run(ma_api.dissolve_idle_groups(mass, _FakeProvider()))
    assert dissolved == ["Спальня + Гостиная"], dissolved
    assert mass.players.removed == ["grp1"]
    raw = mass.config.get_raw_provider_config_value("inst-test", "bridge_groups")
    assert json.loads(raw) == []  # реестр очищен


def test_user_group_untouched():
    """КЛЮЧЕВОЙ КЕЙС (hold v1.0.2): группа, созданная пользователем вручную,
    шедуллером не разбирается — даже если она idle."""
    grp = _FakePlayer("usr1", "Гостиная + Душ + Спальня", provider="universal_group",
                      members=["hp1", "hp2", "hp3"])
    members = [_FakePlayer(f"hp{i}", f"HomePod{i}", state="idle") for i in (1, 2, 3)]
    mass = _FakeMass([grp] + members)
    dissolved = asyncio.run(ma_api.dissolve_idle_groups(mass, _FakeProvider()))
    assert dissolved == []
    assert mass.players.removed == []


def test_playing_bridge_group_untouched():
    """Группа моста играет → не трогаем."""
    grp = _FakePlayer("grp1", "Спальня + Гостиная", provider="universal_group",
                      members=["sp", "gos"], state="playing")
    sp = _FakePlayer("sp", "HomePod3", state="playing")
    gos = _FakePlayer("gos", "HomePod1", state="playing")
    mass = _FakeMass([grp, sp, gos])
    _register(mass, "grp1")
    dissolved = asyncio.run(ma_api.dissolve_idle_groups(mass, _FakeProvider()))
    assert dissolved == []
    assert mass.players.removed == []


def test_paused_member_skips():
    """Паузированный член группы → группу не разбираем (решение владельца)."""
    grp = _FakePlayer("grp1", "Спальня + Гостиная", provider="universal_group",
                      members=["sp", "gos"])
    sp = _FakePlayer("sp", "HomePod3", state="paused")
    gos = _FakePlayer("gos", "HomePod1", state="idle")
    mass = _FakeMass([grp, sp, gos])
    _register(mass, "grp1")
    dissolved = asyncio.run(ma_api.dissolve_idle_groups(mass, _FakeProvider()))
    assert dissolved == []
    assert mass.players.removed == []


def test_paused_group_skips():
    """Групповой плеер на паузе → не трогаем (resume сохраняется)."""
    grp = _FakePlayer("grp1", "Спальня + Гостиная", provider="universal_group",
                      members=["sp", "gos"], state="paused")
    sp = _FakePlayer("sp", "HomePod3", state="idle")
    gos = _FakePlayer("gos", "HomePod1", state="idle")
    mass = _FakeMass([grp, sp, gos])
    _register(mass, "grp1")
    dissolved = asyncio.run(ma_api.dissolve_idle_groups(mass, _FakeProvider()))
    assert dissolved == []
    assert mass.players.removed == []


def test_no_provider_no_registry_noop():
    """Без провайдера/реестра — пустой результат, ничего не удаляется."""
    grp = _FakePlayer("grp1", "Группа", provider="universal_group",
                      members=["a"], state="idle")
    mass = _FakeMass([grp])
    dissolved = asyncio.run(ma_api.dissolve_idle_groups(mass, None))
    assert dissolved == []
    assert mass.players.removed == []


def test_commands_running_flag():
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
