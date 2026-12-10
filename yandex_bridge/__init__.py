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

import html as html_mod
import logging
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
    BUTTONS_DEFAULT,
    CHANNEL_SOURCES,
    CONF_BUTTONS,
    CONF_CHANNEL_SOURCE,
    CONF_CLOUD_TOKEN,
    CONF_CLOUD_URL,
    CONF_PHRASES_PORT,
    CONF_RADIO_ORDER,
    CONF_ROOMS,
    CONF_YA_COOKIES,
    CONF_YANDEX_UID,
    DEFAULT_CLOUD_URL,
    KNOWN_ROOMS,
    buttons_string,
    channel_source,
    invert_rooms,
    merge_room_bindings,
    parse_buttons_string,
    parse_rooms_string,
    player_buttons_key,
    raw_config_bool,
    rooms_string,
)

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant_models.provider import ProviderManifest

    from .context import MassBridgeContext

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

        Для КАЖДОГО MA-плеера генерируется отдельное поле выбора комнаты УДЯ —
        значение сохраняется по ключу room_<player_id>. Старое общее поле
        CONF_ROOMS (строка «Комната:player_id, ...») читается как fallback.
        Браузерные web-плееры MA (is_web_player, например «Web (Opera on
        Linux)») не показываются: голос «комната …» играет на станциях.
        """
        entries: list[ConfigEntry] = [
            ConfigEntry(
                key=CONF_CLOUD_TOKEN,
                type=ConfigEntryType.SECURE_STRING,
                label="Cloud token",
                description=(
                    "Яндекс access_token. ПОЛУЧИТЬ: открой ссылку "
                    "https://oauth.yandex.ru/authorize?response_type=token"
                    "&client_id=9aa97fffe29849bb945db5b82b3ee015 — авторизуйся, "
                    "токен будет в адресной строке после #access_token=. "
                    "Запасной вариант: config.json sa_client на .131 (ключ yandexToken). "
                    "Токен периодически устаревает: если УДЯ перестал отвечать — обнови."
                ),
                default_value="",
            ),
            ConfigEntry(
                key=CONF_YANDEX_UID,
                type=ConfigEntryType.STRING,
                label="Yandex UID",
                description="Числовой uid владельца (входит в seed id устройств)",
                default_value="",
            ),
            ConfigEntry(
                key=CONF_PHRASES_PORT,
                type=ConfigEntryType.INTEGER,
                label="Порт фраз /cmd",
                description=(
                    "HTTP-приёмник фраз станций (замена sa_client :8888). "
                    "Станция шлёт GET /cmd?action=...&room=...&value=... и озвучивает "
                    "ответ. 8888 — как у sa_client (переключение bt.conf станций на "
                    "этот ip:порт); 0 — приёмник выключен. Порт занят чем-то другим — "
                    "провайдер продолжит работать без фраз."
                ),
                default_value=8888,
            ),
            ConfigEntry(
                key=CONF_CHANNEL_SOURCE,
                type=ConfigEntryType.STRING,
                label="Каналы",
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
                key=CONF_RADIO_ORDER,
                type=ConfigEntryType.STRING,
                label="Порядок каналов 1–9",
                description=(
                    "Какой по счёту записей соответствует «канал N» для источника "
                    "Favorite Radio stations (избранное = Radio station → Favorite "
                    "в UI MA). По алфавиту — стабильно; «недавно добавленные» — как "
                    "сортировка по умолчанию на странице Radio в UI MA (новое в "
                    "избранном становится каналом 1 и сдвигает остальные). "
                    "Для Shortcuts порядок всегда как в UI MA."
                ),
                default_value="name",
                options=[
                    ConfigValueOption(value=key, title=title)
                    for key, title in (
                        ("name", "По алфавиту"),
                        ("added_desc", "Недавно добавленные"),
                    )
                ],
            ),
            ConfigEntry(
                key=CONF_BUTTONS,
                type=ConfigEntryType.STRING,
                label="Устройства-Действия",
                description=(
                    "Какие кнопки-действия создавать в УДЯ (имена через запятую). "
                    "Кнопки создаются в комнатах, где у плеера включены «Действия» "
                    "(страница :8888, колонка «Действия» таблицы плееров; тот же "
                    "выбор на закладке «Устройства-Действия» :8888). После смены "
                    "обнови устройства в приложении Яндекса. Исполняются: Переключи "
                    "сюда, Дальше, Назад, Отдельно, Вместе, Повтор, Рандом."
                ),
                default_value=",".join(BUTTONS_DEFAULT),
            ),
            ConfigEntry(
                key=CONF_YA_COOKIES,
                type=ConfigEntryType.SECURE_STRING,
                label="Cookies Яндекса",
                description=(
                    "Куки аккаунта Яндекса (Session_id=…; …) для озвучки голосом "
                    "Алисы (план этапа 2: voice_say через облачные сценарии УДЯ). "
                    "Получаются кнопкой «Войти по коду с телефона» на закладке "
                    "«cookies яндекс» (:8888) — без копирования кук из браузера. "
                    "Пока voice_say не перенесён, поле просто хранит куки."
                ),
                default_value="",
            ),
        ]

        legacy = parse_rooms_string(str(self.get_config_value(CONF_ROOMS) or ""))
        legacy_by_pid = invert_rooms(legacy)
        try:
            players = sorted(self.mass.players.all_players(), key=lambda p: p.name)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("players listing failed: %s", exc)
            players = []
        for p in players:
            if getattr(p, "is_web_player", False):
                continue  # браузерный web-плеер MA — не цель для фраз «комната …»
            stored = str(self.get_config_value(f"room_{p.player_id}") or "").strip()
            if not stored:
                stored = legacy_by_pid.get(p.player_id, "")
            entries.append(
                ConfigEntry(
                    key=f"room_{p.player_id}",
                    type=ConfigEntryType.STRING,
                    label=f"Плеер {p.name} — комната УДЯ",
                    description=(
                        f"Комната УДЯ для фраз «комната …» этого плеера. "
                        f"player_id: {p.player_id}"
                    ),
                    default_value=stored,
                )
            )
            entries.append(
                ConfigEntry(
                    key=player_buttons_key(p.player_id),
                    type=ConfigEntryType.BOOLEAN,
                    label=f"Плеер {p.name} — Действия (кнопки УДЯ)",
                    description=(
                        "Создавать кнопки-действия УДЯ в комнате этого плеера "
                        "(«Переключи сюда», «Дальше», …). Тот же выбор — колонка "
                        "«Действия» на странице :8888."
                    ),
                    default_value=False,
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

    async def set_buttons_toggles(self, enabled: list[str]) -> list[str]:
        """Сохранить включённые кнопки (POST /settings_buttons_save страницы :8888)."""
        normalized = buttons_string(enabled)
        self._update_config_value(CONF_BUTTONS, normalized, immediate=True)
        result = parse_buttons_string(normalized)
        LOGGER.info("buttons: включённые кнопки → %s", result)
        return result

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

    async def loaded_in_mass(self) -> None:
        """Вызывается после полной загрузки провайдера."""
        LOGGER.info("YandexBridge loaded")

    async def unload(self, is_removed: bool = False) -> None:
        """Остановка: закрыть WS к облаку и HTTP-приёмник фраз."""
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
