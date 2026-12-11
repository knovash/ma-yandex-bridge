"""Ключи config entries провайдера (Настройки → Провайдеры → Yandex Bridge (MA))."""

from __future__ import annotations

# WS-адрес облака sa_server (amvera), релей УДЯ-запросов
CONF_CLOUD_URL = "cloud_url"
# instanceToken этого клиента (выдаётся/регистрируется в облаке; см. TokenRegistry)
CONF_CLOUD_TOKEN = "cloud_token"
# числовой yandexUid владельца (входит в seed детерминированных id устройств)
CONF_YANDEX_UID = "yandex_uid"
# комнаты ma_client: «Комната:player_id» через запятую («Душ:ap1e2cdbba4f30,Улица:...»)
CONF_ROOMS = "rooms"
# порт HTTP-приёмника фраз станций /cmd (phrases.py); 0 = выключено.
# 8888 — порт java sa_client (совместимость bt.conf станций; MA в host-network).
CONF_PHRASES_PORT = "phrases_port"
# хранилище «root Ястанции» (stations.py): JSON в формате sa_client
# data/stations.json — {"stations":[…], "sshPassword":…, "yandexOui":[…]}.
# SECURE_STRING: внутри лежит пароль root станций; правится страницей
# :8888/stations (и руками в настройках провайдера).
CONF_STATIONS = "stations"
# порядок цифровых каналов УДЯ 1..9 = порядок «Избранного радио» MA:
# name — по алфавиту (sort_name; стабильно), added_desc — «недавно добавленные»
# (timestamp_added_desc; порядок по умолчанию на странице Radio в UI MA).
CONF_RADIO_ORDER = "radio_order"

# семантическое значение → ключ order_by серверного/клиентского library_items
# (SORT_KEYS из music_assistant/controllers/music/media/base.py).
RADIO_ORDERS = {
    "name": "sort_name",
    "added_desc": "timestamp_added_desc",
}
DEFAULT_RADIO_ORDER = "name"


def radio_order_key(value: str | None) -> str:
    """Семантическое значение настройки («name»/«added_desc») → order_by MA."""
    key = (value or "").strip() or DEFAULT_RADIO_ORDER
    return RADIO_ORDERS.get(key, RADIO_ORDERS[DEFAULT_RADIO_ORDER])


# Источник цифровых каналов УДЯ 1–9 (радио): избранное радио MA или закладки
# пользователя MA (Home → Shortcuts; prefs auth-пользователя sidebar.shortcuts).
CONF_CHANNEL_SOURCE = "channel_source"

# ключ значения → подпись (title) для dropdown'а в настройках провайдера и
# страницы статуса :8888 (названия — как в UI MA).
CHANNEL_SOURCES = {
    "favorite_radios": "Favorite Radio stations",
    "shortcuts": "Shortcuts",
}
DEFAULT_CHANNEL_SOURCE = "favorite_radios"


def channel_source(value: str | None) -> str:
    """Нормализовать значение источника каналов; неизвестное → favorite_radios."""
    key = (value or "").strip() or DEFAULT_CHANNEL_SOURCE
    return key if key in CHANNEL_SOURCES else DEFAULT_CHANNEL_SOURCE


# --- устройства-действия УДЯ (кнопки, закладка «Устройства-Действия») ----------
# Паритет java sa_client SettingsButtons.ToggleButton: имя кнопки = имя
# устройства devices.types.other в комнате; ключи-тумблеры страницы те же.

# все кнопки (первые 10 — java-enum SettingsButtons, описание = имя УДЯ-устройства;
# «Тише»/«Громче» — ma_client-добавки: шаг громкости плеера MA)
BUTTONS_ALL = (
    "Переключи сюда",
    "Что играет",
    "Дальше",
    "Назад",
    "Отдельно",
    "Вместе",
    "Повтор",
    "Рандом",
    "Где пульт",
    "Подключи пульт",
    "Тише",
    "Громче",
)

# шаг «Тише»/«Громче» в % громкости (как VOL_STEP фраз ma_vol_up/ma_vol_dn :8888)
BUTTONS_VOLUME_STEP = 10

