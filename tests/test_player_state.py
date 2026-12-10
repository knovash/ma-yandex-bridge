"""Тесты player_state: playback через player.playback_state.value (НЕ устаревший .state).

Регрессия «плеер играет, а в УДЯ выключен»: ma_api.player_state читал устаревший
player.state (repr Player-объекта) → playback никогда != "playing" → УДЯ query
всегда on=false. Дополнительно: follower синхрогруппы (synced_to) считается
играющим, если играет лидер (после group() follower может не получить свой PLAYING).
Запуск: python3 tests/test_player_state.py  (или pytest)

ma_api.py грузится по файлу (без импорта пакета), чтобы тест работал вне
MA-окружения: модуль самодостаточен (только stdlib + TYPE_CHECKING).
"""

from __future__ import annotations

import enum
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "ma_api", Path(__file__).resolve().parent.parent / "yandex_bridge" / "ma_api.py"
)
ma_api = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ma_api)

player_state = ma_api.player_state


class _PlaybackState(enum.Enum):
    PLAYING = "playing"
    PAUSED = "paused"
    IDLE = "idle"


class _FakePlayer:
    def __init__(
        self,
        pid: str,
        playback_state: _PlaybackState = _PlaybackState.IDLE,
        synced_to: str | None = None,
        volume_level: int = 30,
        available: bool = True,
    ) -> None:
        self.player_id = pid
        self.playback_state = playback_state
        self.synced_to = synced_to
        self.volume_level = volume_level
        self.available = available


class _FakePlayers:
    def __init__(self, players: dict[str, _FakePlayer]) -> None:
        self._players = players

    def get_player(self, pid: str):
        return self._players.get(pid)


class _FakeMass:
    def __init__(self, players: dict[str, _FakePlayer]) -> None:
        self.players = _FakePlayers(players)


def test_playing_player_reports_on() -> None:
    mass = _FakeMass({"p1": _FakePlayer("p1", _PlaybackState.PLAYING, volume_level=42)})
    state = player_state(mass, "p1")
    assert state["playback"] == "playing"
    assert state["powered"] is True
    assert state["volume"] == 42
    assert state["available"] is True


def test_paused_and_idle_players_report_off() -> None:
    mass = _FakeMass(
        {
            "paused": _FakePlayer("paused", _PlaybackState.PAUSED, volume_level=10),
            "idle": _FakePlayer("idle", _PlaybackState.IDLE, volume_level=5),
        }
    )
    paused = player_state(mass, "paused")
    idle = player_state(mass, "idle")
    assert paused["playback"] == "paused" and paused["powered"] is False
    assert idle["playback"] == "idle" and idle["powered"] is False


def test_follower_of_playing_leader_reports_playing() -> None:
    """Улица в синхрогруппе Душа: лидер играет → follower тоже «вкл» в УДЯ."""
    mass = _FakeMass(
        {
            "leader": _FakePlayer("leader", _PlaybackState.PLAYING),
            "follower": _FakePlayer("follower", _PlaybackState.IDLE, synced_to="leader"),
        }
    )
    state = player_state(mass, "follower")
    assert state["playback"] == "playing"
    assert state["powered"] is True


def test_follower_of_stopped_leader_stays_off() -> None:
    mass = _FakeMass(
        {
            "leader": _FakePlayer("leader", _PlaybackState.PAUSED),
            "follower": _FakePlayer("follower", _PlaybackState.IDLE, synced_to="leader"),
        }
    )
    state = player_state(mass, "follower")
    assert state["playback"] == "idle"
    assert state["powered"] is False


def test_unknown_player_reports_idle_unavailable() -> None:
    state = player_state(_FakeMass({}), "nope")
    assert state == {"volume": 0, "playback": "idle", "available": False, "powered": False}


if __name__ == "__main__":
    test_playing_player_reports_on()
    test_paused_and_idle_players_report_off()
    test_follower_of_playing_leader_reports_playing()
    test_follower_of_stopped_leader_stays_off()
    test_unknown_player_reports_idle_unavailable()
    print("OK: player_state читает playback_state.value; follower группы = состояние лидера")
