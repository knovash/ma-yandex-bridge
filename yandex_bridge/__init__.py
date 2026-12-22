"""Yandex Bridge provider для Music Assistant.

УДЯ-коннектор для MA-комнат: WS-клиент облака sa_server (?role=ma) принимает
запросы Яндекса (/v1.0/user/devices, query, action) и выполняет их ПРЯМЫМИ
вызовами API MA-сервера (self.mass.players / self.mass.player_queues) —
отдельный WS-клиент к MA не нужен (отличие от java-версии sa_client).

Этапы: M0 каркас (этот файл) → M1 cloud.py → M2 yandex_handler.py →
M3 push состояний → M4 перенос комнат (Душ, Улица).
План: cline/docs/plans/2026-12-10-ma-client-python-provider.md
"""

from __future__ import annotations

import asyncio
import html as html_mod
import json
import logging
import socket
from typing import TYPE_CHECKING

from aiohttp import web
from music_assistant_models.config_entries import (
    ConfigEntry,
    ConfigValueOption,
    ProviderConfig,
)
from music_assistant_models.enums import ConfigEntryType, ProviderFeature

from music_assistant.models.plugin import PluginProvider

from .config import (
    CHANNEL_SOURCES,
    CONF_BUTTONS,
    CONF_CHANNEL_SOURCE,
    CONF_CLOUD_TOKEN,
    CONF_CLOUD_URL,
    CONF_PHRASES_PORT,
    CONF_RADIO_ORDER,
    CONF_REMOTE_VOLUME_STEP,
    CONF_VOICE_VOLUME_STEP,
    CONF_VOICE_VOLUME_USE_STEP,
    CONF_ROOMS,
    CONF_SKILL_ID,
    CONF_STATIONS,
    CONF_YA_COOKIES,
    CONF_VOICE_MAP,
    CONF_YANDEX_UID,
    DEFAULT_CLOUD_URL,
    KNOWN_ROOMS,
    TIMEVOL_DEFAULT,
    TIMEVOL_ON_RAW,
    PIPER_ON_RAW,
    buttons_string,
    channel_source,
    invert_rooms,
    merge_room_bindings,
    parse_buttons_string,
    parse_rooms_string,
    player_buttons_key,
    raw_config_bool,
    rooms_string,
    timevol_key,
)
from .timevol import parse_timevol, timevol_string

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant_models.provider import ProviderManifest

    from .context import MassBridgeContext


def _detect_lan_ip() -> str:
    """LAN-IP машины с MA — для ссылки «Settings» на мост (без хардкода).

    UDP-connect к внешнему адресу пакеты не отправляет — ОС просто выбирает
    маршрут, getsockname() возвращает IP интерфейса по умолчанию. MA в
    host-network → это LAN-IP хоста. Любой сбой → 127.0.0.1.
    """
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            return str(sock.getsockname()[0])
        finally:
            sock.close()
    except Exception:  # noqa: BLE001 — страница не должна падать
        return "127.0.0.1"

LOGGER = logging.getLogger(__name__)

# провайдер не объявляет provider-фич (управление игроками идёт через core API)
SUPPORTED_FEATURES = set()


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> PluginProvider:
    """Создать экземпляр провайдера (вызывается при добавлении в MA)."""
    return YandexBridgeProvider(mass, manifest, config, SUPPORTED_FEATURES)