# включены по умолчанию (значения java-enum: true у SWITCH_HERE/NEXT/BACK/
# SEPARATE/TOGETHER/REPEAT/SHUFFLE, false у WHAT_PLAYS/WHERE_REMOTE/CONNECT_REMOTE;
# ma_client «Тише»/«Громче» — false: включаются вручную на /settings_buttons)
BUTTONS_DEFAULT = (
    "Переключи сюда",
    "Дальше",
    "Назад",
    "Отдельно",
    "Вместе",
    "Повтор",
    "Рандом",
)

# кнопки, для которых в ma_client пока нет исполнения: «Что играет»/«Где пульт»
# требуют голосовой канал станции (voice_say — этап 2), «Подключи пульт» —
# LMS-пульт. Устройства создаются при включении тумблера, УДЯ-команда отвечает
# NOT_SUPPORTED_IN_CURRENT_MODE (как кнопки не-Дальше/Назад у MA в sa_client).
BUTTONS_UNSUPPORTED = ("Что играет", "Где пульт", "Подключи пульт")

# config-ключ со списком включённых кнопок (через запятую, имена = описания)
CONF_BUTTONS = "buttons"
# cookies аккаунта Яндекса (CONF_YA_COOKIES) — для voice_say (этап 2); получаются
# кнопкой «Войти по коду с телефона» на /ya_cookies (ya_login.YaPhoneLogin)
CONF_YA_COOKIES = "ya_cookies"

# префикс per-player ключа «Действия вкл/выкл» (паритет createButtons у плеера
# sa_client: кнопки создаются в комнатах, где есть плеер с включённым флагом)
# RAW-ключ «Отдельно» per-плеер: JSON {player_id: true} — пользовательский
# флаг «Отдельно» (SEPARATES для Tasker-refresh; паритет player.separate sa_client).
# Дефолт false; меняется кнопками «Отдельно/Вместе» и /cmd separate_on/off.
CONF_SEPARATES = "separates"

CONF_BUTTONS_PLAYER_PREFIX = "buttons_"

# шаг громкости (в %) кнопок Vol+/Vol− BT-пульта — глобально для всех пультов,
# настройка на странице /btremote :8888 (phrases.py). Отличается от
# BUTTONS_VOLUME_STEP: тот шаг у голосовых устройств «Тише»/«Громче» и фраз
# ma_vol_up/ma_vol_dn, этот — у кнопок пульта.
CONF_REMOTE_VOLUME_STEP = "remote_volume_step"
REMOTE_VOLUME_STEP_DEFAULT = 3


def player_buttons_key(player_id: str) -> str:
    """config-ключ флага «Действия» плеера: buttons_<player_id>."""
    return f"{CONF_BUTTONS_PLAYER_PREFIX}{player_id}"


def parse_buttons_string(raw: str | None) -> list[str]:
    """«Переключи сюда,Дальше,…» → включённые кнопки в каноничном порядке.

    Незнакомые имена отбрасываются, пустое значение → BUTTONS_DEFAULT
    (как в java: volatile-поля enum инициализируются значениями по умолчанию).
    """
    raw_names = {
        chunk.strip() for chunk in (raw or "").split(",") if chunk.strip()
    }
    if not raw_names:
        return list(BUTTONS_DEFAULT)
    return [name for name in BUTTONS_ALL if name in raw_names]


def buttons_string(enabled: list[str] | tuple[str, ...] | set[str]) -> str:
    """Включённые кнопки → строка для CONF_BUTTONS (каноничный порядок)."""
    enabled_set = set(enabled)
    return ",".join(name for name in BUTTONS_ALL if name in enabled_set)


