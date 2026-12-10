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