class YandexBridgeProvider(PluginProvider):
    """УДЯ-коннектор MA-комнат (Душ, Улица): облако sa_server → API MA."""

    def __init__(
        self,
        mass: MusicAssistant,
        manifest: ProviderManifest,
        config: ProviderConfig,
        supported_features: set[ProviderFeature],
    ) -> None:
        """Инициализация экземпляра провайдера."""
        super().__init__(mass, manifest, config, supported_features)
        self._cloud_task = None
        self._phrase_server = None
        self._stations_mgr = None
        self.id_gen_uid: str = str(self.get_config_value(CONF_YANDEX_UID) or "")

    @property
    def radio_order(self) -> str:
        """Порядок цифровых каналов УДЯ 1..9 (конфиг CONF_RADIO_ORDER).

        «name» — по алфавиту (по умолчанию), «added_desc» — «недавно
        добавленные» (как сортировка по умолчанию страницы Radio в UI MA).
        Важен только для источника favorite_radios (CONF_CHANNEL_SOURCE).
        """
        try:
            return str(self.get_config_value(CONF_RADIO_ORDER) or "").strip() or "name"
        except Exception:  # noqa: BLE001 — конфиг ещё не загружен
            return "name"

    @property
    def channel_source(self) -> str:
        """Источник цифровых каналов УДЯ 1..9 (конфиг CONF_CHANNEL_SOURCE).

        «favorite_radios» — Избранное радио MA (по умолчанию), «shortcuts» —
        закладки пользователя MA (Home → Shortcuts, prefs sidebar.shortcuts).
        RAW-чтение из store (как player_rooms_raw): не зависит от того,
        populated ли config.values на момент вызова.
        """
        try:
            raw = self.mass.config.get_raw_provider_config_value(
                self.instance_id, CONF_CHANNEL_SOURCE
            )
            return channel_source(str(raw or ""))
        except Exception:  # noqa: BLE001 — конфиг ещё не загружен
            return channel_source(None)

    async def set_channel_source(self, value: str) -> str:
        """Сохранить источник каналов (POST /channels страницы :8888).

        Рестарт НЕ нужен: источник читается при каждой команде «канал N»
        (context.do_command → provider.channel_source).
        """
        normalized = channel_source(value)
        self._update_config_value(CONF_CHANNEL_SOURCE, normalized, immediate=True)
        LOGGER.info("channel source → %s", normalized)
        return normalized

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Настройки провайдера (UI MA: Настройки → Провайдеры).

        В UI MA — только база: ссылка на страницу моста :8888 (первым
        пунктом), источник каналов, шаг громкости и read-only список
        подключённых плееров (плеер — комната УДЯ).
        Cloud token / Yandex UID / порт фраз в UI НЕ показываются, НО их
        entries обязаны существовать с hidden=True: без entry MA при загрузке
        отбрасывает значения из settings.json (инцидент 2026-12-11: убрали
        entries → «cloud url/token не заданы», коннектор не стартовал).
        token+uid автоматом ставит «Логин в яндекс» моста (:8888 /auth →
        OAuth-брокер sa_server, пакет token+uid+name → _apply_auth).
        Привязка комнат, станции, cookies и BT-пульт настраиваются на
        странице моста (тот же ip:порт, что у фразового /cmd). Хранилища
        room_<player_id>, buttons_<player_id>, buttons, ya_cookies,
        stations объявлены БЕЗ config-entry: провайдер читает/пишет их RAW
        (get_raw_provider_config_value / _update_config_value), а сервер MA
        при сейве из UI сохраняет хранимые значения, у которых нет поля
        (preserve-блок в _update_provider_config). CONF_RADIO_ORDER и
        legacy CONF_ROOMS оставлены как hidden-entries: их значения читаются
        get_config_value (radio_order; legacy-страница _render_page).
        Браузерные web-плееры MA (is_web_player) в списке не показываются:
        устройства УДЯ создаются по комнатам, фраза «комната …» играет
        на станциях.
        """
        entries: list[ConfigEntry] = []
        # ссылка на страницу настроек моста — первым пунктом сверху
        # (тип LABEL рендерится фронтендом как markdown: LabelField → MarkdownText)
        try:
            raw_port = self.get_config_value(CONF_PHRASES_PORT)
            phrases_port = int(raw_port) if raw_port is not None else 8888
        except Exception:  # noqa: BLE001 — конфиг ещё не загружен/кривое значение
            phrases_port = 8888
        bridge_url = f"http://{_detect_lan_ip()}:{phrases_port if phrases_port > 0 else 8888}"
        entries.append(
            ConfigEntry(
                key="bridge_settings_link",
                type=ConfigEntryType.LABEL,
                label=f"**[Settings]({bridge_url})**",
                default_value="",
            )
        )
        entries.extend([
            # token/uid/порт — hidden: UI не рисует, но значения читаются
            # get_config_value (как radio_order/rooms ниже). Без entries MA
            # выбрасывает значения при загрузке провайдера — см. докстринг.
            ConfigEntry(
                key=CONF_CLOUD_TOKEN,
                type=ConfigEntryType.SECURE_STRING,
                label="Cloud token",
                description=(
                    "Ставится автоматически: «Логин в яндекс» на странице моста (:8888)."
                ),
                hidden=True,
                default_value="",
            ),
            ConfigEntry(
                key=CONF_YANDEX_UID,
                type=ConfigEntryType.STRING,
                label="Yandex UID",
                description="Приходит автоматически вместе с токеном («Логин в яндекс»).",
                hidden=True,
                default_value="",
            ),
            ConfigEntry(
                key=CONF_PHRASES_PORT,
                type=ConfigEntryType.INTEGER,
                label="Порт фраз",
                description="HTTP-приёмник фраз станций (:8888). 0 — выключен.",
                hidden=True,
                default_value=8888,
            ),
            ConfigEntry(
                key=CONF_CHANNEL_SOURCE,
                type=ConfigEntryType.STRING,
                label="Источник каналов для УДЯ",
                description=(
                    "Источник цифровых каналов УДЯ 1–9 («канал N» в УДЯ). "
                    "Favorite Radio stations — избранное радио MA (Discover → "
                    "Favorite Radio station); Shortcuts — закладки пользователя "
                    "MA (плитки Shortcuts на главной UI MA). Тот же выбор есть "
                    "на странице статуса моста (:8888)."
                ),
                default_value="favorite_radios",
                options=[
                    ConfigValueOption(value=key, title=title)
                    for key, title in CHANNEL_SOURCES.items()
                ],
            ),
            ConfigEntry(
                key=CONF_REMOTE_VOLUME_STEP,
                type=ConfigEntryType.INTEGER,
                label="Шаг громкости bt пультов",
                description=(
                    "Шаг кнопок Vol+/Vol− BT-пульта в % громкости — один для "
                    "всех пультов (тот же выбор на странице /btremote моста "
                    ":8888). Действует на плеер комнаты, в которой стоит колонка."
                ),
                default_value=3,
            ),
            ConfigEntry(
                key=CONF_VOICE_VOLUME_USE_STEP,
                type=ConfigEntryType.BOOLEAN,
                label="Свой шаг громкости (голос УДЯ)",
                description=(
                    "ВКЛ — голосовые «музыку громче/тише» меняют громкость на "
                    "фиксированный шаг ниже (дефолт 10). ВЫКЛ — использовать "
                    "значение, как прислал Яндекс (дельта из запроса)."
                ),
                default_value=False,
            ),
            ConfigEntry(
                key=CONF_VOICE_VOLUME_STEP,
                type=ConfigEntryType.INTEGER,
                label="Шаг громкости голоса УДЯ (%)",
                description=(
                    "Применяется только при включённом тогле «Свой шаг "
                    "громкости» выше. Дефолт 10."
                ),
                default_value=10,
            ),
            # скрытые хранилища: поля в UI MA больше нет, но значения ещё
            # читаются get_config_value — оставляем записи с hidden=True
            ConfigEntry(
                key=CONF_RADIO_ORDER,
                type=ConfigEntryType.STRING,
                label="Порядок каналов 1–9",
                description="Правится на странице моста :8888 (источник «Каналы»).",
                hidden=True,
                default_value="name",
            ),
            ConfigEntry(
                key=CONF_ROOMS,
                type=ConfigEntryType.STRING,
                label="Комнаты (legacy)",
                description="Правится на странице моста :8888 (привязка комнат).",
                hidden=True,
                default_value="",
            ),
        ])

        # подключённые плееры: read-only список «плеер — комната УДЯ».
        # Скрытие плееров из этого списка — колонка «MA» на :8888 General
        # (кнопки Скрыть/Показать → POST /ma_hide, RAW-ключ ma_hidden,
        # JSON-список player_id; паттерн tasker_hidden). Тумблеров в UI MA
        # НЕТ (владелец 2026-12-12). Привязки room_<pid> — RAW, не теряются.
        try:
            players = sorted(self.mass.players.all_players(), key=lambda p: p.name)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("players listing failed: %s", exc)
            players = []
        try:
            rooms_by_pid = self.player_rooms_raw()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("players list: rooms raw failed: %s", exc)
            rooms_by_pid = {}
        try:
            raw = self.mass.config.get_raw_provider_config_value(
                self.instance_id, "ma_hidden"
            )
            ma_hidden = set(
                json.loads(raw) if isinstance(raw, str) else (raw or [])
            )
        except Exception:  # noqa: BLE001 — конфиг недоступен/битый json
            ma_hidden = set()
        rows = [
            f"- **{p.name}** — {(rooms_by_pid.get(p.player_id) or '').strip() or '—'}"
            for p in players
            if not getattr(p, "is_web_player", False)
            and p.player_id not in ma_hidden
        ]
        entries.append(
            ConfigEntry(
                key="bridge_players_list",
                type=ConfigEntryType.LABEL,
                label=(
                    "**Плеер - Комната в УДЯ:**\n\n"
                    + ("\n".join(rows) if rows else "— (подключённых плееров нет)")
                ),
                default_value="",
            )
        )
        return tuple(entries)

    def _collect_rooms(self) -> dict[str, str]:
        """Собрать комнаты: room_<player_id> по живым плеерам, fallback — legacy CONF_ROOMS.

        При дублях имён (два «Yandex-Station-Street-E7EV») комната предпочитает
        доступный (available) плеер; если все недоступны — первого (вернёт
        «недоступно», пока какой-то не включится — выбор пересматривается при re-init).
        """
        rooms: dict[str, str] = {}
        legacy_by_pid = invert_rooms(
            parse_rooms_string(
                str(
                    self.mass.config.get_raw_provider_config_value(
                        self.instance_id, CONF_ROOMS
                    )
                    or ""
                )
            )
        )
        candidates: dict[str, list[tuple[str, bool]]] = {}
        try:
            players = self.mass.players.all_players()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("players listing failed: %s", exc)
            return dict(legacy_by_pid)
        for p in players:
            if getattr(p, "is_web_player", False):
                continue  # браузерный web-плеер MA — не цель для фраз «комната …»
            room = str(
                self.mass.config.get_raw_provider_config_value(
                    self.instance_id, f"room_{p.player_id}"
                )
                or ""
            ).strip()
            if not room:
                room = legacy_by_pid.get(p.player_id, "").strip()
            if not room:
                continue
            candidates.setdefault(room, []).append(
                (p.player_id, bool(getattr(p, "available", True)))
            )
        for room, cands in candidates.items():
            available = [c for c in cands if c[1]]
            rooms[room] = (available or cands)[0][0]
            if len(cands) > 1:
                LOGGER.info(
                    "rooms: «%s» у %d плееров с одним именем — выбран %s (available=%s)",
                    room, len(cands), rooms[room], bool(available),
                )
        return rooms

    def player_rooms_raw(self) -> dict[str, str]:
        """RAW-привязки {player_id: комната} для UI (страница :8888, выбор комнат).

        room_<player_id> по живым плеерам, fallback — legacy CONF_ROOMS.
        Без логики доступности (её делает _collect_rooms при запросах УДЯ):
        страница показывает именно то, что сохранено.
        """
        try:
            legacy_by_pid = invert_rooms(
                parse_rooms_string(
                    str(
                        self.mass.config.get_raw_provider_config_value(
                            self.instance_id, CONF_ROOMS
                        )
                        or ""
                    )
                )
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("rooms raw: конфиг недоступен: %s", exc)
            return {}
        try:
            players = self.mass.players.all_players()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("rooms raw: players listing failed: %s", exc)
            return dict(legacy_by_pid)
        out: dict[str, str] = {}
        for p in players:
            stored = str(
                self.mass.config.get_raw_provider_config_value(
                    self.instance_id, f"room_{p.player_id}"
                )
                or ""
            ).strip()
            if not stored:
                stored = legacy_by_pid.get(p.player_id, "").strip()
            if stored:  # только РЕАЛЬНЫЕ привязки — пустые не попадают в карты/legacy
                out[p.player_id] = stored
        return out

    async def set_player_room(self, player_id: str, room: str) -> dict[str, str]:
        """Сохранить привязку плеера к комнате УДЯ (room='' — отвязать).

        Вызывается POST /rooms страницы PhraseServer (:8888). Переписывает
        room_<player_id> для ВСЕХ плееров и ресинхронизирует legacy CONF_ROOMS —
        иначе снятая привязка воскреснет из legacy-фолбэка в _collect_rooms.
        Рестарт НЕ нужен: комнаты — динамическое свойство (ctx.rooms →
        _collect_rooms() при каждом запросе УДЯ), а PhraseServer сам обслуживает
        этот POST (handle_async_init убил бы сервер посреди ответа).
        Возвращает новую карту {player_id: room}.
        """
        by_pid = self.player_rooms_raw()
        new_by_pid = merge_room_bindings(by_pid, player_id, room)
        changed = [pid for pid, bound in new_by_pid.items() if by_pid.get(pid) != bound]
        for pid in changed:
            self._update_config_value(f"room_{pid}", new_by_pid.get(pid, ""), immediate=True)
        for pid in by_pid.keys() - new_by_pid.keys():
            self._update_config_value(f"room_{pid}", "", immediate=True)
        rooms_map = invert_rooms(new_by_pid)
        self._update_config_value(CONF_ROOMS, rooms_string(rooms_map), immediate=True)
        LOGGER.info(
            "rooms: плеер %s → «%s»; привязки: %s",
            player_id,
            (room or "").strip() or "(отвязана)",
            rooms_map,
        )
        return new_by_pid

    # --- устройства-действия (кнопки УДЯ, паритет createButtons sa_client) ------

    def player_buttons_raw(self) -> dict[str, bool]:
        """RAW-флаги «Действия» {player_id: вкл/выкл} по живым плеерам.

        Ключи buttons_<player_id>; отсутствие ключа = выкл (sa_client имел
        default true, ma_client — opt-in: кнопки не появляются в УДЯ до
        явного включения на странице :8888).
        """
        out: dict[str, bool] = {}
        try:
            players = self.mass.players.all_players()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("buttons raw: players listing failed: %s", exc)
            return out
        for p in players:
            if getattr(p, "is_web_player", False):
                continue
            raw = self.mass.config.get_raw_provider_config_value(
                self.instance_id, player_buttons_key(p.player_id)
            )
            out[p.player_id] = raw_config_bool(raw, False)
        return out

    async def set_player_buttons(self, player_id: str, enabled: bool) -> dict[str, bool]:
        """Сохранить флаг «Действия» плеера (POST /buttons страницы :8888).

        Рестарт НЕ нужен: комнаты/кнопки вычисляются при каждом запросе УДЯ
        (ctx.rooms_with_actions → player_buttons_raw). Устройства появятся
        в УДЯ после «Обновить устройства» в приложении Яндекса.
        """
        flag = bool(enabled)
        self._update_config_value(player_buttons_key(player_id), flag, immediate=True)
        by_pid = self.player_buttons_raw()
        LOGGER.info(
            "buttons: плеер %s «Действия» → %s; включены у: %s",
            player_id,
            "вкл" if flag else "выкл",
            [pid for pid, on in by_pid.items() if on] or "нет",
        )
        return by_pid

    def buttons_enabled(self) -> list[str]:
        """Включённые кнопки (CONF_BUTTONS; пусто/некорректно → BUTTONS_DEFAULT)."""
        try:
            raw = self.mass.config.get_raw_provider_config_value(
                self.instance_id, CONF_BUTTONS
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("buttons_enabled: конфиг недоступен: %s", exc)
            raw = None
        return parse_buttons_string(str(raw or ""))

    # --- «Время-Громкость» (паритет Player.schedule sa_client) -------------------

    def timevol_enabled(self) -> bool:
        """Глобальный тумблер пресетов «Время-Громкость» (RAW timevol_on, дефолт выкл)."""
        try:
            raw = self.mass.config.get_raw_provider_config_value(
                self.instance_id, TIMEVOL_ON_RAW
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("timevol_enabled: конфиг недоступен: %s", exc)
            raw = None
        return raw_config_bool(raw, False)

    async def set_timevol_enabled(self, enabled: bool) -> bool:
        """Сохранить глобальный тумблер (POST /timevol_on страницы :8888).

        Рестарт НЕ нужен: ежеминутный цикл PhraseServer читает тумблер перед
        каждым тиком; выкл = пресеты не применяются ни к одному плееру.
        """
        flag = bool(enabled)
        raw_cfg = self.mass.config
        setter = raw_cfg.set_raw_provider_config_value
        res = setter(self.instance_id, TIMEVOL_ON_RAW, "true" if flag else "false")
        if asyncio.iscoroutine(res):
            await res
        LOGGER.info("timevol: пресеты громкости по времени → %s", "ВКЛ" if flag else "ВЫКЛ")
        return flag

    # --- Piper TTS (локальный фолбэк озвучки) -----------------------------------

    def piper_enabled(self) -> bool:
        """Тумблер Piper-фолбэка озвучки (RAW piper_on; дефолт ВКЛ)."""
        try:
            raw = self.mass.config.get_raw_provider_config_value(
                self.instance_id, PIPER_ON_RAW
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("piper_enabled: конфиг недоступен: %s", exc)
            raw = None
        return raw_config_bool(raw, True)

    async def set_piper_enabled(self, enabled: bool) -> bool:
        """Сохранить тумблер Piper-фолбэка (POST /piper_on страницы :8888)."""
        flag = bool(enabled)
        raw_cfg = self.mass.config
        setter = raw_cfg.set_raw_provider_config_value
        res = setter(self.instance_id, PIPER_ON_RAW, "true" if flag else "false")
        if asyncio.iscoroutine(res):
            await res
        LOGGER.info("piper: локальный синтез озвучки → %s", "ВКЛ" if flag else "ВЫКЛ")
        return flag

    def player_timevol_raw(self) -> dict[str, str]:
        """RAW-строки расписаний {player_id: «22:3,08:5»} по живым плеерам.

        Ключи timevol_<player_id>; плеер БЕЗ ключа (или с пустым) получает
        TIMEVOL_DEFAULT — как поле по умолчанию Player.schedule sa_client
        ({0:10, 7:15, 9:20, 20:15, 22:5} задавалось каждому плееру из коробки).
        """
        out: dict[str, str] = {}
        try:
            players = self.mass.players.all_players()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("timevol raw: players listing failed: %s", exc)
            return out
        for p in players:
            if getattr(p, "is_web_player", False):
                continue
            raw = self.mass.config.get_raw_provider_config_value(
                self.instance_id, timevol_key(p.player_id)
            )
            value = str(raw or "").strip()
            out[p.player_id] = value if value else TIMEVOL_DEFAULT
        return out

    async def set_player_timevol(self, player_id: str, value: str) -> str:
        """Сохранить расписание плеера (POST /timevol страницы :8888).

        Строка канонизируется (parse_timevol → timevol_string, отсортировано
        по часам); пустое/некорректное = вернуть дефолт TIMEVOL_DEFAULT
        (расписания «нет» не бывает — как в sa_client, где дефолт задан
        каждому плееру). Рестарт НЕ нужен.
        """
        normalized = timevol_string(parse_timevol(value))
        self._update_config_value(timevol_key(player_id), normalized, immediate=True)
        LOGGER.info("timevol: плеер %s расписание → «%s»", player_id, normalized or "(нет)")
        return normalized

    async def set_buttons_toggles(self, enabled: list[str]) -> list[str]:
        """Сохранить включённые кнопки (POST /settings_buttons_save страницы :8888)."""
        normalized = buttons_string(enabled)
        self._update_config_value(CONF_BUTTONS, normalized, immediate=True)
        result = parse_buttons_string(normalized)
        LOGGER.info("buttons: включённые кнопки → %s", result)
        return result

    def voice_map_raw(self) -> str:
        """Карта «комната → УДЯ-id станции» (CONF_VOICE_MAP; '' = дефолт)."""
        try:
            raw = self.mass.config.get_raw_provider_config_value(
                self.instance_id, CONF_VOICE_MAP
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("voice_map_raw: конфиг недоступен: %s", exc)
            raw = None
        return str(raw or "").strip()

    def ya_cookies_raw(self) -> str:
        """Текущая строка кук Яндекса (CONF_YA_COOKIES; '' = не заданы)."""
        try:
            raw = self.mass.config.get_raw_provider_config_value(
                self.instance_id, CONF_YA_COOKIES
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("ya_cookies_raw: конфиг недоступен: %s", exc)
            raw = None
        return str(raw or "").strip()

    async def set_ya_cookies(self, cookies: str) -> str:
        """Сохранить куки Яндекса (логин по коду с телефона на /ya_cookies).

        Применяется сразу: voice_say (этап 2) будет читать значение при каждом
        вызове — рестарт моста не нужен.
        """
        value = (cookies or "").strip()
        self._update_config_value(CONF_YA_COOKIES, value, immediate=True)
        LOGGER.info(
            "ya_cookies: сохранено %s",
            "---" if not value else f"({len(value.split(';'))} кук)",
        )
        return value

    # --- root Ястанции (stations.py; страница :8888/stations) -------------------

    def stations_raw(self) -> str:
        """RAW-строка JSON хранилища станций (CONF_STATIONS; '' = пусто)."""
        try:
            raw = self.mass.config.get_raw_provider_config_value(
                self.instance_id, CONF_STATIONS
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("stations_raw: конфиг недоступен: %s", exc)
            raw = None
        return str(raw or "")

    async def set_stations_root(self, value: str) -> str:
        """Сохранить хранилище станций (страница :8888/stations; SECURE_STRING).

        Рестарт НЕ нужен: StationsManager сам перечитывает root перед каждым
        ssh-действием (parse_stations_root(stations_raw())).
        """
        value = value or ""
        self._update_config_value(CONF_STATIONS, value, immediate=True)
        LOGGER.info("stations: хранилище сохранено (%d байт)", len(value))
        return value

    async def factory_reset(self) -> None:
        """Полный сброс данных моста (кнопка /factory_reset на Настройках):
        логин, cookies, привязки комнат и станций к навыку «раз два»,
        кнопки-действия, tasker. WS-коннектор останавливается — восстановление
        через новый «Логин в яндекс». Плееры MA и библиотека не затрагиваются.
        """
        players: list = []
        try:
            players = list(self.mass.players.all_players())
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("factory_reset: список плееров: %s", exc)
        entry_keys = [
            CONF_CLOUD_TOKEN,
            CONF_YANDEX_UID,
            CONF_YA_COOKIES,
            CONF_ROOMS,
            CONF_BUTTONS,
            CONF_STATIONS,
            CONF_SKILL_ID,
        ]
        entry_keys += [f"room_{p.player_id}" for p in players]
        entry_keys += [player_buttons_key(p.player_id) for p in players]
        entry_keys += [timevol_key(p.player_id) for p in players]
        raw_keys = (
            "alice_rooms",
            "ma_hidden",
            "tasker_hidden",
            "tasker_refresh",
            "tasker_add_player_name",
            "tasker_ip",
            "tasker_port",
            TIMEVOL_ON_RAW,
        )
        for key in entry_keys:
            try:
                self._update_config_value(key, "", immediate=True)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("factory_reset: %s: %s", key, exc)
        raw_cfg = getattr(getattr(self, "mass", None), "config", None)
        for key in raw_keys:
            setter = getattr(raw_cfg, "set_raw_provider_config_value", None)
            if not callable(setter):
                continue
            try:
                res = setter(self.instance_id, key, "")
                if asyncio.iscoroutine(res):
                    await res
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("factory_reset: RAW %s: %s", key, exc)
        self.id_gen_uid = ""
        if getattr(self, "_connector", None):
            await self._connector.stop()
            self._connector = None
        LOGGER.warning("factory_reset: данные моста сброшены (логин/cookies/привязки/кнопки/tasker)")

    async def handle_async_init(self) -> None:
        """Асинхронная инициализация: собрать контекст и стартовать WS к облаку."""
        # при повторной инициализации (update_config) — гасим старый коннектор,
        # иначе останутся два параллельных WS (старый продолжит цикл reconnect)
        if getattr(self, "_connector", None):
            await self._connector.stop()
            self._connector = None

        url = (
            str(self.get_config_value(CONF_CLOUD_URL) or "").strip()
            or DEFAULT_CLOUD_URL
        )
        token = str(self.get_config_value(CONF_CLOUD_TOKEN) or "").strip()
        self.id_gen_uid = str(self.get_config_value(CONF_YANDEX_UID) or "").strip()
        rooms = self._collect_rooms()

        from .context import MassBridgeContext

        self.ctx: MassBridgeContext = MassBridgeContext(provider=self)

        # подсказка для настройки «Комнаты»: все MA-плееры с их player_id
        try:
            players_info = [
                f"{p.name} = {p.player_id}" for p in self.mass.players.all_players()
            ]
            if players_info:
                LOGGER.info(
                    "MA players available (для поля «Комнаты»: Комната:player_id):\n\t%s",
                    "\n\t".join(players_info),
                )
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("players listing failed: %s", exc)

        LOGGER.info(
            "YandexBridge init: uid=%s rooms=%s cloud=%s",
            self.id_gen_uid,
            {r: pid for r, pid in rooms.items()},
            url or "(не задан — коннектор не стартует)",
        )

        if url and token:
            from .cloud import CloudConnector

            self._connector = CloudConnector(self.ctx, url, token)
            self._connector.start()
            LOGGER.info("YandexBridge: cloud connector запущен")
        else:
            LOGGER.info("YandexBridge: cloud url/token не заданы — коннектор не стартует")

        # приёмник фраз станций /cmd (замена sa_client :8888; рестарт при re-init)
        if getattr(self, "_phrase_server", None):
            await self._phrase_server.stop()
            self._phrase_server = None
        raw_port = self.get_config_value(CONF_PHRASES_PORT)
        try:
            # None = ключа нет в сохранённом конфиге (старый инсталл) → дефолт 8888;
            # 0 = явно выключено пользователем
            phrases_port = 8888 if raw_port is None else int(raw_port)
        except (TypeError, ValueError):
            phrases_port = 8888
        if phrases_port > 0:
            from .phrases import PhraseServer

            self._phrase_server = PhraseServer(self.ctx, phrases_port)
            if await self._phrase_server.start():
                LOGGER.info(
                    "YandexBridge: phrase server запущен на :%s (/cmd) — станции: server=<ip>:%s",
                    phrases_port, phrases_port,
                )
            else:
                self._phrase_server = None
        else:
            LOGGER.info("YandexBridge: phrases_port=0 — приёмник фраз выключен")

        # менеджер root Ястанций живёт в PhraseServer (создаётся в start(),
        # гасится в stop()) — страницы /stations без сервера не бывает

    async def loaded_in_mass(self) -> None:
        """Вызывается после полной загрузки провайдера."""
        LOGGER.info("YandexBridge loaded")
        self._idle_dissolve_task = asyncio.create_task(
            self._idle_dissolve_loop(), name="yandex_bridge_idle_dissolve"
        )

    async def _idle_dissolve_loop(self) -> None:
        """Каждую минуту: разбор ЛЮБЫХ неиграющих universal-групп (владелец 22.12).

        Лок: пока выполняется команда моста — тик пропускается, чтобы
        шедуллер не разобрал группу посреди переключения/включения.
        """
        from . import ma_api

        while True:
            await asyncio.sleep(60)
            try:
                if ma_api.commands_running():
                    continue
                for name in await ma_api.dissolve_idle_groups(self.mass, self):
                    LOGGER.info(
                        "dissolve_idle: неиграющая universal-группа «%s» разобрана",
                        name,
                    )
            except Exception as exc:  # noqa: BLE001 — фон переживает всё
                LOGGER.warning("dissolve_idle failed: %s", exc)

    async def unload(self, is_removed: bool = False) -> None:
        """Остановка: закрыть WS к облаку и HTTP-приёмник фраз."""
        task = getattr(self, "_idle_dissolve_task", None)
        if task is not None:
            task.cancel()
            self._idle_dissolve_task = None
        if getattr(self, "_connector", None):
            await self._connector.stop()
            self._connector = None
        if getattr(self, "_phrase_server", None):
            await self._phrase_server.stop()
            self._phrase_server = None
        LOGGER.info("YandexBridge unloaded (is_removed=%s)", is_removed)

    async def update_config(self, config: ProviderConfig, changed_keys: set[str]) -> None:
        """Реакция на изменение настроек: рестарт коннектора (MA сам перегрузит провайдера)."""
        LOGGER.info("YandexBridge config changed: %s — перечитываю настройки", changed_keys)
        await self.handle_async_init()

    # --- страница провайдера (manifest "page") -------------------------------

    async def handle_page_request(self, request: web.Request, path: str) -> web.StreamResponse:
        """Страница «Комнаты и плееры»: GET — форма, POST /save — сохранить."""
        saved = False
        if request.method == "POST" and path.strip("/").endswith("save"):
            form = await request.post()
            rooms: dict[str, str] = {}
            for key, value in form.items():
                if key.startswith("room_") and str(value).strip():
                    rooms[str(value).strip()] = key[len("room_"):]
            self._update_config_value(CONF_ROOMS, rooms_string(rooms), immediate=True)
            await self.handle_async_init()
            saved = True
            LOGGER.info("YandexBridge page: комнаты сохранены (%s)", rooms)
        return web.Response(text=self._render_page(saved), content_type="text/html")

    def _render_page(self, saved: bool) -> str:
        """HTML страницы «Комнаты и плееры»: плеер → поле комнаты УДЯ."""
        players = sorted(self.mass.players.all_players(), key=lambda p: p.name)
        current = self.ctx.rooms if getattr(self, "ctx", None) else parse_rooms_string(
            str(self.get_config_value(CONF_ROOMS) or "")
        )
        known = sorted(set(KNOWN_ROOMS) | set(current.keys()))
        rows = []
        for p in players:
            room_value = html_mod.escape(current.get(p.player_id, ""))
            known_opts = "".join(
                f'<option value="{html_mod.escape(r)}"></option>' for r in known
            )
            rows.append(
                f"<tr><td>{html_mod.escape(p.name)}<br>"
                f"<small style='color:#888'>{html_mod.escape(p.player_id)}</small></td>"
                f"<td><input name='room_{html_mod.escape(p.player_id)}' value='{room_value}' "
                f"list='rooms_dl' placeholder='комната УДЯ'></td></tr>"
            )
        datalist = f"<datalist id='rooms_dl'>{known_opts}</datalist>"
        banner = (
            "<p style='color:green'><b>Сохранено — коннектор перезапущен.</b></p>" if saved else ""
        )
        return f"""<!doctype html><html lang=ru><head><meta charset=utf-8>