def raw_config_bool(value, default: bool = False) -> bool:
    """BOOLEAN-значение конфига в любом виде (bool/'true'/'false'/None)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "да", "on")


def remote_volume_step(raw) -> int:
    """Шаг громкости кнопок Vol+/Vol− пульта из config-значения: int 1..100.

    «7»/7 → 7, мусор/пусто/None → REMOTE_VOLUME_STEP_DEFAULT, вне 1..100 → кламп.
    """
    try:
        step = int(str(raw).strip())
    except (TypeError, ValueError):
        return REMOTE_VOLUME_STEP_DEFAULT
    return max(1, min(100, step))

# адрес облака-релея (sa_server на amvera). Не меняется — пользователю не показывается.
# Хранится в конфиге провайдера (CONF_CLOUD_URL): если значение там есть — оно приоритетно
# (гибкость для dev/варианта B), иначе используется константа.
DEFAULT_CLOUD_URL = "wss://lyrion-yandex-bridge-novash.msk1.amvera.tech/ws"

# http-база того же домена (OAuth-брокер sa_server: GET /authorize, GET /token).
DEFAULT_CLOUD_HTTP_URL = "https://lyrion-yandex-bridge-novash.msk1.amvera.tech"


def cloud_http_url(cloud_url: str | None) -> str:
    """wss://host[/ws] → https://host — база OAuth-брокера sa_server.

    «Логин в яндекс» (phrases.py /auth) ведёт на <cloud_http>/authorize?state=...
    и опрашивает <cloud_http>/token?state=... (как LocalAuthBase у sa_client).
    """
    from urllib.parse import urlsplit

    raw = (cloud_url or "").strip()
    if not raw:
        return DEFAULT_CLOUD_HTTP_URL
    if raw.startswith("wss://"):
        raw = "https://" + raw[len("wss://"):]
    elif raw.startswith("ws://"):
        raw = "http://" + raw[len("ws://"):]
    parts = urlsplit(raw)  # отрезаем путь релея (/ws): OAuth-эндпоинты на корне домена
    return f"{parts.scheme}://{parts.netloc}"

# известные комнаты для подсказок (datalist) на странице провайдера
KNOWN_ROOMS = ["Душ", "Улица", "Спальня", "Гостиная", "Гараж", "Веранда", "Кухня", "Зал"]


# java-ключи ToggleButton (SettingsButtons sa_client) по имени кнопки —
# имена полей формы на странице «Устройства-Действия» :8888 (паритет renderForm)
BUTTONS_JAVA_KEYS = {
    "Переключи сюда": "TOGGLE_BUTTON_SWITCH_HERE",
    "Что играет": "TOGGLE_BUTTON_WHAT_PLAYS",
    "Дальше": "TOGGLE_BUTTON_NEXT",
    "Назад": "TOGGLE_BUTTON_BACK",
    "Отдельно": "TOGGLE_BUTTON_SEPARATE",
    "Вместе": "TOGGLE_BUTTON_TOGETHER",
    "Повтор": "TOGGLE_BUTTON_REPEAT",
    "Рандом": "TOGGLE_BUTTON_SHUFFLE",
    "Где пульт": "TOGGLE_BUTTON_WHERE_REMOTE",
    "Подключи пульт": "TOGGLE_BUTTON_CONNECT_REMOTE",
    # ma_client-кнопки громкости (ключи в конвенции ToggleButton)
    "Тише": "TOGGLE_BUTTON_VOLUME_DOWN",
    "Громче": "TOGGLE_BUTTON_VOLUME_UP",
}


def parse_rooms_string(raw: str | None) -> dict[str, str]:
    """«Душ:ap1e2...,Улица:apa...» → {«Душ»: «ap1e2...», ...}."""
    rooms: dict[str, str] = {}
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        room, _, player_id = chunk.partition(":")
        rooms[room.strip()] = player_id.strip() or room.strip()
    return rooms


def rooms_string(rooms: dict[str, str]) -> str:
    """Обратное преобразование {room: player_id} → строка для CONF_ROOMS."""
    return ",".join(f"{room}:{pid}" for room, pid in rooms.items())


def invert_rooms(rooms: dict[str, str]) -> dict[str, str]:
    """{room: player_id} → {player_id: room} (для поиска комнаты плеера)."""
    return {pid: room for room, pid in rooms.items()}


def merge_room_bindings(
    by_pid: dict[str, str], player_id: str, room: str | None
) -> dict[str, str]:
    """Новая карта привязок {player_id: room}: назначить/снять комнату (чистая).

    Пустая room = отвязать плеер. Дубли комнат (два плеера в одной) не
    запрещаются — как maPlayerRooms в sa_client: кого слушать, решает
    _collect_rooms (предпочитает доступный плеер).
    """
    out = dict(by_pid)
    room = (room or "").strip()
    if room:
        out[player_id] = room
    else:
        out.pop(player_id, None)
    return out
