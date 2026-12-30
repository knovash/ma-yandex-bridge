"""Контекст ma_client: комнаты, id устройств, состояния, команды.

Реализации:
- MassBridgeContext: провайдер ВНУТРИ MA — комнаты собираются ДИНАМИЧЕСКИ
  при каждом запросе УДЯ (provider._collect_rooms()), чтобы привязки
  переживали включение/выключение плееров без рестарта MA
- LocalSimContext (scripts/local_run.py): стенд без MA для отработки релея
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

try:
    from . import ma_api
    from . import timevol as timevol_mod
    from .config import (
        BUTTONS_UNSUPPORTED,
        CONF_VOICE_VOLUME_STEP,
        CONF_VOICE_VOLUME_USE_STEP,
        channel_source,
        radio_order_key,
        voice_volume_step,
        voice_volume_use_step,
    )
except ImportError:  # standalone-загрузка модуля по файлу (tests, scripts/local_run.py)
    import ma_api  # type: ignore[no-redef]
    try:
        import timevol as timevol_mod  # type: ignore[no-redef]
    except ImportError:  # харнессы по файлу (tests/test_channel_radio) без sys.path
        timevol_mod = None  # type: ignore[no-redef]
    try:
        from config import (  # type: ignore[no-redef]
            BUTTONS_UNSUPPORTED,
            CONF_VOICE_VOLUME_STEP,
            CONF_VOICE_VOLUME_USE_STEP,
            channel_source,
            radio_order_key,
            voice_volume_step,
            voice_volume_use_step,
        )
    except ImportError:  # пофайловая загрузка без sys.path на yandex_bridge
        import importlib.util
        import sys as _sys
        from pathlib import Path as _Path

        _cfg_spec = importlib.util.spec_from_file_location(
            "bridge_config", _Path(__file__).with_name("config.py")
        )
        _cfg_mod = importlib.util.module_from_spec(_cfg_spec)
        _sys.modules["bridge_config"] = _cfg_mod
        _cfg_spec.loader.exec_module(_cfg_mod)
        radio_order_key = _cfg_mod.radio_order_key  # type: ignore[attr-defined]
        channel_source = _cfg_mod.channel_source  # type: ignore[attr-defined]
        BUTTONS_UNSUPPORTED = _cfg_mod.BUTTONS_UNSUPPORTED  # type: ignore[attr-defined]

if TYPE_CHECKING:
    from . import YandexBridgeProvider

try:
    from .device_ids import action_device_id, music_device_id
except ImportError:  # standalone-загрузка модуля по файлу (scripts/local_run.py)
    from device_ids import action_device_id, music_device_id  # type: ignore[no-redef]

LOGGER = logging.getLogger(__name__)


@dataclass
class BridgeContext:
    """Базовый контекст: uid, комнаты (room -> player_id), источник состояний."""

    uid: str
    rooms: dict[str, str] = field(default_factory=dict)  # room -> player_id
    mass: object | None = None  # MusicAssistant или None (standalone)

    def device_id(self, room: str) -> str:
        """Детерминированный id «музыка|uid|room» — совпадает с sa_client."""
        uid = getattr(getattr(self, "provider", None), "id_gen_uid", None) or self.uid
        return music_device_id(uid, room)

    def room_by_device_id(self, dev_id: str) -> str | None:
        """Комната по id устройства (вычислением, без таблицы)."""
        for room in self.rooms:
            if self.device_id(room) == dev_id:
                return room
        return None

    def device_ids(self) -> list[str]:
        """Все id устройств этого клиента."""
        return [self.device_id(room) for room in self.rooms]

    # --- состояния (переопределяется наследниками) ---

    async def get_state(self, room: str) -> dict:
        """Состояние комнаты: volume, playback, available."""
        return {"volume": 0, "playback": "idle", "available": False}

    def current_channel(self, room: str) -> int:
        """Последний сыгранный абсолютный канал комнаты (для УДЯ /query)."""
        return 1

    # --- команды (переопределяется наследниками) ---

    async def do_command(self, room: str, instance: str, value, relative: bool) -> bool:
        """Выполнить команду УДЯ: volume/on/channel(pause)."""
        raise NotImplementedError

    # --- устройства-действия (кнопки, паритет SmartHome sa_client) ------------

    def buttons_by_pid(self) -> dict[str, bool]:
        """{player_id: «Действия» вкл/выкл} — флаг `buttons_<player_id>`.

        Источник — провайдер (конфиг MA, player_buttons_raw); в standalone/sim
        (провайдера нет) — атрибут `_buttons_by_pid` самого контекста.
        """
        provider = getattr(self, "provider", None)
        getter = getattr(provider, "player_buttons_raw", None)
        if callable(getter):
            try:
                return dict(getter())
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("player_buttons_raw failed: %s", exc)
        return dict(getattr(self, "_buttons_by_pid", {}) or {})

    def enabled_buttons(self) -> list[str]:
        """Включённые кнопки (CONF_BUTTONS провайдера или standalone-атрибут)."""
        provider = getattr(self, "provider", None)
        getter = getattr(provider, "buttons_enabled", None)
        if callable(getter):
            try:
                return list(getter())
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("buttons_enabled failed: %s", exc)
        return list(getattr(self, "_action_buttons", []) or [])

    def rooms_with_actions(self) -> set[str]:
        """Комнаты с включёнными «Действиями» (паритет roomsWithButtons sa_client)."""
        by_pid = self.buttons_by_pid()
        return {room for room, pid in self.rooms.items() if by_pid.get(pid)}

    def action_device_id(self, room: str, name: str) -> str:
        """Детерминированный id кнопки комнаты (seed «действие|uid|room|имя»)."""
        uid = getattr(getattr(self, "provider", None), "id_gen_uid", None) or self.uid
        return action_device_id(uid, room, name)

    def action_devices(self) -> dict[str, tuple[str, str]]:
        """{id: (room, имя кнопки)} — все кнопки-устройства клиента.

        Для /action и /query: резолв id Яндекса без таблицы (id вычисляется,
        как у устройств «музыка»).
        """
        out: dict[str, tuple[str, str]] = {}
        buttons = self.enabled_buttons()
        for room in self.rooms_with_actions():
            for name in buttons:
                out[self.action_device_id(room, name)] = (room, name)
        return out

    async def action_state(self, room: str, name: str) -> bool:
        """Состояние on кнопки для УДЯ /query (паритет ProviderQuery).

        Одноразовые кнопки всегда «выкл»; Повтор/Рандом — реальное состояние
        (переопределяется наследниками).
        """
        return False

    async def do_action(self, room: str, name: str, on: bool) -> bool:
        """Выполнить кнопку-действие комнаты (УДЯ /action). False = не выполнено."""
        raise NotImplementedError


class MassBridgeContext(BridgeContext):
    """Контекст с РЕАЛЬНЫМ MA: комнаты/состояния/команды через mass API.

    rooms — динамическое свойство: при каждом обращении пересобирается
    через provider._collect_rooms() (плееры включаются/выключаются —
    привязки следуют за доступностью без рестарта MA).
    """

    def __init__(self, provider) -> None:
        super().__init__(uid=provider.id_gen_uid, rooms={}, mass=provider.mass)
        self.provider = provider
        self._last_channel: dict[str, int] = {}  # комната → последний канал (листание ±1)

    def current_channel(self, room: str) -> int:
        """Последний сыгранный канал комнаты (после рестарта — 1)."""
        return self._last_channel.get(room, 1)

    def _player_by_id(self, player_id: str):
        """Player объект по id или None."""
        try:
            return self.mass.players.get_player(player_id)
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("get_player(%s) failed: %s", player_id, exc)
            return None

    def resolve_player_id(self, room: str) -> str | None:
        """player_id комнаты: если назначенный плеер недоступен — доступный с тем же именем.
        Регистронезависимо (Tasker/HA шлют «спальня», комната «Спальня»)."""
        room = (room or "").strip()
        pid = self.rooms.get(room)
        if not pid and room:
            want = room.casefold()
            for r, p in self.rooms.items():
                if r.casefold() == want:
                    pid = p
                    break
        if not pid:
            return None
        player = self._player_by_id(pid)
        if player is not None and getattr(player, "available", True):
            return pid
        name = getattr(player, "name", None)
        if name:
            for p in self.mass.players.all_players():
                if p.name == name and p.player_id != pid and getattr(p, "available", True):
                    LOGGER.info("resolve: %s недоступен — берём %s (%s)", pid, p.player_id, p.name)
                    return p.player_id
        return pid

    def current_channel(self, room: str) -> int:
        """Последний сыгранный абсолютный канал комнаты (для УДЯ /query)."""
        return 1

    # --- команды (переопределяется наследниками) ---

    async def do_command(self, room: str, instance: str, value, relative: bool) -> bool:
        """Выполнить команду УДЯ: volume/on/channel(pause)."""
        raise NotImplementedError

    # --- устройства-действия (кнопки, паритет SmartHome sa_client) ------------

    def buttons_by_pid(self) -> dict[str, bool]:
        """{player_id: «Действия» вкл/выкл} — флаг `buttons_<player_id>`.

        Источник — провайдер (конфиг MA, player_buttons_raw); в standalone/sim
        (провайдера нет) — атрибут `_buttons_by_pid` самого контекста.
        """
        provider = getattr(self, "provider", None)
        getter = getattr(provider, "player_buttons_raw", None)
        if callable(getter):
            try:
                return dict(getter())
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("player_buttons_raw failed: %s", exc)
        return dict(getattr(self, "_buttons_by_pid", {}) or {})

    def enabled_buttons(self) -> list[str]:
        """Включённые кнопки (CONF_BUTTONS провайдера или standalone-атрибут)."""
        provider = getattr(self, "provider", None)
        getter = getattr(provider, "buttons_enabled", None)
        if callable(getter):
            try:
                return list(getter())
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("buttons_enabled failed: %s", exc)
        return list(getattr(self, "_action_buttons", []) or [])

    def rooms_with_actions(self) -> set[str]:
        """Комнаты с включёнными «Действиями» (паритет roomsWithButtons sa_client)."""
        by_pid = self.buttons_by_pid()
        return {room for room, pid in self.rooms.items() if by_pid.get(pid)}

    def action_device_id(self, room: str, name: str) -> str:
        """Детерминированный id кнопки комнаты (seed «действие|uid|room|имя»)."""
        uid = getattr(getattr(self, "provider", None), "id_gen_uid", None) or self.uid
        return action_device_id(uid, room, name)

    def action_devices(self) -> dict[str, tuple[str, str]]:
        """{id: (room, имя кнопки)} — все кнопки-устройства клиента.

        Для /action и /query: резолв id Яндекса без таблицы (id вычисляется,
        как у устройств «музыка»).
        """
        out: dict[str, tuple[str, str]] = {}
        buttons = self.enabled_buttons()
        for room in self.rooms_with_actions():
            for name in buttons:
                out[self.action_device_id(room, name)] = (room, name)
        return out

    async def action_state(self, room: str, name: str) -> bool:
        """Состояние on кнопки для УДЯ /query (паритет ProviderQuery).

        Одноразовые кнопки всегда «выкл»; Повтор/Рандом — реальное состояние
        (переопределяется наследниками).
        """
        return False

    async def do_action(self, room: str, name: str, on: bool) -> bool:
        """Выполнить кнопку-действие комнаты (УДЯ /action). False = не выполнено."""
        raise NotImplementedError


class MassBridgeContext(BridgeContext):
    """Контекст с РЕАЛЬНЫМ MA: комнаты/состояния/команды через mass API.

    rooms — динамическое свойство: при каждом обращении пересобирается
    через provider._collect_rooms() (плееры включаются/выключаются —
    привязки следуют за доступностью без рестарта MA).
    """

    def __init__(self, provider) -> None:
        super().__init__(uid=provider.id_gen_uid, rooms={}, mass=provider.mass)
        self.provider = provider
        self._last_channel: dict[str, int] = {}  # комната → последний канал (листание ±1)

    def current_channel(self, room: str) -> int:
        """Последний сыгранный канал комнаты (после рестарта — 1)."""
        return self._last_channel.get(room, 1)

    def voice_volume_step(self) -> int:
        """Шаг громкости голосовых «громче/тише» из УДЯ (config провайдера).

        Отдельно от BT-пульта (remote_volume_step): УДЯ присылает только
        «направление» и дельту-подсказку, мост применяет свой шаг.
        """
        provider = getattr(self, "provider", None)
        getter = getattr(provider, "get_config_value", None)
        raw = getter(CONF_VOICE_VOLUME_STEP) if callable(getter) else None
        return voice_volume_step(raw)

    def voice_volume_use_step(self) -> bool:
        """Тогл «свой шаг громкости» (config провайдера).

        ВКЛ — применять voice_volume_step; ВЫКЛ — дельта как из УДЯ.
        """
        provider = getattr(self, "provider", None)
        getter = getattr(provider, "get_config_value", None)
        raw = getter(CONF_VOICE_VOLUME_USE_STEP) if callable(getter) else None
        return voice_volume_use_step(raw)

    def _player_by_id(self, player_id: str):
        """Player объект по id или None."""
        try:
            return self.mass.players.get_player(player_id)
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("get_player(%s) failed: %s", player_id, exc)
            return None

    def resolve_player_id(self, room: str) -> str | None:
        """player_id комнаты: если назначенный плеер недоступен — доступный с тем же именем.
        Регистронезависимо (Tasker/HA шлют «спальня», комната «Спальня»)."""
        room = (room or "").strip()
        pid = self.rooms.get(room)
        if not pid and room:
            want = room.casefold()
            for r, p in self.rooms.items():
                if r.casefold() == want:
                    pid = p
                    break
        if not pid:
            return None
        player = self._player_by_id(pid)
        if player is not None and getattr(player, "available", True):
            return pid
        name = getattr(player, "name", None)
        if name:
            for p in self.mass.players.all_players():
                if p.name == name and p.player_id != pid and getattr(p, "available", True):
                    LOGGER.info("resolve: %s недоступен — берём %s (%s)", pid, p.player_id, p.name)
                    return p.player_id
        return pid

    def _find_playing_other(self, exclude_pid: str) -> str | None:
        """Другая комната, которая сейчас играет (кандидат в лидеры группы)."""
        rooms_now = self.rooms
        LOGGER.info("find_playing: rooms_now=%s exclude=%s", rooms_now, exclude_pid)
        for room, pid in rooms_now.items():
            if pid == exclude_pid:
                continue
            player = self._player_by_id(pid)
            available = getattr(player, "available", None) if player is not None else None
            if player is None or not available:
                continue
            # Отрисовка состояния через playback_state (как в sa_client: isPlaying());
            # значение может быть enum (PlaybackState.value) или строкой — как
            # _playback_str в phrases.py
            playback_state = getattr(player, "playback_state", None)
            state_val = getattr(playback_state, "value", playback_state)
            LOGGER.info(
                "find_playing: room=%s pid=%s available=%r state_val=%s",
                room, pid, available, state_val,
            )
            if state_val == "playing":
                LOGGER.info("find_playing: НАЙДЕНА играющая комната %s (%s)", room, pid)
                return pid
        LOGGER.info("find_playing: играющих комнат не найдено")
        return None

    def _is_grouped(self, player_id: str) -> bool:
        """Плеер сейчас в синхрогруппе/синхронизирован с лидером."""
        player = self._player_by_id(player_id)
        return bool(player is not None and getattr(player, "synced_to", None))

    @property
    def rooms(self) -> dict[str, str]:
        """room -> player_id, пересобирается при каждом обращении."""
        try:
            return self.provider._collect_rooms()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("rooms collection failed: %s", exc)
            return {}

    @rooms.setter
    def rooms(self, value: dict[str, str]) -> None:
        """No-op: rooms динамические (родительский __init__ присваивает {})."""

    async def get_state(self, room: str) -> dict:
        player_id = self.resolve_player_id(room)
        if not player_id or self.mass is None:
            return {"volume": 0, "playback": "idle", "available": False, "powered": False}
        st = ma_api.player_state(self.mass, player_id)
        if st.get("playback") != "playing" and ma_api.universal_group_playing_for(
            self.mass, player_id
        ):
            # член играющей universal-группы: собственный плеер может быть
            # idle (UPnP/DLNA) — для УДЯ on=true играет поток группы
            st["playback"] = "playing"
        return st

    async def _channel_anchor_by_playback(self, player_id: str, items) -> int | None:
        """Индекс ИГРАЮЩЕЙ записи каналов в items — якорь ±1 по факту (бэклог 17.12).

        Матч: uri активной очереди против uri записи (равно/префикс — у стримов
        бывают хвосты-параметры), фолбэк — точное имя записи. Играющего нет
        (пустая очередь/пауза без current_item) или не найдено → None
        (вызывающий возьмёт сохранённый якорь).
        """
        try:
            queue = self.mass.player_queues.get_active_queue(player_id)
            item = getattr(queue, "current_item", None) if queue is not None else None
        except Exception as exc:  # noqa: BLE001 — нет очереди = нет якоря
            LOGGER.debug("channel anchor: очередь %s недоступна: %s", player_id, exc)
            return None
        if item is None:
            return None
        cur_uri = str(getattr(item, "uri", "") or "").strip()
        cur_name = str(getattr(item, "name", "") or "").strip().casefold()
        for idx, entry in enumerate(items, start=1):
            uri = str(getattr(entry, "uri", "") or "").strip()
            if (
                cur_uri
                and uri
                and (cur_uri == uri or cur_uri.startswith(uri) or uri.startswith(cur_uri))
            ):
                return idx
            name = str(getattr(entry, "name", "") or "").strip().casefold()
            if cur_name and name and cur_name == name:
                return idx
        return None

    async def do_command(self, room: str, instance: str, value, relative: bool) -> bool:
        player_id = self.resolve_player_id(room)
        if not player_id or self.mass is None:
            return False
        try:
            if instance == "volume":
                if relative:
                    player = self._player_by_id(player_id)
                    cur = int(getattr(player, "volume_level", 0) or 0) if player else 0
                    direction = 1 if (value or 0) >= 0 else -1
                    if self.voice_volume_use_step():
                        # свой шаг вместо дельты Яндекса (кейс владельца 17.12:
                        # «громче» = ±3 от УДЯ — слишком мелко; тогл + шаг в
                        # настройках провайдера, дефолт 10)
                        delta = direction * self.voice_volume_step()
                        value = max(1, min(100, cur + delta))
                        LOGGER.info(
                            "volume %s: %s → %s (УДЯ relative, свой шаг %+d)",
                            room, cur, value, delta,
                        )
                    else:
                        value = max(1, min(100, cur + int(value or 0)))
                        LOGGER.info(
                            "volume %s: %s → %s (УДЯ relative, дельта Яндекса %+d)",
                            room, cur, value, int(value or 0),
                        )
                return await ma_api.volume_set(self.mass, player_id, int(value))
            if instance == "channel":
                # цель канала: сам плеер; если плеер не играет, а в сети есть
                # играющий плеер/группа — канал переключается у играющих
                # (владелец 22.12: та же станция на двух плеерах в MA
                # невозможна — play_media даёт «already playing»)
                target_pid = ma_api.channel_target_player(self.mass, player_id)
                if target_pid != player_id:
                    LOGGER.info(
                        "channel: %s не играет — канал двигает играющий %s",
                        player_id, target_pid,
                    )
                # пресет «Время-Громкость» — только когда играть будет сам
                # плеер (у играющей группы громкость уже своя)
                if target_pid == player_id and timevol_mod is not None:
                    await timevol_mod.apply_for_player(self, player_id)
                source = channel_source(getattr(self.provider, "channel_source", None))
                order_by = radio_order_key(getattr(self.provider, "radio_order", None))
                if relative:
                    # ±1 («канал вперёд/назад») — листание ПО ИСТОЧНИКУ
                    # (Shortcuts/Favorite radio), а не next/prev трека очереди.
                    # ЯКОРЬ ПО ФАКТУ (бэклог 17.12): при каждом переключении
                    # сверяем сохранённый канал с играющим — если играющая
                    # запись найдена в источнике, якорь переопределяется на её
                    # индекс (ручные включения через MA UI/LMS не сбивают
                    # листание); не найдена — сохранённый якорь (нет — база 0).
                    items = await ma_api.channel_list(
                        self.mass, source=source, order_by=order_by
                    )
                    count = len(items)
                    if not count:
                        LOGGER.warning("channel ±1: источник %s пуст — игнор", source)
                        return False
                    base = self._last_channel.get(room, 0)
                    played = await self._channel_anchor_by_playback(target_pid, items)
                    if played is not None and played != base:
                        LOGGER.info(
                            "channel anchor [%s]: %s → %s (по факту играет)",
                            source, base, played,
                        )
                        base = played
                    target = max(1, min(count, base + (1 if (value or 0) > 0 else -1)))
                    done = await ma_api.play_radio_channel(
                        self.mass, target_pid, target, order_by=order_by, source=source
                    )
                    if done:
                        self._last_channel[room] = target
                    LOGGER.info(
                        "channel %s [%s]: %s → %s (комната %s, на плеере %s)",
                        "вперёд" if (value or 0) > 0 else "назад",
                        source, base, target, room, target_pid,
                    )
                    return done
                # абсолютный канал 1..9 → N-я запись выбранного источника:
                # Favorite Radio stations (порядок radio_order) или Shortcuts MA
                done = await ma_api.play_radio_channel(
                    self.mass,
                    target_pid,
                    int(value or 0),
                    order_by=order_by,
                    source=source,
                )
                if done:
                    self._last_channel[room] = int(value or 0)
                return done
            if instance == "on":
                # v3 «включи/выключи музыку» (Universal Group Player,
                # спецификация 2026-12-16): время-громкость; затем
                # on=true: другой играющий G (протокол неважен) → H
                # подключается К ИГРАЮЩИМ universal-группой (создать/расширить;
                # фолбэк — прежний перенос очереди), иначе своя очередь
                # (play) или первое из избранного, если очередь пуста;
                # on=false: H выходит из группы (остальные играют) + стоп.
                if timevol_mod is not None:
                    await timevol_mod.apply_for_player(self, player_id)
                if value:
                    source = channel_source(getattr(self.provider, "channel_source", None))
                    order_by = radio_order_key(getattr(self.provider, "radio_order", None))
                    return await ma_api.music_on(
                        self.mass, player_id, source=source, order_by=order_by,
                        provider=self.provider, ctx=self,
                    )
                return await ma_api.music_off(self.mass, player_id)
            if instance == "pause":
                # v3 (30.12, правило владельца): кнопки pause/play — ТОЛЬКО
                # через логику «включи/выключи музыку»: играет → music_off
                # (выход из группы + стоп), не играет → music_on (пресет
                # «Время-Громкость» + правила включения).
                if ma_api.player_state(self.mass, player_id).get(
                        "playback") == "playing":
                    return await ma_api.music_off(self.mass, player_id)
                if timevol_mod is not None:
                    await timevol_mod.apply_for_player(self, player_id)
                source = channel_source(getattr(self.provider, "channel_source", None))
                order_by = radio_order_key(getattr(self.provider, "radio_order", None))
                return await ma_api.music_on(
                    self.mass, player_id, source=source, order_by=order_by,
                    provider=self.provider, ctx=self,
                )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("do_command(%s, %s=%s) failed: %s", room, instance, value, exc)
            return False
        LOGGER.warning("do_command: неизвестная команда %s=%s (%s)", instance, value, room)
        return False

    # --- устройства-действия: исполнение кнопок (паритет RunOtherDevice) -------

    async def action_state(self, room: str, name: str) -> bool:
        """Реальные состояния кнопок для /query: Повтор/Рандом из очереди MA
        (ProviderQuery.updateOtherDevice)."""
        player_id = self.resolve_player_id(room)
        if not player_id or self.mass is None:
            return False
        if name == "Повтор":
            return bool(ma_api.queue_flags(self.mass, player_id).get("repeat"))
        if name == "Рандом":
            return bool(ma_api.queue_flags(self.mass, player_id).get("shuffle"))
        return False  # одноразовые кнопки всегда «выкл» (как в sa_client)

    async def do_action(self, room: str, name: str, on: bool) -> bool:
        """Кнопка-действие комнаты → API MA (паритет ProviderAction.RunOtherDevice).

        Одноразовые кнопки исполняются на «вкл» (повторный off — no-op):
        sa_client исполнял на любое состояние, но устройство всегда отвечало
        state=false, поэтому Яндекс фактически присылает только on=true.
        Повтор/Рандом отражают переданное состояние (stateForRun).
        """
        player_id = self.resolve_player_id(room)
        if not player_id or self.mass is None:
            return False
        try:
            if name == "Переключи сюда":
                # v2 (паритет switchToHere sa_client): ma_api.switch_here —
                # перенос с позицией / стоп остальных / включение цели
                result = await ma_api.switch_here(self.mass, self, room)
                LOGGER.info("ACTION «Переключи сюда» [%s]: %s", room, result)
                return bool(result) and not result.startswith("ERROR")
            if name == "Дальше":
                return await ma_api.next_track(self.mass, player_id)
            if name == "Назад":
                return await ma_api.previous_track(self.mass, player_id)
            if name == "Повтор":
                return await ma_api.repeat_set(self.mass, player_id, on)
            if name == "Рандом":
                return await ma_api.shuffle_set(self.mass, player_id, on)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("do_action(%s, %s=%s) failed: %s", room, name, on, exc)
            return False
        if name in BUTTONS_UNSUPPORTED:
            LOGGER.info(
                "ACTION «%s» [%s]: не поддерживается в ma_client "
                "(нет голосового канала / LMS-пульта)", name, room,
            )
            return False
        LOGGER.warning("do_action: неизвестная кнопка %s (%s)", name, room)
        return False


class LocalSimContext(BridgeContext):
    """Standalone-контекст для локального теста релея (без MA)."""

    def __init__(self, uid: str, rooms: list[str], default_volume: int = 15) -> None:
        super().__init__(uid=uid, rooms={room: f"sim_{i}" for i, room in enumerate(rooms)})
        self.volume = {room: default_volume for room in rooms}
        self.playback = {room: "paused" for room in rooms}
        self.channel: dict[str, int] = {}
        # кнопки-действия: журнал исполнений + состояния Повтор/Рандом
        self.actions: list[tuple[str, str, bool]] = []
        self.flags: dict[str, dict[str, bool]] = {}
        self.grouped: set[str] = set()

    def _sim_playing_other(self, exclude_room: str) -> str | None:
        """Другая комната, которая сейчас играет (для «Переключи сюда»/«Вместе»)."""
        for room, state in self.playback.items():
            if room != exclude_room and state == "playing":
                return room
        return None

    async def get_state(self, room: str) -> dict:
        return {
            "volume": self.volume.get(room, 0),
            "playback": self.playback.get(room, "idle"),
            "available": True,
        }

    async def do_command(self, room: str, instance: str, value, relative: bool) -> bool:
        if instance == "volume":
            cur = self.volume.get(room, 0)
            new = max(1, min(100, cur + value if relative else value))
            self.volume[room] = new
            LOGGER.info("SIM [%s] volume: %s -> %s", room, cur, new)
            return True
        if instance == "channel":
            if relative:
                base = self.channel.get(room, 0)
                self.channel[room] = max(1, min(9, base + (1 if (value or 0) > 0 else -1)))
                LOGGER.info(
                    "SIM [%s] канал %s: %s → %s",
                    room, "вперёд" if (value or 0) > 0 else "назад",
                    base, self.channel[room],
                )
            else:
                self.channel[room] = max(1, min(9, int(value or 1)))
                LOGGER.info("SIM [%s] канал → %s", room, self.channel[room])
            return True
        if instance == "on":
            LOGGER.info("SIM [%s] power %s", room, "on" if value else "off(=pause)")
            return True
        LOGGER.warning("SIM [%s] неизвестная команда %s=%s", room, instance, value)
        return False

    def current_channel(self, room: str) -> int:
        """Последний канал сим-комнаты (для /query)."""
        return self.channel.get(room, 1)

    async def action_state(self, room: str, name: str) -> bool:
        """Состояния кнопок сим-комнаты (Повтор/Рандом из flags, группа из set)."""
        if name == "Повтор":
            return bool(self.flags.get(room, {}).get("repeat"))
        if name == "Рандом":
            return bool(self.flags.get(room, {}).get("shuffle"))
        return False

    async def do_action(self, room: str, name: str, on: bool) -> bool:
        """Кнопка сим-комнаты: журнал + правка флагов (без реального плеера)."""
        if name in BUTTONS_UNSUPPORTED:
            LOGGER.info("SIM [%s] действие не поддерживается: «%s»", room, name)
            return False
            LOGGER.info("SIM [%s] «Вместе»", room)
            return True
        if name == "Повтор":
            self.flags.setdefault(room, {})["repeat"] = on
            self.actions.append((room, name, on))
            LOGGER.info("SIM [%s] «Повтор» = %s", room, on)
            return True
        if name == "Рандом":
            self.flags.setdefault(room, {})["shuffle"] = on
            self.actions.append((room, name, on))
            LOGGER.info("SIM [%s] «Рандом» = %s", room, on)
            return True
        if name in ("Переключи сюда", "Дальше", "Назад"):
            self.actions.append((room, name, on))
            LOGGER.info(
                "SIM [%s] «%s»%s", room, name, "" if on else " (off — no-op)"
            )
            return True
        LOGGER.warning("SIM [%s] неизвестная кнопка «%s»", room, name)
        return False