<title>Yandex Bridge — Комнаты и плееры</title><style>
body{{font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#222;background:#f7f7f7;margin:0;padding:16px}}
table{{border-collapse:collapse;background:#fff;box-shadow:0 1px 3px #0002}}
td{{border:1px solid #ddd;padding:8px 10px}}
input{{padding:6px;width:220px}}
button{{padding:8px 18px;background:#4a76a8;color:#fff;border:0;border-radius:4px;cursor:pointer;margin-top:12px}}
h3{{margin:18px 0 8px}} small{{color:#888}}
.help{{background:#fff;padding:12px;margin-top:16px;box-shadow:0 1px 3px #0002;max-width:640px}}
</style></head><body>
{banner}<h3>Связь «MA-плеер → комната УДЯ»</h3>
<form method=post action=./save><table>
<tr><th>Плеер MA</th><th>Комната УДЯ</th></tr>
{''.join(rows)}
</table>{datalist}
<button type=submit>Сохранить</button></form>
<p><small>После сохранения: обнови список устройств в приложении Яндекса
(Устройства → обновить) и назначь устройство «музыка» в комнату.</small></p>
<div class=help><b>Cloud token — как получить</b>
<p>1. Открой ссылку и авторизуйся Яндексом:<br>
<a href='https://oauth.yandex.ru/authorize?response_type=token&client_id=9aa97fffe29849bb945db5b82b3ee015'
target=_blank>oauth.yandex.ru/authorize?response_type=token&client_id=9aa97fffe29849bb945db5b82b3ee015</a></p>
<p>2. Яндекс покажет <b>access_token</b> в адресной строке (после #access_token=) —
скопируй его в поле <i>Cloud token</i> настроек провайдера.</p>
<p>3. Запасной вариант: токен лежит в config.json sa_client на .131
(ключ <i>yandexToken</i>). Токен периодически устаревает — если УДЯ перестал
отвечать, обнови по ссылке из п.1.</p></div>
</body></html>"""
