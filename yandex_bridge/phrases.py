"""Приёмник фраз станций/Таскера: HTTP GET /cmd (замена java sa_client :8888).

Станция (bt.conf server=<ip-МА>:8888) шлёт /cmd?action=...&room=...&value=...
и ОЗВУЧИВАЕТ тело ответа (text/plain). Контракт совместим с HandlePathCmd.java:
- поиск/избранное: spotify_artist, spotify_track, spotify_album, spotify_playlist,
  favorite_name (MA-комната → player_id через ctx.resolve_player_id);
- радио: radio_station «(включи) радио X» — MA-поиск в Radio (библиотека → провайдеры),
  первый результат на плеер комнаты; необязательное «включи» срезается и тут тоже;
- команды плеера: ma_players, ma_state, ma_play_pause, ma_next, ma_prev, ma_volume,
  ma_vol_up, ma_vol_dn (порт MaCommands.java) и без префикса: play, pause, next,
  prev, volume, toggle_music, play_pause, volume_up/volume_dn, whats_playing/title,
  switch_room, switch_here; кнопки BT-пульта: channel&value=N (каналы УДЯ 1..9),
  next_channel, prev_channel — через ctx.do_command (тот же путь, что голос УДЯ);
- voice_say — озвучка голосом Алисы: облачный сценарий УДЯ (alice_say.py,
  порт YandexAliceSay sa_client, cookies CONF_YA_COOKIES + csrf quasar m-API);
  ответ "ALICE ok"/"ERROR …" (контракт commandslistener станции).
redirect=<path> → 302 (как в java: Таскер открывает URL из ответа).
Запуск: из провайдера (__init__.py → PhraseServer(ctx, port)), MA в host-network,
поэтому порт слушается прямо на хосте .112.

GET / — страница статуса (как главная sa_client): «Логин в яндекс» (кнопка → /auth),
состояние WS к облаку, комнаты, плееры MA с ВЫПАДАЮЩИМ СПИСКОМ комнат УДЯ
(как PageGeneral.playerRooms sa_client): комната → player_id сохраняется POST /rooms
(provider.set_player_room: room_<player_id> + legacy CONF_ROOMS, рестарт не нужен).
Колонка «Действия» — опция вкл/выкл кнопок-действий УДЯ плеера (паритет createButtons
sa_client): POST /buttons → provider.set_player_buttons (buttons_<player_id>).
Колонка «MA» — Скрыть/Показать плеер из списка на странице настроек провайдера
в MA: POST /ma_hide → RAW ma_hidden (JSON-список player_id).
Строка «Каналы» — источник цифровых каналов УДЯ 1–9 (Favorite Radio stations |
Shortcuts, как в UI MA), сохраняется POST /channels (provider.set_channel_source).
Комнаты для списков — из УДЯ GET /user/info (Authorization: OAuth <token>, как
Yandex.java sa_client); устройства скилла в этом ответе НЕ видны, поэтому
отдельного индикатора «в УДЯ» нет — см. подсказку на странице.
GET /settings_buttons — «Устройства-Действия», живые тумблеры ToggleButton
(SettingsButtons sa_client): какие кнопки создавать → POST /settings_buttons_save
(provider.set_buttons_toggles, CONF_BUTTONS).
GET /auth — OAuth-вход через брокер sa_server (как LocalAuthYandex.java): 302 на
<cloud>/authorize?state=<uuid>, фон опрашивает <cloud>/token?state=... (3 мин),
пришедший токен сохраняется в конфиг провайдера, WS-коннектор перезапускается.
"""

from __future__ import annotations

import asyncio
import html as html_mod
import json
import logging
import re
import socket
import struct
import time
import urllib.parse
import uuid
from pathlib import Path

import aiohttp
from aiohttp import web

try:
    from . import ma_api
    from . import stations as stations_mod
    from . import timevol as timevol_mod
    from . import ya_login
    from . import alice_say
    from . import dialogs_share
    from . import requests_log
    from . import device_ids as device_ids_mod
    from . import alice_handler
    from .config import (
        BUTTONS_ALL,
        BUTTONS_DEFAULT,
        BUTTONS_JAVA_KEYS,
        CHANNEL_SOURCES,
        CONF_CLOUD_TOKEN,
        CONF_CLOUD_URL,
        CONF_REMOTE_VOLUME_STEP,
        CONF_SKILL_ID,
        CONF_SKILL_ID,
        CONF_CLEAR_QUEUE,
        CONF_VOICE_MAP,
        CLEAR_QUEUE_DEFAULT,
        CONF_TIMEVOL_WINDOW,
        TIMEVOL_WINDOW_DEFAULT_MIN,
        clear_queue_enabled,
        CONF_YANDEX_UID,
        DEFAULT_CHANNEL_SOURCE,
        radio_order_key,
        DEFAULT_CLOUD_URL,
        KNOWN_ROOMS,
        REMOTE_VOLUME_STEP_DEFAULT,
        SKILL_ID_DEFAULT,
        channel_source,
        cloud_http_url,
        invert_rooms,
        remote_volume_step,
    )
    from .ya_login import (
        cookie_names as _cookie_names,
        extract_cookies as _extract_cookies,
        login_from_cookies as _login_from_cookies,
        missing_required_cookies as _missing_required_cookies,
    )
except ImportError:  # standalone-загрузка модуля по файлу (тесты, scripts/local_run.py)
    import ma_api  # type: ignore[no-redef]
    import stations as stations_mod  # type: ignore[no-redef]
    import timevol as timevol_mod  # type: ignore[no-redef]
    import ya_login  # type: ignore[no-redef]
    import alice_say  # type: ignore[no-redef]
    import dialogs_share  # type: ignore[no-redef]
    import requests_log  # type: ignore[no-redef]
    import alice_handler  # type: ignore[no-redef]
    import device_ids as device_ids_mod  # type: ignore[no-redef]
    from config import (  # type: ignore[no-redef]
        BUTTONS_ALL,
        BUTTONS_DEFAULT,
        BUTTONS_JAVA_KEYS,
        CHANNEL_SOURCES,
        CONF_CLOUD_TOKEN,
        CONF_CLOUD_URL,
        CONF_REMOTE_VOLUME_STEP,
        CONF_SKILL_ID,
        CONF_CLEAR_QUEUE,
        CONF_VOICE_MAP,
        CONF_TIMEVOL_WINDOW,
        CONF_YANDEX_UID,
        DEFAULT_CHANNEL_SOURCE,
        radio_order_key,
        DEFAULT_CLOUD_URL,
        KNOWN_ROOMS,
        REMOTE_VOLUME_STEP_DEFAULT,
        SKILL_ID_DEFAULT,
        TIMEVOL_WINDOW_DEFAULT_MIN,
        CLEAR_QUEUE_DEFAULT,
        channel_source,
        clear_queue_enabled,
        cloud_http_url,
        invert_rooms,
        remote_volume_step,
    )
    from ya_login import (  # type: ignore[no-redef]
        cookie_names as _cookie_names,
        extract_cookies as _extract_cookies,
        login_from_cookies as _login_from_cookies,
        missing_required_cookies as _missing_required_cookies,
    )

LOGGER = logging.getLogger(__name__)

# v9.4.7: кэш ответов btpoll (ip → (ts, маркер)) — несколько открытых вкладок
# «root Ястанции» читают маркер сопряжения из одного чтения за 2с, не плодя
# SSH-сессии на каждую
_BTPOLL_CACHE: dict[str, tuple[float, str]] = {}

VOL_STEP = 10  # шаг ma_vol_up/ma_vol_dn (кнопки пульта Vol+/Vol− — CONF_REMOTE_VOLUME_STEP)

# optimistic-громкость пульта: плеер (HomePod) сообщает новый уровень в MA с
# задержкой, поэтому быстрые Vol+/Vol− подряд читали бы устаревший уровень и
# «съедали» нажатие. Храним последний установленный уровень (player_id →
# (monotonic, level)): в течение TTL после set считаем шаг от него, а не от
# (возможно отставшего) состояния MA; когда состояние подтянулось (совпало) или
# TTL истёк — снова живой уровень. Компромисс: внешняя смена громкости в
# течение TTL после нажатия пульта будет перекрыта следующим нажатием.
# Резерв пишется ДО await volume_set (и откатывается при сбое), чтобы
# перекрывающиеся запросы не вычислили шаг от одной и той же старой базы.
_REMOTE_LAST_VOL: dict[str, tuple[float, int]] = {}
_REMOTE_LAST_VOL_TTL = 10.0
# поллинг /token после входа через Яндекс (как LocalAuthBase sa_client: 3с × 60 = 3 мин)
AUTH_POLL_INTERVAL_S = 3
AUTH_POLL_ATTEMPTS = 60
# УДЯ API: комнаты и устройства владельца (как sa_client Yandex.java)
YANDEX_IOT_INFO_URL = "https://api.iot.yandex.net/v1.0/user/info"

PAGE_TITLE = "Music Assistant Yandex Bridge"
# ряд закладок в шапке (как pageOuter java sa_client): Настройки = статус/настройки моста
PAGE_TABS = (
    ("/", "Настройки"),
    ("/settings_buttons", "Кнопки действия"),
    ("/razdva", "Раз Два"),
    ("/tasker", "Tasker"),
    ("/btremote", "BT remote"),
    ("/stations", "root Ястанции"),
    ("/ya_cookies", "Cookies"),
    ("/music", "Дашборд HA"),
    ("/command_table", "Таблица команд"),
    ("/requests", "История"),
)

# Таблица команд на :8888 — 1:1 как comparison_commands.xlsx владельца:
# те же строки, тот же порядок, примеры фраз дословно (включая пустые
# строки-разделители секций). Колонки: (фраза, навык «Раз Два»,
# «Свои» (рут /cmd), кнопка УДЯ, действие).
COMMAND_TABLE_ROWS = (
    ("«что играет»", "алиса скажи раз два что играет", "алиса  что играет", "Что играет", "ответит что играет"),
    ("«дальше»", "алиса скажи раз два дальше", "алиса дальше", "Дальше", "следующий трек"),
    ("«назад»", "алиса скажи раз два назад", "алиса назад", "Назад", "предыдущий трек"),
    ("повтор", "алиса скажи раз два повтор", "алиса повтор", "Повтор", "переключатель повтора"),
    ("рандом", "алиса скажи раз два рандом", "алиса рандом", "Рандом", "переключатель случайно"),
    ("«переключи сюда»", "алиса скажи раз два переключи сюда", "алиса переключи сюда", "Переключи сюда", "переключить сюда музыку с другого играющего или из спотифай. другие группы разорвать и остановить"),
    ("«переключи музыку в X»", "алиса скажи раз два преключи музыку в спальню", "алисаа преключи музыку в спальню", "❌", "переключить музыку в комнату или в колонку. другие выключить"),
    ("", "", "", "", ""),
    ("исполнитель", "алиса скажи раз два включи kraftwerk", "❌", "❌", "поиск артиста только в спотифай top tracks"),
    ("альбом", "алиса скажи раз два включи альбом depechemode violator", "❌", "❌", "поиск альбома только в спотифай"),
    ("трек", "алиса скажи раз два включи трек найк борзов лошадка", "❌", "❌", "поиск трека только в спотифай"),
    ("плейлист", "алиса скажи раз два включи плейлист новогодние песни", "❌", "❌", "поиск плейлиста только в спотифай"),
    ("", "", "", "", ""),
    ("исполнитель", "алиса скажи раз два спотифай kraftwerk", "алиса спотифай kraftwerk", "❌", "поиск артиста только в спотифай top tracks"),
    ("альбом", "алиса скажи раз два спотифай альбом depechemode violator", "алиса спотифай альбом depechemode violator", "❌", "поиск альбома только в спотифай"),
    ("трек", "алиса скажи раз два спотифай трек найк борзов лошадка", "алиса спотифай трек найк борзов лошадка", "❌", "поиск трека только в спотифай"),
    ("плейлист", "алиса скажи раз два спотифай плейлист новогодние песни", "алиса спотифай плейлист новогодние песни", "❌", "поиск плейлиста только в спотифай"),
    ("", "", "", "", ""),
    ("радио", "алиса скажи раз два (включи) радио deep space", "алиса радио deep space", "❌", "поиск deep space в radio"),
    ("избранное", "алиса скажи раз два (включи) избранное deep space", "алиса избранное deep space", "❌", "поиск только в избранном shortcuts или favorite radio stations"),
    ("", "", "", "", ""),
    ("исполнитель", "алиса скажи раз два (найди | файл | диск) kraftwerk", "алиса (найди | файл | диск) kraftwerk", "❌", "поиск только на диске, если диска нет то глобально в библиотеке ма"),
    ("альбом", "алиса скажи раз два (найди | файл | диск) альбом depechemode violator", "алиса (найди | файл | диск) альбом depechemode violator", "❌", "поиск только на диске, если диска нет то глобально в библиотеке ма"),
    ("трек", "алиса скажи раз два (найди | файл | диск) трек найк борзов лошадка", "алиса  (найди | файл | диск) трек найк борзов лошадка", "❌", "поиск только на диске, если диска нет то глобально в библиотеке ма"),
    ("плейлист", "алиса скажи раз два (найди | файл | диск) плэйлист новогодний", "алиса (найди | файл | диск) плэйлист новогодний", "❌", "поиск только на диске, если диска нет то глобально в библиотеке ма"),
    ("", "", "", "", ""),
    ("«это комната X»", "алиса скажи раз два это комната гостиная", "❌", "❌", "обязательно для раз два настройка комнаты"),
    ("«выбери колонку Y»", "алиса скажи раз два выбери колонку homepod2", "алиса выбери колонку homepod2", "❌", "выбор плеера ма в комнате"),
    ("«лимит N»", "алиса скажи раз два (установи) лимит(ограничение)(громкости) 70", "алиса (установи) лимит(ограничение)(громкости) 70", "❌", "установить ограничение емаксимальной громкости плеера 70"),
    ("«какой лимит»", "алиса скажи раз два какой лимит(ограничение)(громкости)", "алиса какой лимит(ограничение)(громкости)", "❌", "ответить: сейчас громкость X"),
    ("«помощь»", "алиса скажи раз два помощь", "❌", "❌", "требование яндекс для раз два"),
)

# Расхождения таблицы с кодом (механизм сверки: ключ — подстрока фразы
# навыка, значение — {колонка: комментарий}; ячейка рендерится красным
# с пометкой). 2026-12-13 код приведён к таблице Excel — список пуст;
# заполняется при очередной сверке, если что-то разъедется.
COMMAND_TABLE_ISSUES: dict[str, dict[int, str]] = {}
# раскладка кнопок BT-пультов рутованных станций (как renderBtSettings sa_client)
BT_REMOTE_KEYS = (
    ("OK", "Play / Pause"),
    ("VOL+ / VOL−", "Громкость плеера комнаты +/−"),
    ("◀ (влево)", "Предыдущий трек"),
    ("▶ (вправо)", "Следующий трек"),
    ("▲ (вверх)", "Предыдущий канал"),
    ("▼ (вниз)", "Следующий канал"),
    ("Home", "«Переключи сюда» (музыку в эту комнату)"),
    ("Search", "«Что играет» (голосовой ответ)"),
    ("1 … 9, 0", "Каналы №1…№10"),
)


# JS дашборда «Музыка» (/music): fetch /cmd — найденное сразу включается на
# плеере выбранной комнаты (plain-строка, НЕ f-string: фигурные скобки JS).
_MUSIC_JS = """
<script>
function musAction(kind) {
  if (kind === 'fav') return 'favorite_name';
  if (kind === 'radio') return 'radio_station';
  return 'spotify_' + document.getElementById('m_type').value;
}
function musInput(kind) {
  return document.getElementById(kind === 'spotify' ? 'm_spotify'
         : kind === 'fav' ? 'm_fav' : 'm_radio');
}
async function musGo(kind) {
  var room = document.getElementById('m_room').value;
  var q = musInput(kind).value.trim();
  var out = document.getElementById('m_out');
  if (!q) { out.textContent = 'введите запрос'; return; }
  try { localStorage.setItem('mus_room', room); } catch (e) {}
  out.textContent = 'ищу «' + q + '» на «' + room + '» …';
  try {
    var r = await fetch('/cmd?action=' + musAction(kind) +
                        '&room=' + encodeURIComponent(room) +
                        '&value=' + encodeURIComponent(q));
    var t = (await r.text()).trim();
    out.textContent = t.indexOf('ERROR') === 0 ? '⚠ ' + t : '▶ ' + t;
  } catch (e) {
    out.textContent = '⚠ ошибка сети: ' + e;
  }
}
(function () {
  try {
    var saved = localStorage.getItem('mus_room');
    if (saved) {
      var sel = document.getElementById('m_room');
      for (var i = 0; i < sel.options.length; i++) {
        if (sel.options[i].value === saved) { sel.selectedIndex = i; break; }
      }
    }
  } catch (e) {}
  [['m_spotify', 'spotify'], ['m_fav', 'fav'], ['m_radio', 'radio']].forEach(function (p) {
    document.getElementById(p[0]).addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter') { ev.preventDefault(); musGo(p[1]); }
    });
  });
})();
async function musMdns() {
  var out = document.getElementById('m_out');
  out.textContent = 'mDNS-опрос плееров (_airplay/_raop)…';
  try {
    var r = await fetch('/music_mdns_wakeup', {method: 'POST'});
    var j = await r.json();
    out.textContent = (j.ok ? '✔ ' : '⚠ ') + (j.result || j.error || '');
  } catch (e) {
    out.textContent = '⚠ ' + e;
  }
}
</script>
"""


def _mdns_query_packet(names: list[str]) -> bytes:
    """Собрать mDNS-запрос (PTR, IN) для списка имён — ответ придёт мультикастом."""
    pkt = struct.pack(">HHHHHH", 0, 0, 0, len(names), 0, 0)
    for name in names:
        for label in name.split("."):
            raw = label.encode()
            pkt += bytes([len(raw)]) + raw
        pkt += b"\x00" + struct.pack(">HH", 12, 1)
    return pkt


async def _mdns_wakeup_burst() -> str:
    """Разбудить AirPlay-плееры: 4 mDNS-опроса _airplay/_raop с шагом 1 с.

    После старта MA часть mDNS-событий теряется (DiscoveryController ещё
    не готов — «DiscoveryController is not initialized» в логе), и
    HomePod-ы появляются только на следующих спонтанных анонсах (минуты).
    Опрос из любого процесса хоста (MA в network=host) заставляет
    устройства ответить мультикастом, который уже работающий MA слышит
    и регистрирует плееры за секунды.
    """
    pkt = _mdns_query_packet(["_airplay._tcp.local", "_raop._tcp.local"])
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sent = 0
    try:
        for _ in range(4):
            sock.sendto(pkt, ("224.0.0.251", 5353))
            sent += 1
            await asyncio.sleep(1)
    finally:
        sock.close()
    return f"отправлено {sent} mDNS-опросов (_airplay/_raop) на 224.0.0.251:5353"


_MUSIC_HA_DEFAULTS = {
    "ha_host": "192.168.1.112",
    "ssh_port": "22",
    "ssh_user": "root",
    "ssh_password": "",
    "container": "homeassistant",
}


def _music_ha_settings() -> dict:
    """Настройки установки «Музыки» в HA (data/music_ha.json рядом с модулем)."""
    path = Path(__file__).parent / "data" / "music_ha.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — нет файла/битый json → дефолты
        return dict(_MUSIC_HA_DEFAULTS)


def _music_ha_settings_from_form(form) -> dict:
    """Настройки из формы страницы /music (+ сохранение в data/music_ha.json).

    Пустой пароль в форме = оставить сохранённый (не затирать).
    """
    saved = _music_ha_settings()
    st = {}
    for key in _MUSIC_HA_DEFAULTS:
        value = str(form.get(key) or "").strip()
        if key == "ssh_password" and not value:
            value = saved.get("ssh_password") or ""
        st[key] = value
    st["ssh_port"] = st.get("ssh_port") or "22"
    st["ssh_user"] = st.get("ssh_user") or "root"
    st["container"] = st.get("container") or "homeassistant"
    path = Path(__file__).parent / "data" / "music_ha.json"
    path.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    return st


def _music_ha_unpack_script() -> str:
    """Скрипт на хосте HA: распаковать код интеграции + рестарт HA."""
    return (
        "tar xzf /tmp/ma_music.tar.gz.bak -C /usr/share/hassio/homeassistant/custom_components && "
        "rm -f /tmp/ma_music.tar.gz.bak && "
        "docker restart homeassistant && echo UNPACK_OK"
    )


def _music_ha_dashboard_script() -> str:
    """Скрипт на хосте HA: забрать готовые yaml + рестарт HA."""
    return (
        "mkdir -p /usr/share/hassio/homeassistant/dashboards && "
        "cp /tmp/music.yaml /usr/share/hassio/homeassistant/dashboards/music.yaml && "
        "cp /tmp/configuration.yaml.new /usr/share/hassio/homeassistant/configuration.yaml && "
        "rm -f /tmp/music.yaml /tmp/configuration.yaml.new && "
        "docker restart homeassistant && echo DASHBOARD_OK"
    )


def _music_ha_insert_dashboard_registration(cfg: str) -> tuple[str, str]:
    """Добавить регистрацию lovelace-music в текст configuration.yaml.

    Возвращает (новый текст, сообщение); идемпотентно.
    """
    if "lovelace-music" in cfg:
        return cfg, "регистрация lovelace-music уже есть в configuration.yaml"
    block = (
        "    lovelace-music:\n"
        "      mode: yaml\n"
        "      title: Музыка\n"
        "      icon: mdi:music\n"
        "      show_in_sidebar: true\n"
        "      filename: dashboards/music.yaml\n"
    )
    anchor = "  dashboards:\n"
    if anchor in cfg:
        return cfg.replace(anchor, anchor + block, 1), "регистрация lovelace-music добавлена"
    return (
        cfg.rstrip() + "\n\nlovelace:\n  dashboards:\n" + block,
        "регистрация lovelace-music добавлена (секция lovelace создана)",
    )


_MUSIC_DASHBOARD_YAML = """title: Музыка
views:
  - title: Музыка
    path: music
    cards:
      - type: entities
        title: Поиск в Spotify
        entities:
          - entity: select.dom_ma_music_player
            name: Плеер / комната
            icon: mdi:speaker
          - entity: text.dom_ma_music_artist
            name: Исполнитель
            icon: mdi:artist
      - type: button
        entity: button.dom_ma_music_play
        name: Включить на плеере
        icon: mdi:play-circle
        show_state: false
      - type: entities
        title: Сейчас играет
        entities:
          - entity: sensor.dom_ma_music_now_playing
            name: Что играет
            icon: mdi:music-note
"""


def _music_ha_fieldset(ha: dict, bridge_addr: str) -> str:
    """Блок «Установка в Home Assistant» на странице /music.

    Шаг 1 — код интеграции ma_music на хост HA (ssh_put tar.gz +
    tar xzf в /config/custom_components + рестарт HA);
    шаг 2 — пользователь добавляет интеграцию через UI HA
    (Настройки → Устройства → MA Music, адрес моста {bridge_addr});
    шаг 3 — дашборд: dashboards/music.yaml + регистрация lovelace-music.
    """

    def esc(key: str) -> str:
        return html_mod.escape(str(ha.get(key) or _MUSIC_HA_DEFAULTS.get(key, "")))

    return (
        '<fieldset><legend><b>Установка в Home Assistant (SSH на хост HA)</b></legend>'
        '<p style="margin:4px 0 10px"><small>'
        "Шаг 1 «Распаковать дашборд» — код интеграции ma_music в "
        "/config/custom_components + рестарт HA. "
        "Шаг 2 — в HA: Настройки → Устройства → Добавить интеграцию → "
        "<b>MA Music (мост ma_client)</b> → адрес моста <b>"
        + html_mod.escape(bridge_addr)
        + "</b> → Подтвердить (диалог сам проверит мост). "
        "Шаг 3 «Создать дашборд» — dashboards/music.yaml + пункт «Музыка» "
        "в сайдбаре HA.</small></p>"
        '<form id="mus_ha_form">'
        '<div class="mus-row"><span class="mus-lbl">Адрес HA-хоста</span>'
        '<input id="mus_ha_host" name="ha_host" class="mus-q" value="'
        + esc("ha_host")
        + '"></div>'
        '<div class="mus-row"><span class="mus-lbl">SSH порт / логин</span>'
        '<input id="mus_ha_port" name="ssh_port" class="mus-q" style="max-width:90px" value="'
        + esc("ssh_port")
        + '">'
        '<input id="mus_ha_user" name="ssh_user" class="mus-q" style="max-width:120px" value="'
        + esc("ssh_user")
        + '"></div>'
        '<div class="mus-row"><span class="mus-lbl">Пароль SSH хоста</span>'
        '<input id="mus_ha_pwd" name="ssh_password" type="password" class="mus-q" value="'
        + esc("ssh_password")
        + '"></div>'
        '<div class="mus-row"><span class="mus-lbl">Контейнер HA</span>'
        '<input id="mus_ha_container" name="container" class="mus-q" value="'
        + esc("container")
        + '"></div>'
        '<div class="mus-row">'
        '<button type="button" class="btn" onclick="musHa(\'unpack\')">1. Распаковать дашборд</button>'
        '<button type="button" class="btn" onclick="musHa(\'dashboard\')">2. Создать дашборд</button>'
        "</div>"
        '<div id="mus_ha_out" class="mus-out">&nbsp;</div>'
        "</form>"
        "<script>\n"
        "async function musHa(kind) {\n"
        '  var out = document.getElementById("mus_ha_out");\n'
        '  var fd = new FormData(document.getElementById("mus_ha_form"));\n'
        '  out.textContent = kind === "unpack"\n'
        '    ? "распаковка кода интеграции на хост HA и рестарт HA…"\n'
        '    : "создание дашборда и рестарт HA…";\n'
        "  try {\n"
        '    var r = await fetch("/music_ha_" + kind, {method: "POST", body: fd});\n'
        "    var j = await r.json();\n"
        '    out.textContent = (j.ok ? "✔ " : "⚠ ") + (j.result || j.error || "");\n'
        "  } catch (e) {\n"
        '    out.textContent = "⚠ " + e;\n'
        "  }\n"
        "}\n"
        "</script>"
        "</fieldset>"
    )


def _page_shell(active: str, subheader: str, inner: str) -> str:
    """Каркас страницы как в java sa_client (PageIndex.pageOuter): тёмная шапка,
    ряд закладок .lms-tabs (активная подсвечена), подзаголовок страницы и белый
    контейнер контента."""
    tabs = "".join(
        f'<a class="lms-tab{" active" if href == active else ""}" '
        f'href="{href}">{html_mod.escape(title)}</a>'
        for href, title in PAGE_TABS
    )
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{PAGE_TITLE}</title><style>
body{{font-family:Arial,Helvetica,sans-serif;font-size:13px;color:#333;margin:0;padding:0;background:#f4f4f4}}
.lms-header{{background:#222;padding:10px 20px;color:#fff;display:flex;align-items:center}}
.lms-header h1{{font-size:18px;margin:0;font-weight:normal;letter-spacing:1px}}
.lms-tabs{{background:#333;padding:0 20px;display:flex;flex-wrap:wrap;gap:2px}}
.lms-tab{{padding:8px 15px;color:#ccc;background:#444;font-size:12px;cursor:pointer;border-bottom:2px solid transparent;text-decoration:none}}
.lms-tab:hover{{color:#fff;background:#4d4d4d}}
.lms-tab.active{{background:#555;color:#fff;border-bottom:2px solid #fff}}
.lms-subheader{{background:#555;color:#fff;padding:8px 20px;font-weight:bold;font-size:14px}}
.lms-container{{background:#fff;margin:20px;padding:20px;border:1px solid #ccc;box-shadow:0 1px 3px rgba(0,0,0,0.1)}}
fieldset{{border:1px solid #ccc;margin-bottom:20px;padding:15px}}
legend{{font-weight:bold;color:#333;padding:0 5px;font-size:14px}}
table{{border-collapse:collapse;background:#fff}}
td{{border:1px solid #ddd;padding:8px 10px;vertical-align:top}}
td:first-child{{font-weight:bold;color:#444}}
th{{border:1px solid #ddd;padding:6px 10px;background:#eee;text-align:left}}
a{{color:#005a9e;text-decoration:none}} a:hover{{text-decoration:underline}}
p{{margin:8px 0}}
code{{background:#f0f0f0;padding:1px 5px;border-radius:3px}}
.btn{{display:inline-block;background:#4a76a8;color:#fff;padding:8px 18px;border-radius:4px;cursor:pointer}}
.btn:hover{{background:#3d6288;text-decoration:none}}
.btn-s{{padding:2px 10px;border:1px solid #4a76a8;background:#eef3fa;color:#333;border-radius:4px;cursor:pointer}}
select{{padding:4px;font-size:13px}}
input,button{{font-size:13px}}
ul{{margin:8px 0;padding-left:22px}}
h3{{margin:4px 0 12px}} small{{color:#888}}
</style></head><body>
<div class="lms-header"><h1>{PAGE_TITLE}</h1></div>
<div class="lms-tabs">{tabs}</div>
<div class="lms-subheader">{html_mod.escape(subheader)}</div>
<div class="lms-container">{inner}
</div></body></html>"""


class PhraseServer:
    """aiohttp-сервер /cmd внутри MA ( host-network → станции бьют напрямую)."""

    def __init__(self, ctx, port: int = 8888) -> None:
        """ctx — MassBridgeContext (rooms/mass), port — порт слушателя."""
        self.ctx = ctx
        self.port = int(port)
        self._runner: web.AppRunner | None = None
        self._auth_tasks: set[asyncio.Task] = set()
        # менеджер root Ястанций (таймер статуса/репойнта; создаётся в start())
        self.stations_mgr: stations_mod.StationsManager | None = None
        # флоу «Войти по коду с телефона» (YandexQrLogin sa_client): куки —
        # в конфиг провайдера сразу (ya_login.CONF_YA_COOKIES через set_ya_cookies)
        self.ya_flow = ya_login.YaPhoneLogin(save_cookies=self._save_ya_cookies)

    async def start(self) -> bool:
        """Поднять HTTP-сервер. False = не удалось занять порт (не роняет провайдер)."""
        app = web.Application()
        app.router.add_get("/cmd", self._handle_cmd)
        app.router.add_get("/auth", self._handle_auth)
        app.router.add_post("/rooms", self._handle_room_set)
        app.router.add_post("/timevol_window", self._timevol_window_save)
        app.router.add_post("/clear_queue", self._clear_queue_save)
        app.router.add_post("/channels", self._handle_channel_set)
        app.router.add_post("/jsonrpc.js", self._handle_jsonrpc)
        app.router.add_get("/jsonrpc.js", self._handle_jsonrpc)
        app.router.add_post("/buttons", self._handle_player_buttons)
        app.router.add_post("/settings_buttons_save", self._handle_buttons_save)
        app.router.add_post("/timevol", self._handle_player_timevol)
        app.router.add_post("/timevol_on", self._handle_timevol_on)
        app.router.add_post("/ya_qr_start", self._handle_ya_qr_start)
        app.router.add_post("/ya_qr_code", self._handle_ya_qr_code)
        app.router.add_post("/ya_cookies_save", self._handle_ya_cookies_save)
        app.router.add_post("/voice_map_save", self._handle_voice_map_save)
        app.router.add_get("/", self._handle_root)
        app.router.add_post("/factory_reset", self._handle_factory_reset)
        app.router.add_get("/command_table", self._handle_command_table)
        app.router.add_get("/music", self._handle_music)
        app.router.add_get("/rooms.json", self._handle_rooms)
        app.router.add_get("/status.json", self._handle_status_json)
        app.router.add_post("/music_ha_unpack", self._handle_music_ha_unpack)
        app.router.add_post("/music_ha_dashboard", self._handle_music_ha_dashboard)
        app.router.add_post("/music_mdns_wakeup", self._handle_music_mdns_wakeup)
        app.router.add_get("/btremote", self._handle_btremote)
        app.router.add_get("/btreceiver", self._handle_btreceiver)
        app.router.add_post("/btremote", self._handle_btremote)
        app.router.add_post("/btremote_on", self._handle_btremote_host)
        app.router.add_post("/btremote_off", self._handle_btremote_host)
        app.router.add_post("/btremote_pair", self._handle_btremote_pair)
        app.router.add_post("/btremote_room", self._handle_btremote_room)
        app.router.add_get("/stations", self._handle_stations)
        app.router.add_post("/stations", self._handle_stations)
        app.router.add_post("/player_rename", self._handle_player_rename)
        app.router.add_get("/tasker", self._handle_tasker)
        app.router.add_post("/tasker_save", self._handle_tasker_save)
        app.router.add_post("/tasker_hide", self._handle_tasker_hide)
        app.router.add_post("/ma_hide", self._handle_ma_hide)
        app.router.add_get("/settings_buttons", self._handle_buttons)
        app.router.add_get("/alice_debug", self._handle_alice_debug)
        app.router.add_get("/tts/{name}", self._handle_tts_file)
        app.router.add_post("/piper_on", self._handle_piper_on)
        app.router.add_get("/ya_cookies", self._handle_ya_cookies)
        app.router.add_get("/requests", self._handle_requests)
        app.router.add_post("/requests_clear", self._handle_requests_clear)
        app.router.add_get("/razdva", self._handle_razdva)
        app.router.add_post("/razdva_share", self._handle_razdva_share)
        self._runner = web.AppRunner(app)
        # менеджер станций: таймер статуса/автопривязки (5 мин) — живёт с сервером
        self.stations_mgr = stations_mod.StationsManager(self.ctx)
        self.stations_mgr.start()
        try:
            await self._runner.setup()
            site = web.TCPSite(self._runner, "0.0.0.0", self.port)
            await site.start()
        except OSError as exc:
            LOGGER.error("PhraseServer: не удалось занять :%s — %s", self.port, exc)
            await self.stop()
            return False
        LOGGER.info("PhraseServer: слушаю http://0.0.0.0:%s/cmd", self.port)
        # mDNS-будильник: после старта MA mDNS-события теряются
        # (DiscoveryController ещё не готов) — опрос из моста заставляет
        # AirPlay-плееры (HomePod-ы) объявиться, когда MA уже готов их слушать
        self._mdns_task = asyncio.get_running_loop().create_task(self._mdns_wake_loop(18))
        return True

    async def _mdns_wake_loop(self, cycles: int = 18) -> str:
        """mDNS-опрос каждые 10 с, пока не появятся HomePod-ы (AirPlay).

        Циклы ~10 с: HomePod-ы после тишины отвечают не сразу — нужен
        свежий запрос, когда их Wi-Fi-стек проснулся.
        """
        try:
            for i in range(cycles):
                await _mdns_wakeup_burst()
                await asyncio.sleep(10)
                names = [p.name for p in _all_players(self.ctx)]
                homepods = [n for n in names if n.lower().startswith("homepod")]
                if homepods:
                    msg = f"плееры появились после {i + 1} опросов: {', '.join(names)}"
                    LOGGER.info("mDNS wake loop: %s", msg)
                    return msg
            msg = f"HomePod-ы не появились за {cycles} опросов; плееры: {', '.join(p.name or '' for p in _all_players(self.ctx)) or 'нет'}"
            LOGGER.info("mDNS wake loop: %s", msg)
            return msg
        except Exception as exc:  # noqa: BLE001 — опрос не роняет сервер
            LOGGER.warning("mDNS wake loop failed: %s", exc)
            return f"ошибка mDNS-опроса: {exc}"

    async def stop(self) -> None:
        """Остановить HTTP-сервер (restарт провайдера / выгрузка MA)."""
        for task in list(self._auth_tasks):
            task.cancel()
        self._auth_tasks.clear()
        task = getattr(self, "_mdns_task", None)
        if task is not None and not task.done():
            task.cancel()
        if self.stations_mgr is not None:
            self.stations_mgr.stop()
            self.stations_mgr = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            LOGGER.info("PhraseServer остановлен")

    async def _handle_cmd(self, request: web.Request) -> web.Response:
        """GET /cmd: параметр redirect → 302, иначе тело ответа = текст озвучки."""
        params = dict(request.query)
        if request.remote:
            # источник команды: Tasker-семантика pause/stop (music_off)
            params["_peer"] = str(request.remote)
        # v1.0.6: refresh от Tasker несёт его текущий IP (request.remote) —
        # запоминаем: пинг 1821 уходит по свежему IP, конфиг tasker_ip — фолбэк
        if (params.get("action") or "").strip() == "get_refresh_json":
            _learn_tasker_ip(str(request.remote or ""))
        redirect = (params.get("redirect") or "").strip()
        ma_api.cmd_begin()
        try:
            text = await handle_phrase(self.ctx, params)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("phrase /cmd failed")
            text = f"ERROR phrase handler: {exc}"
        finally:
            ma_api.cmd_end()
        LOGGER.info("/cmd %s → %s", request.query_string, text.splitlines()[0][:120])
        action = (params.get("action") or "").strip()
        if action:
            try:
                requests_log.log_event(
                    self._cmd_source(action, request.remote),
                    f"/cmd {action} {params.get('room') or params.get('player') or ''}".strip(),
                    text.splitlines()[0][:160] if text else "",
                )
            except Exception as exc:  # noqa: BLE001 — журнал не ломает команду
                LOGGER.debug("action log failed: %s", exc)
        if not text.startswith("ERROR"):
            # колбэк Tasker — ФОНОВО (create_task): пинг имеет собственную
            # задержку (сбор состояния ПОСЛЕ применения команды) и не должен
            # задерживать ответ /cmd; исключения гасит _tasker_notify_bg
            try:
                bg = asyncio.create_task(_tasker_notify_bg(self.ctx, params))
                _TASKER_BG.add(bg)
                bg.add_done_callback(_TASKER_BG.discard)
            except Exception as exc:  # noqa: BLE001 — виджеты не критичны
                LOGGER.warning("tasker notify schedule failed: %s", exc)
        if redirect.startswith("/"):
            return web.Response(status=302, headers={"Location": redirect})
        return web.Response(text=text, content_type="text/plain")

    def _alice_rooms_binds(self) -> dict[str, str]:
        """RAW alice_rooms {aliceId: комната} — привязки станций к навыку
        (provider-конфиг → фолбэк ctx._alice_rooms_raw sim)."""
        provider = getattr(self.ctx, "provider", None)
        raw = None
        if provider is not None:
            try:
                raw = self.ctx.mass.config.get_raw_provider_config_value(
                    provider.instance_id, "alice_rooms"
                )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("razdva: чтение alice_rooms: %s", exc)
        if raw is None:
            raw = getattr(self.ctx, "_alice_rooms_raw", None)
        try:
            return json.loads(str(raw or "") or "{}")
        except (TypeError, ValueError):
            return {}

    async def _handle_root(self, request: web.Request,
                           reset_note: str = "") -> web.Response:
        """GET / — страница статуса: Yandex-логин, облако, комнаты, плееры MA."""
        provider = getattr(self.ctx, "provider", None)
        token = ""
        if provider is not None:
            try:
                token = str(provider.get_config_value(CONF_CLOUD_TOKEN) or "").strip()
            except Exception:  # noqa: BLE001 — страница не должна падать
                token = ""
        if token:
            name = await self._check_yandex_name(token)
            if name:
                yandex_cell = (
                    f"<span style='color:green'>подключен</span> {html_mod.escape(name)} "
                    f"<small>(<a href='/auth' target='_blank' rel='noopener'>перелогиниться</a>)</small>"
                )
            else:
                yandex_cell = (
                    "<span style='color:red'>токен не отвечает</span> "
                    "<a class=btn href='/auth' target='_blank' rel='noopener'>Логин в яндекс</a>"
                )
            # комнаты УДЯ для вариантов выпадающих списков (как sa_client /user/info);
            # iot_status — HTTP-код /user/info (401 = OAuth-токен протух →
            # строка-предупреждение «УДЯ токен» на странице)
            iot, iot_status = await self._yandex_iot_raw(token)
            yandex_rooms = _iot_room_names(iot)
            iot_devices = _iot_device_map(iot)
        else:
            yandex_cell = "<a class=btn href='/auth' target='_blank' rel='noopener'>Логин в яндекс</a>"
            yandex_rooms = []
            iot_devices = {}
            iot_status = 0  # запроса не было — предупреждение про 401 не показываем
        window_min = self._timevol_window_min()
        clear_q = self._clear_queue_enabled()
        ugp = False
        try:
            seen = []
            for pr in self.ctx.mass.providers:
                pid = str(
                    getattr(pr, "provider_id", "")
                    or getattr(pr, "instance_id", "")
                    or getattr(getattr(pr, "manifest", None), "id", "")
                    or "?"
                )
                seen.append(pid)
                if pid == "universal_group":
                    ugp = True
            LOGGER.info("UGP check: providers=%s", seen)
        except Exception as exc:  # noqa: BLE001 — sim/standalone без mass
            LOGGER.warning("UGP check failed: %s", exc)
            ugp = False
        ugp_cell = (
            "<b style='color:green'>установлен</b> — группы колонок создаются "
            "в MA UI (Players → создать группу)"
            if ugp
            else "<b style='color:#b8860b'>не установлен</b> — плагин MA: "
            "объединение колонок разных протоколов в группы "
            "(Settings → Providers → Universal Group Player)"
        )

        connected = bool(getattr(getattr(provider, "_connector", None), "connected", False))
        cloud_cell = (
            "<span style='color:green'>connected</span>"
            if connected
            else "<span style='color:red'>отключен</span>"
        )
        # cookies аккаунта Яндекса (голос настоящей Алисы): достаточно
        # обязательных (Session_id, sessionid2, yandexuid) — зелёный connected;
        # пусто или нехватка обязательных — красный + ссылка на /ya_cookies
        cookies_getter = getattr(provider, "ya_cookies_raw", None)
        raw_cookies = str(cookies_getter() or "").strip() if callable(cookies_getter) else ""
        cookies_missing = (
            _missing_required_cookies(raw_cookies) if raw_cookies and raw_cookies != "---" else list(ya_login.REQUIRED_COOKIES)
        )
        if not cookies_missing:
            cookies_cell = (
                "<span style='color:green'>connected</span> "
                f"<small>{html_mod.escape(_cookie_names(raw_cookies))}</small>"
                "<small style='color:#888'> — для озвучивания голосовых "
                "уведомлений голосом Алисы</small>"
            )
        elif raw_cookies and raw_cookies != "---":
            cookies_cell = (
                f"<span style='color:red'>недостаточно (не хватает: "
                f"{html_mod.escape(', '.join(cookies_missing))})</span> "
                "<a class=btn href='/ya_cookies'>Получить cookies</a>"
                "<small style='color:#888'> — для озвучивания голосовых "
                "уведомлений голосом Алисы</small>"
            )
        else:
            cookies_cell = (
                "<span style='color:red'>не заданы</span> "
                "<a class=btn href='/ya_cookies'>Получить cookies</a>"
                "<small style='color:#888'> — для озвучивания голосовых "
                "уведомлений голосом Алисы</small>"
            )
        # комнаты аккаунта УДЯ (пул для выпадающих списков); API не ответил —
        # комнаты, у которых уже есть привязки
        rooms_cell = html_mod.escape(
            ", ".join(yandex_rooms) or ", ".join(self.ctx.rooms) or "нет"
        )
        # Раз Два — станции, привязанные к навыку (alice_rooms)
        binds = self._alice_rooms_binds()
        if binds:
            razdva_cell = (
                "<span style='color:green'>connected</span><br>"
                + "<br>".join(
                    f"{html_mod.escape(str(aid))} → {html_mod.escape(str(room))}"
                    for aid, room in sorted(binds.items())
                )
            )
        else:
            razdva_cell = (
                "<span style='color:red'>неподключено</span>. скажите "
                "«Алиса, скажи Раз Два, Что играет» или «Алиса, скажи Раз Два, "
                "Это комната (название комнаты)»"
            )
        iot_warn_row = ""
        if iot_status == 401:
            iot_warn_row = (
                "<tr><td><b>УДЯ токен</b></td><td>"
                "<span style='color:red'>протух (401)</span> — root-станции "
                "(имена/комнаты) и список устройств УДЯ не обновляются. "
                "<a class='btn' href='/auth' target='_blank' rel='noopener'>"
                "Логин в яндекс</a></td></tr>"
            )
        # тумблеры переехали из строки «Плееры MA» в свои строки таблицы:
        # Время-Громкость — в строку окна, Piper — отдельной строкой;
        # UGP — под Cookies (владелец 22.12)
        tv_on = self._timevol_enabled_state()
        tv_label = "ВКЛ" if tv_on else "ВЫКЛ"
        tv_next = "false" if tv_on else "true"
        tv_btn = "Выключить" if tv_on else "Включить"
        tv_title = (
            "выключить пресеты громкости для всех плееров" if tv_on
            else "включить применение пресетов громкости"
        )
        pp_on = self._piper_enabled_state()
        pp_label = "ВКЛ" if pp_on else "ВЫКЛ"
        pp_next = "false" if pp_on else "true"
        pp_btn = "Выключить" if pp_on else "Включить"
        pp_title = (
            "выключить локальный синтез Piper (озвучка только облачная)" if pp_on
            else "включить локальный синтез Piper, когда Алиса (облако) недоступна"
        )
        page = _page_shell(
            "/",
            "Настройки — статус моста",
            f"""<table>
{iot_warn_row}<tr><td><b>Yandex</b></td><td>{yandex_cell}</td></tr>
<tr><td><b>Облако</b></td><td>{cloud_cell}</td></tr>
<tr><td><b>Cookies</b></td><td>{cookies_cell}</td></tr>
<tr><td><b>Universal Group Player</b></td><td>{ugp_cell}</td></tr>
<tr><td><b>Раз Два</b></td><td>{razdva_cell}</td></tr>
<tr><td><b>Комнаты УДЯ</b></td><td>{rooms_cell}</td></tr>
<tr><td><b>Плееры MA</b></td><td>{self._players_html(yandex_rooms, iot_devices)}</td></tr>
<tr><td><b>Время-громкость: окно, мин</b></td><td><form method='POST' action='/timevol_window' style='display:inline'><input name='window' type='number' min='1' max='120' value='{window_min}' style='width:4em'> <button class='btn'>Сохранить</button></form> <form method='POST' action='/timevol_on' style='display:inline' title='{tv_title}'><input type='hidden' name='enabled' value='{tv_next}'><input type='hidden' name='back' value='/'><button type='submit' class='btn-s'>{tv_btn}</button></form> <b>Время-Громкость: {tv_label}</b><small> если плеер молчал дольше этого окна — при «включи музыку» ставится громкость по времени</small></td></tr>
<tr><td><b>Чистить очередь перед включением</b></td><td><form method='POST' action='/clear_queue' style='display:inline'><input type='hidden' name='present' value='1'><label><input type='checkbox' name='enabled' value='1'{' checked' if clear_q else ''}> чистить очередь плеера перед включением новой музыки</label> <button class='btn'>Сохранить</button></form><small> артист/альбом/избранное/радио/диск — очередь заменяется; просто «включи музыку» очередь сохраняет</small></td></tr>
<tr><td><b>Озвучка Piper</b></td><td><form method='POST' action='/piper_on' style='display:inline' title='{pp_title}'><input type='hidden' name='enabled' value='{pp_next}'><input type='hidden' name='back' value='/'><button type='submit' class='btn-s'>{pp_btn}</button></form> <b>Озвучка Piper: {pp_label}</b><small> локальный синтез голосом Piper, когда облачная Алиса недоступна</small></td></tr>
</table>{reset_note}
<form method='POST' action='/factory_reset' style='margin-top:10px'>
 <button class='btn'>Полный сброс данных</button>
</form>""",
        )
        return web.Response(text=page, content_type="text/html")

    def _timevol_window_min(self) -> int:
        """Окно «время-громкости» (мин) — RAW CONF_TIMEVOL_WINDOW (глобально)."""
        provider = getattr(self.ctx, "provider", None)
        if provider is None:
            return TIMEVOL_WINDOW_DEFAULT_MIN
        try:
            raw = self.ctx.mass.config.get_raw_provider_config_value(
                provider.instance_id, CONF_TIMEVOL_WINDOW
            )
        except Exception:  # noqa: BLE001
            return TIMEVOL_WINDOW_DEFAULT_MIN
        try:
            return max(1, min(120, int(str(raw).strip())))
        except (TypeError, ValueError):
            return TIMEVOL_WINDOW_DEFAULT_MIN

    async def _timevol_window_save(self, request: web.Request) -> web.Response:
        """POST /timevol_window — сохранить окно «время-громкости» (мин)."""
        form = await request.post()
        raw = str(form.get("window") or "").strip()
        try:
            window = max(1, min(120, int(raw)))
        except (TypeError, ValueError):
            window = TIMEVOL_WINDOW_DEFAULT_MIN
        provider = getattr(self.ctx, "provider", None)
        setter = getattr(provider, "_update_config_value", None)
        if not callable(setter):
            return web.Response(text="провайдера нет — окно не сохранено (sim)",
                                content_type="text/plain")
        setter(CONF_TIMEVOL_WINDOW, str(window), immediate=True)
        LOGGER.info("timevol_window: сохранено %s мин", window)
        raise web.HTTPFound("/")

    def _clear_queue_enabled(self) -> bool:
        """Тогл «чистить очередь перед включением» — RAW CONF_CLEAR_QUEUE."""
        provider = getattr(self.ctx, "provider", None)
        if provider is None:
            return CLEAR_QUEUE_DEFAULT
        try:
            raw = self.ctx.mass.config.get_raw_provider_config_value(
                provider.instance_id, CONF_CLEAR_QUEUE
            )
        except Exception:  # noqa: BLE001
            return CLEAR_QUEUE_DEFAULT
        return clear_queue_enabled(raw)

    async def _clear_queue_save(self, request: web.Request) -> web.Response:
        """POST /clear_queue — тогл «чистить очередь перед включением»."""
        form = await request.post()
        enabled = "enabled" in form  # unchecked чекбокс в POST не приходит
        provider = getattr(self.ctx, "provider", None)
        setter = getattr(provider, "_update_config_value", None)
        if not callable(setter):
            return web.Response(text="провайдера нет — тогл не сохранён (sim)",
                                content_type="text/plain")
        setter(CONF_CLEAR_QUEUE, str(enabled), immediate=True)
        ma_api.CLEAR_QUEUE_ENABLED = enabled
        LOGGER.info("clear_queue: сохранено %s", enabled)
        raise web.HTTPFound("/")

    async def _handle_factory_reset(self, request: web.Request) -> web.Response:
        """POST /factory_reset — двухшаговый полный сброс данных моста
        (dialogs: логин, cookies, привязки, кнопки, tasker →
        provider.factory_reset). Без confirm — только предупреждение."""
        form = await request.post()
        provider = getattr(self.ctx, "provider", None)
        if str(form.get("confirm") or "") != "1":
            note = (
                "<p style='color:#c00'><b>Сбросить все данные?</b> Будут удалены: "
                "логин в Яндекс, cookies, привязки комнат и станций к навыку, "
                "кнопки-действия, настройки Tasker. Плееры MA не затрагиваются."
                "</p><form method='POST' action='/factory_reset'>"
                "<input type='hidden' name='confirm' value='1'>"
                "<button class='btn'>Подтвердить полный сброс</button></form>"
            )
            return await self._handle_root(request, reset_note=note)
        if provider is None or not callable(getattr(provider, "factory_reset", None)):
            note = "<p style='color:#c00'>сброс недоступен (нет провайдера)</p>"
            return await self._handle_root(request, reset_note=note)
        try:
            await provider.factory_reset()
            note = (
                "<p style='color:green'><b>Данные сброшены.</b> Выполните "
                "«Логин в яндекс» для повторного подключения.</p>"
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("factory_reset: %s", exc)
            note = f"<p style='color:#c00'>ошибка сброса: {html_mod.escape(str(exc))}</p>"
        return await self._handle_root(request, reset_note=note)


    async def _handle_command_table(self, request: web.Request) -> web.Response:
        """GET /command_table — справочник команд, 1:1 как comparison_commands.xlsx
        владельца: те же строки в том же порядке, примеры фраз дословно."""
        hdr = ("<tr><th>Фраза (голосом)</th><th>Навык «Раз Два»</th>"
               "<th>«Свои» (рут /cmd)</th><th>Кнопка УДЯ</th>"
               "<th>Действие</th></tr>")
        trs = []
        for row in COMMAND_TABLE_ROWS:
            if not any(row):
                # пустая строка Excel — разделитель секций
                trs.append('<tr><td colspan="5">&nbsp;</td></tr>')
                continue
            issue = next(
                (cells for key, cells in COMMAND_TABLE_ISSUES.items() if key in row[1]),
                None,
            )
            tds = []
            for i, cell in enumerate(row):
                text = html_mod.escape(cell)
                note = (issue or {}).get(i)
                if note:
                    tds.append(
                        f'<td><span style="color:#c00">{text}</span>'
                        f'<br><small style="color:#c00">⚠ '
                        f'{html_mod.escape(note)}</small></td>'
                    )
                else:
                    tds.append(f"<td>{text}</td>")
            trs.append(f"<tr>{''.join(tds)}</tr>")
        legend = (
            '<p style="color:#c00"><b>Красным</b> — не соответствует функциям '
            "кода (сверка с alice_handler/phrases/commandslistener "
            "2026-12-13).</p>"
        ) if COMMAND_TABLE_ISSUES else ""
        inner = (
            "<fieldset><legend><b>Таблица команд</b></legend>"
            "<p>«Алиса, скажи Раз Два …» — канал навыка; «Алиса, …» — локальные "
            "«Свои» станции (рут). Триггер = первое слово фразы. Кнопки УДЯ "
            "создаются в комнатах с включённой опцией «Действия».</p>"
            f"{legend}"
            "<table border=1 cellpadding=4 cellspacing=0 style=\"width:100%\">"
            f"{hdr}{''.join(trs)}</table></fieldset>"
        )
        return web.Response(
            text=_page_shell("/command_table", "Таблица команд", inner),
            content_type="text/html",
        )

    async def _handle_music(self, request: web.Request) -> web.Response:
        """GET /music — дашборд «Музыка» (для HA Webpage-карточки и телефона).

        Селектор комнаты + три поиска (Spotify / Избранное / Радио); найденное
        сразу включается на плеере выбранной комнаты — тот же публичный /cmd
        контракт, что у рут-станций и навыка (spotify_*/favorite_name/
        radio_station), ответ /cmd показывается в строке статуса."""
        room_opts = "".join(
            f'<option value="{html_mod.escape(room)}">{html_mod.escape(room)}</option>'
            for room in sorted(self.ctx.rooms)
        )
        if not room_opts:
            room_opts = '<option value="">— нет комнат (MA не подключен?) —</option>'
        inner = (
            "<style>"
            ".mus-row{display:flex;align-items:center;gap:8px;margin:8px 0;flex-wrap:wrap}"
            ".mus-lbl{width:140px;font-weight:bold;color:#444}"
            ".mus-q{flex:1;min-width:180px;padding:6px 8px;"
            "border:1px solid #bbb;border-radius:4px;font-size:14px}"
            ".mus-out{margin-top:12px;padding:10px 12px;background:#f6f6f6;"
            "border:1px solid #ddd;white-space:pre-wrap;min-height:1.2em;"
            "font:13px/1.5 ui-monospace,monospace}"
            ".mus-row select{padding:6px 8px;border:1px solid #bbb;"
            "border-radius:4px;font-size:14px}"
            "</style>"
            "<fieldset><legend><b>Музыка — поиск и включение</b></legend>"
            '<p style="margin:4px 0 12px"><small>Найденное включается сразу на '
            "плеере выбранной комнаты (плеер комнаты — «Комнаты УДЯ» на "
            '<a href="/">Настройках</a> или голосом «выбери колонку Y»). '
            "Enter в поле = кнопка. Последняя комната запоминается.</small></p>"
            '<div class="mus-row"><span class="mus-lbl">Колонка/комната</span>'
            f'<select id="m_room">{room_opts}</select></div>'
            '<div class="mus-row"><span class="mus-lbl">Spotify</span>'
            '<select id="m_type">'
            '<option value="artist">артист</option>'
            '<option value="track">трек</option>'
            '<option value="album">альбом</option>'
            '<option value="playlist">плейлист</option>'
            "</select>"
            '<input id="m_spotify" class="mus-q" placeholder="например: kraftwerk">'
            "<button class='btn-s' onclick=\"musGo('spotify')\">Найти и включить</button></div>"
            '<div class="mus-row"><span class="mus-lbl">Избранное</span>'
            '<input id="m_fav" class="mus-q" placeholder="например: deep space">'
            "<button class='btn-s' onclick=\"musGo('fav')\">Найти и включить</button></div>"
            '<div class="mus-row"><span class="mus-lbl">Радио</span>'
            '<input id="m_radio" class="mus-q" placeholder="например: европа плюс">'
            "<button class='btn-s' onclick=\"musGo('radio')\">Найти и включить</button></div>"
            '<div class="mus-row"><button type="button" class="btn-s" onclick="musMdns()">Разбудить плееры (mDNS-опрос)</button>'
        '<span style="color:#888;align-self:center">— если после рестарта MA плееры долго не появляются</span></div>'
        '<div id="m_out" class="mus-out">&nbsp;</div>'
            + _MUSIC_JS
            + "</fieldset>"
        )
        ha = _music_ha_settings()
        try:
            bridge_ip = await stations_mod.local_ip()
        except Exception:  # noqa: BLE001 — без сети адрес по умолчанию
            bridge_ip = ""
        inner += _music_ha_fieldset(ha, f"{bridge_ip or '192.168.1.112'}:{self.port}")
        return web.Response(
            text=_page_shell("/music", "Музыка — поиск и включение", inner),
            content_type="text/html",
        )

    async def _handle_rooms(self, request: web.Request) -> web.Response:
        """GET /rooms.json — источник выпадающего списка «Плеер / комната»
        для HA-дашборда «Музыка»: rooms = привязки «Комнаты УДЯ» (тот же
        список, что у /cmd и навыка), players = имена всех плееров MA
        (мост принимает их в room= через фолбэк _player_ref)."""
        rooms = sorted(self.ctx.rooms)
        players = sorted({
            (getattr(p, "name", "") or "").strip()
            for p in _all_players(self.ctx)
        } - {""})
        return web.json_response({"rooms": rooms, "players": players})

    async def _handle_status_json(self, request: web.Request) -> web.Response:
        """GET /status.json — легаси-лента для room_player() в скриптах станций
        (commandslistener.sh резолвит плеер комнаты для локальных фраз
        «Алиса, …»): [{"name": <плеер>, "room": <комната>}, …].
        Роут отсутствовал, а скрипты его парсят — room_player всегда пуст."""
        rooms_by_pid = self._bindings_by_pid()
        data = []
        for p in _all_players(self.ctx):
            name = str(getattr(p, "name", "") or "").strip()
            if not name or not getattr(p, "available", True):
                continue
            data.append({"name": name,
                         "room": str(rooms_by_pid.get(str(p.player_id), ""))})
        return web.json_response(data)

    async def _handle_music_ha_unpack(self, request: web.Request) -> web.Response:
        """POST /music_ha_unpack — шаг 1: код интеграции ma_music (tar.gz)
        → на хост HA → /config/custom_components + рестарт HA."""
        form = await request.post()
        st = _music_ha_settings_from_form(form)
        tar = Path(__file__).parent / "ma_music.tar.gz.bak"
        if not tar.exists():
            return web.json_response(
                {"ok": False, "error": "архив ma_music.tar.gz.bak не найден в плагине"}
            )
        port = int(st["ssh_port"] or 22)
        err = await stations_mod.ssh_put(
            st["ha_host"], port, st["ssh_password"],
            "/tmp/ma_music.tar.gz.bak", tar.read_bytes(), False,
        )
        if "залит" not in err:
            return web.json_response({"ok": False, "error": err})
        out = await stations_mod.ssh_run(
            st["ha_host"], port, st["ssh_password"],
            _music_ha_unpack_script(), 120,
        )
        ok = "UNPACK_OK" in out
        return web.json_response({"ok": ok, "result": out.strip()[-400:]})

    async def _handle_music_mdns_wakeup(self, request: web.Request) -> web.Response:
        """POST /music_mdns_wakeup — разбудить AirPlay-плееры (mDNS-опрос)."""
        result = await self._mdns_wake_loop(9)
        LOGGER.info("music mdns wakeup: %s", result)
        return web.json_response({"ok": True, "result": result})

    async def _handle_music_ha_dashboard(self, request: web.Request) -> web.Response:
        """POST /music_ha_dashboard — шаг 2: dashboards/music.yaml +
        регистрация lovelace-music в configuration.yaml + рестарт HA."""
        form = await request.post()
        st = _music_ha_settings_from_form(form)
        port = int(st["ssh_port"] or 22)
        current = await stations_mod.ssh_run(
            st["ha_host"], port, st["ssh_password"],
            "cat /usr/share/hassio/homeassistant/configuration.yaml", 30,
        )
        if not current.strip():
            return web.json_response(
                {"ok": False,
                 "error": "не удалось прочитать configuration.yaml на хосте HA"}
            )
        new_cfg, msg = _music_ha_insert_dashboard_registration(current)
        err1 = await stations_mod.ssh_put(
            st["ha_host"], port, st["ssh_password"],
            "/tmp/music.yaml", _MUSIC_DASHBOARD_YAML.encode(), False,
        )
        err2 = await stations_mod.ssh_put(
            st["ha_host"], port, st["ssh_password"],
            "/tmp/configuration.yaml.new", new_cfg.encode(), False,
        )
        if "залит" not in err1 or "залит" not in err2:
            return web.json_response({"ok": False, "error": f"{err1} / {err2}"})
        out = await stations_mod.ssh_run(
            st["ha_host"], port, st["ssh_password"],
            _music_ha_dashboard_script(), 120,
        )
        ok = "DASHBOARD_OK" in out
        return web.json_response(
            {"ok": ok, "result": (f"{msg}; " if ok else "") + out.strip()[-400:]}
        )

    async def _handle_btremote(self, request: web.Request) -> web.Response:
        """GET/POST /btremote — раскладка кнопок BT-пультов рутованных станций
        (как renderBtSettings sa_client) + настройка «Шаг громкости пульта»:
        POST volstep=N сохраняет шаг кнопок Vol+/Vol− глобально для всех
        пультов (config провайдера CONF_REMOTE_VOLUME_STEP, дефолт 3).
        + блок «BT-пульт этого сервера»: локальный evdev-сервис хоста
        (127.0.0.1:8890), кнопка Включить/Выключить, сопряжение пульта."""
        out_text = ""
        msg = str(request.query.get("msg") or "").strip()
        if request.method == "POST":
            form = await request.post()
            raw = str(form.get("volstep") or "").strip()
            step = remote_volume_step(raw)
            provider = getattr(self.ctx, "provider", None)
            setter = getattr(provider, "_update_config_value", None)
            if not callable(setter):
                LOGGER.info(
                    "btremote (sim): POST volstep=%s → %s — провайдера нет",
                    raw, step,
                )
                out_text = "провайдера нет — шаг не сохранён (sim)"
            else:
                try:
                    setter(CONF_REMOTE_VOLUME_STEP, str(step), immediate=True)
                    LOGGER.info("btremote: POST volstep=%s → сохранено %s%%", raw, step)
                    out_text = f"сохранено: шаг громкости пульта {step}%"
                except Exception as exc:  # noqa: BLE001 — ошибка видна на странице
                    LOGGER.exception("btremote: сохранение шага не удалось")
                    out_text = f"ОШИБКА сохранения шага: {exc}"
        provider = getattr(self.ctx, "provider", None)
        getter = getattr(provider, "get_config_value", None)
        step = remote_volume_step(
            getter(CONF_REMOTE_VOLUME_STEP) if callable(getter) else None,
        )
        msg_html = (
            f" <b style=\"color:green\">{html_mod.escape(out_text)}</b>" if out_text else ""
        )
        msg_html += (
            f" <b style=\"color:#0a7\">{html_mod.escape(msg)}</b>" if msg else ""
        )
        host = await self._btremote_helper("/status", 2.5)
        if host is None:
            host_cell = (
                "<b style='color:#b8860b'>сервис не отвечает</b> — не установлен "
                "или остановлен. Установка на хосте: deploy/btremote "
                "(btremote_service.py + btremote-bridge.service, "
                "systemctl enable --now btremote-bridge)"
            )
            host_btns = ""
            host_room = ""
        else:
            on = bool(host.get("enabled"))
            st = host.get("settings") or {}
            host_room = str(st.get("room") or "")
            host_cell = (
                f"<b style='color:{'#0a7' if on else '#888'}'>"
                f"{'ВКЛ' if on else 'выключен'}</b>"
                f" — watcher: {'работает' if host.get('watcher') else 'стоп'}"
                f"; комната: <b>{html_mod.escape(host_room) or '—'}</b>"
                f"; шаг громкости: {host.get('settings', {}).get('step', 3)}%"
                + (f"; пульты: {html_mod.escape(', '.join(host.get('known') or []))}"
                   if host.get("known") else "")
            )
            host_btns = (
                f"<form method=post action=/btremote_{'' if on else 'on'} "
                "style='display:inline'>"
                "<button type=submit class='btn-s'>"
                f"{'Выключить' if on else 'Включить'}</button></form> "
                "<form method=post action=/btremote_pair style='display:inline'>"
                "<button type=submit class='btn-s'>Подключить пульт "
                "(режим сопряжения)</button></form> "
            )
        rooms_opts = []
        cur_room = host_room
        if not cur_room:
            provider_cfg = getattr(self.ctx, "provider", None)
            cfg_obj = getattr(self.ctx, "mass", None)
            cfg = getattr(cfg_obj, "config", None)
            raw_getter = getattr(cfg, "get_raw_provider_config_value", None)
            if provider_cfg is not None and callable(raw_getter):
                try:
                    cur_room = str(raw_getter(
                        provider_cfg.instance_id, "btremote_room") or "").strip()
                except Exception:  # noqa: BLE001 — конфиг недоступен
                    cur_room = ""
        for rn in sorted({r for r in list(self.ctx.rooms)
                          + ([cur_room] if cur_room else []) if r}):
            sel = " selected" if rn == cur_room else ""
            rooms_opts.append(f"<option value='{html_mod.escape(rn)}'{sel}>"
                              f"{html_mod.escape(rn)}</option>")
        rooms_opts.insert(0, "<option value=''>— нет (команды без комнаты) —</option>")
        host_room_html = (
            "<form method=post action=/btremote_room style='display:inline'>"
            f"<select name='room' onchange='this.form.submit()'>"
            f"{''.join(rooms_opts)}</select></form> "
            "<small>комната, в которой пульт управляет музыкой "
            "(меняется на лету, рестарт не нужен)</small>"
        )
        rows = "".join(
            f"<tr><td><b>{html_mod.escape(btn)}</b></td>"
            f"<td>{html_mod.escape(cmd)}</td></tr>"
            for btn, cmd in BT_REMOTE_KEYS
        )
        inner = (
            "<fieldset><legend><b>BT-пульт этого сервера (localhost)</b></legend>"
            f"<p>{host_cell}</p>"
            f"<p>{host_btns}{host_room_html}</p>"
            "<p><small>Кнопки пульта → те же команды, что у BT-пультов рут-колонок: "
            "◀/▶ — каналы назад/вперёд, OK — пауза, Vol± — громкость, Mute — "
            "«выключи музыку везде», Home — «переключи сюда», ▲/▼ — избранное, "
            "цифры — избранное 1-9, Search — «что играет». Сопряжение: переведите "
            "пульт в режим паринга (LED мигает) → «Подключить пульт» → выберите "
            "комнату. Изменения — без рестарта.</small></p>"
            "</fieldset>"
            "<fieldset><legend><b>Шаг громкости пульта</b></legend>"
            "<p>Шаг кнопок <b>Vol+</b>/<b>Vol−</b> в % громкости — один для всех "
            "BT-пультов, действует на плеер комнаты, в которой стоит колонка. "
            f"По умолчанию {REMOTE_VOLUME_STEP_DEFAULT}.</p>"
            "<form method=POST action=/btremote>"
            f"<input type=number name=volstep min=1 max=100 step=1 value={step} "
            "style=\"width:6em\"> % "
            "<button type=submit>Сохранить</button>"
            f"{msg_html}</form></fieldset><br>"
            "<fieldset><legend><b>BT пульт</b></legend>"
            "<h3>Стандартная раскладка кнопок BT-пульта</h3>"
            "<p>Раскладка одинакова для всех пультов, подключённых к рутованным станциям. "
            "Если на пульте реально нет какой-то кнопки — её команда просто недоступна.</p>"
            "<table border=1 cellpadding=4 cellspacing=0 style=\"width:100%\">"
            "<tr><th>Кнопка пульта</th><th>Команда</th></tr>"
            f"{rows}</table><br>"
            "<p><b>Поддерживаемые пульты</b> (подключение кнопкой «Подключить пульт» "
            "в списке станций или bt-connect.sh на колонке):</p>"
            "<ul><li><b>G20S PRO</b></li><li><b>ATV Remote 3</b></li>"
            "<li><b>BPR2S</b></li></ul>"
            "<p><b>Подключение нового пульта:</b> переведите пульт в режим сопряжения "
            "(LED мигает) → колонка пикнет (один длинный бип) = подключено.</p>"
            "<p style='margin-top:10px'><a href='/btreceiver' target='_blank' "
            "rel='noopener'>📖 Как поднять bt приёмник на Linux</a> "
            "<small>(откроется в новом окне — текстовая инструкция: любой Linux "
            "с BT-донглом как приёмник пульта, аналог рутованной Лайт)</small></p>"
            "</fieldset>"
        )
        return web.Response(
            text=_page_shell("/btremote", "BT remote", inner),
            content_type="text/html",
        )

    async def _handle_tasker_hide(self, request: web.Request) -> web.Response:
        """POST /tasker_hide — тумблер «Скрыть/Показать» плеера для Tasker
        (RAW-ключ tasker_hidden, JSON-список player_id): скрытый плеер не
        попадает в ответ get_refresh_json. Переключатель (toggle)."""
        form = await request.post()
        player_id = str(form.get("player_id") or "").strip()
        back = str(form.get("back") or "/")
        if not back.startswith("/"):
            back = "/"
        if player_id:
            hidden = _load_tasker_hidden(self.ctx)
            if player_id in hidden:
                hidden.discard(player_id)
                LOGGER.info("tasker: %s → Показать (вернул в виджеты)", player_id)
            else:
                hidden.add(player_id)
                LOGGER.info("tasker: %s → Скрыть (убрал из виджетов)", player_id)
            _save_tasker_hidden(self.ctx, hidden)
        return web.Response(status=302, headers={"Location": back})

    async def _handle_ma_hide(self, request: web.Request) -> web.Response:
        """POST /ma_hide — тумблер колонки «MA» на General: Скрыть/Показать
        плеера со страницы настроек провайдера в MA (RAW-ключ ma_hidden,
        JSON-список player_id, паттерн tasker_hidden). Toggle."""
        form = await request.post()
        player_id = str(form.get("player_id") or "").strip()
        back = str(form.get("back") or "/")
        if not back.startswith("/"):
            back = "/"
        if player_id:
            hidden = _load_ma_hidden(self.ctx)
            if player_id in hidden:
                hidden.discard(player_id)
                LOGGER.info("ma: %s → Показать (вернул в список настроек MA)", player_id)
            else:
                hidden.add(player_id)
                LOGGER.info("ma: %s → Скрыть (убрал из списка настроек MA)", player_id)
            _save_ma_hidden(self.ctx, hidden)
        return web.Response(status=302, headers={"Location": back})

    async def _btremote_helper(self, path: str, timeout: float) -> dict | None:
        """Ответ хост-сервиса BT-пульта (127.0.0.1:8890 — сеть host у контейнера).
        None = сервис не отвечает (не установлен/остановлен)."""
        try:
            import aiohttp  # noqa: PLC0415 — клиент уже в зависимостях сервера
        except ImportError:
            return None
        try:
            timeout_cfg = aiohttp.ClientTimeout(total=timeout)
            async with aiohttp.ClientSession(timeout=timeout_cfg) as s:
                async with s.get(f"http://127.0.0.1:8890{path}") as r:
                    return json.loads(await r.text())
        except Exception:  # noqa: BLE001 — страница переживает недоступность
            return None

    async def _handle_btremote_host(self, request: web.Request) -> web.Response:
        """POST /btremote_on | /btremote_off — тумблер хост-сервиса BT-пульта."""
        action = "off" if request.path.endswith("_off") else "on"
        result = await self._btremote_helper(action, 8)
        if result is None:
            msg = "сервис BT-пульта не отвечает (не установлен?)"
        elif result.get("ok"):
            msg = f"сервис {action}: ВКЛ" if action == "on" else f"сервис {action}: ВЫКЛ"
        else:
            msg = f"ошибка {action}: {str(result.get('error') or result)[:120]}"
        return web.Response(status=302, headers={
            "Location": "/btremote?msg=" + urllib.parse.quote(msg)})

    async def _handle_btremote_pair(self, request: web.Request) -> web.Response:
        """POST /btremote_pair — сопряжение нового пульта (до ~70 с)."""
        result = await self._btremote_helper("pair", 70)
        if result is None:
            msg = "сервис BT-пульта не отвечает"
        elif result.get("ok"):
            msg = f"пульт подключён: {result.get('name')} ({result.get('mac')})"
        else:
            msg = str(result.get("error") or "сопряжение не удалось")[:150]
        LOGGER.info("btremote pair → %s", msg)
        return web.Response(status=302, headers={
            "Location": "/btremote?msg=" + urllib.parse.quote(msg)})

    async def _handle_btremote_room(self, request: web.Request) -> web.Response:
        """POST /btremote_room — комната, в которой пульт управляет музыкой."""
        form = await request.post()
        room = str(form.get("room") or "").strip()
        provider = getattr(self.ctx, "provider", None)
        setter = getattr(provider, "_update_config_value", None)
        if callable(setter):
            setter("btremote_room", room, immediate=True)
            LOGGER.info("btremote: комната пульта → %s", room or "—")
        return web.Response(status=302, headers={"Location": "/btremote"})

    async def _handle_btreceiver(self, request: web.Request) -> web.Response:
        """GET /btreceiver — текстовая инструкция «Как поднять bt приёмник на
        Linux»: любой Linux с BT-донглом как приёмник пульта (рецепт = стек
        bt_remote.sh рутованной Лайт: BlueZ + evdev-демон → HTTP /cmd моста)."""
        return web.Response(
            text=_page_shell("/btreceiver", "Как поднять BT-приёмник на Linux", _BTRECEIVER_PAGE),
            content_type="text/html",
        )

    async def _handle_stations(self, request: web.Request) -> web.Response:
        """GET/POST /stations — «root Ястанции» (порт PageStations sa_client).

        GET — страница (таблица станций, скан, пароль ssh) + ?btpoll=<ip>
        (маркер сопряжения пульта). POST — операции
        кнопок (обновить/перенастроить/сервисы/пульты/скан/добавить/пароль):
        форма несёт op=…, ip=…, при ошибке ssh текст попадает в <pre> страницы.
        """
        mgr = self.stations_mgr
        if mgr is None:  # phrase server остановлен (phrases_port=0)
            return web.Response(status=503, text="phrase server остановлен")
        root = stations_mod.parse_stations_root(self.ctx.provider.stations_raw())
        password = str(root.get("sshPassword") or "")
        # GET ?btpoll=<ip> — bt-connect.sh пишет /tmp/btc-page.done
        # («ok»/«fail»), пусто = ещё идёт: страница после «подключить пульт»
        # допрашивает её и обновляется сама (порт java btpoll)
        btpoll_ip = str(request.query.get("btpoll") or "").strip()
        if btpoll_ip:
            # v9.4.7: кэш 2с на станцию — несколько открытых вкладок не плодят
            # SSH-сессии (шторм ~1 коннект/сек душил dropbear Гаража)
            now = time.time()
            ts, cached = _BTPOLL_CACHE.get(btpoll_ip, (0.0, ""))
            if now - ts < 2.0:
                return web.Response(text=cached, content_type="text/plain")
            try:
                marker = (
                    await mgr.op_ssh(
                        btpoll_ip, "cat /tmp/btc-page.done 2>/dev/null")
                ).strip()
            except Exception as exc:  # noqa: BLE001 — поллинг не ломает страницу
                LOGGER.debug("btpoll %s failed: %s", btpoll_ip, exc)
                marker = ""
            _BTPOLL_CACHE[btpoll_ip] = (time.time(), marker)
            return web.Response(text=marker, content_type="text/plain")
        page_poll = ""
        out_text = ""
        if request.method == "POST":
            form = await request.post()
            op = str(form.get("op") or "").strip()
            ip = str(form.get("ip") or "").strip()
            # адрес моста из запроса пользователя (репойнт станций должен
            # идти на тот же адрес, по которому он сам открывает мост)
            mgr.last_request_host = str(request.host or "").split(":")[0]
            try:
                out_text = await self._stations_op(
                    mgr, op, ip, form,
                    server_ip=str(request.host or "").split(":")[0],
                )
            except Exception as exc:  # noqa: BLE001 — ошибка операции видна на странице
                LOGGER.exception("stations op %s failed", op)
                out_text = f"ОШИБКА: {exc}"
            # v9.4.7: JS-поллинг btpoll — только когда прогон РЕАЛЬНО запущен
            # («ЗАПУЩЕНО»); отказы (фаза CONNECT, «пульт уже сопряжён») поллинг
            # не включают — иначе открытые вкладки штормят станцию SSH (Гараж 24.12)
            if op == "btconn" and "ЗАПУЩЕНО" in out_text:
                # v9.4.11 (PRG — Post/Redirect/Get): 302 на GET ?btpoll_show=…
                # Прежний рендер страницы в ответе на POST ломал цикл поллинга:
                # его location.reload() переотправлял POST (браузер молча
                # ресабмитит форму при JS-reload) → новый прогон каждые ~70с
                # БЕЗ единого клика (Гараж 24.12 23:09→23:10→23:11 — три
                # прогона на один клик «подключить пульт»)
                ip_qs = "".join(
                    c for c in ip if c.isdigit() or c == ".") or "0.0.0.0"
                raise web.HTTPFound(
                    f"/stations?btpoll_show={urllib.parse.quote(ip_qs)}")
            # отказы (фаза CONNECT, «пульт уже сопряжён») рендерим напрямую:
            # поллинг не включается (v9.4.7), свежий root — ниже (v9.4.8)
        if request.method != "POST":
            # v9.4.11: GET ?btpoll_show=<ip> — страница с поллингом сопряжения
            # (после 302-редиректа POST btconn); ip — только цифры и точки
            page_poll = "".join(
                c for c in str(request.query.get("btpoll_show") or "")
                if c.isdigit() or c == ".")
        banner = stations_mod.password_problem_banner(out_text, password)
        # v9.4.8: ответ POST рендерим по СВЕЖЕМУ root — операции менеджера
        # (удалить пульт, сервисы, inst, run_round) мутируют и сохраняют СВОЙ
        # экземпляр root (self._root() внутри менеджера), а рендер по корню,
        # распарсенному ДО операции, показывал до-операционное состояние:
        # после «удалить» пульта страница продолжала показывать «удалить» и
        # не показывала кнопку «подключить пульт» (кейс Гараж 24.12)
        root = stations_mod.parse_stations_root(self.ctx.provider.stations_raw())
        return web.Response(
            text=_page_shell(
                "/stations",
                "root Ястанции",
                stations_mod.render_page(
                    mgr, root, out_text, banner=banner, poll_ip=page_poll),
            ),
            content_type="text/html",
        )

    async def _stations_op(
        self, mgr, op: str, ip: str, form, server_ip: str = ""
    ) -> str:
        """Диспетчер POST-операций страницы /stations (по op= из формы)."""
        if op == "pwd":
            root = mgr._root()
            root["sshPassword"] = str(form.get("pwd") or "")
            await mgr._save(root)
            return "ssh-пароль сохранён"
        if op == "scan":
            return await mgr.scan()
        if op == "add":
            return await mgr.add_station(ip)
        if op == "rm":
            return await mgr.remove_station(ip)
        if op == "updall":
            return await mgr.run_round("")
        if op == "udja":
            return await mgr.udja_debug()
        if op == "upd":
            return await mgr.run_round(ip)
        if op == "btconn":
            return await mgr.bt_connect(ip)
        if op.startswith("btrm:"):
            return await mgr.bt_remove(ip, op.split(":", 1)[1])
        if op == "run":
            return await mgr.op_ssh(ip, str(form.get("script") or "").strip())
        if op.startswith("srv:"):
            _, key, state = op.split(":", 2)
            return await mgr.service(ip, key, state == "on")
        if op.startswith("srvrm:"):
            return await mgr.service_remove(ip, op.split(":", 1)[1])
        if op.startswith("inst:"):
            return await mgr.features_install_repo(
                ip, op.split(":", 1)[1], server_ip
            )
        return f"неизвестная операция: {op}"

    async def _handle_player_rename(self, request: web.Request) -> web.Response:
        """POST /player_rename — кастомное имя плеера MA (форма в таблице
        плееров на General). display_name = config.name || имя анонса —
        переименование переживает рестарты и смену анонса станции."""
        form = await request.post()
        player_id = str(form.get("player_id") or "").strip()
        name = str(form.get("name") or "").strip()[:50]
        back = str(form.get("back") or "/")
        if not back.startswith("/"):
            back = "/"
        mass = getattr(self.ctx, "mass", None)
        if mass is None or not player_id or not name:
            raise web.HTTPFound(back)
        try:
            await mass.config.save_player_config(player_id, {"name": name})
            LOGGER.info("player_rename: %s → %s", player_id, name)
        except Exception as exc:  # noqa: BLE001 — страница переживает всё
            LOGGER.warning("player_rename(%s) failed: %s", player_id, exc)
        raise web.HTTPFound(back)

    async def _handle_tasker(self, request: web.Request) -> web.Response:
        """GET /tasker — «Tasker»: настройки виджетов (порт SettingsTasker
        sa_client: 2 тумблера + IP:Port Tasker-устройства) + краткая инструкция."""
        cfg = _tasker_settings(self.ctx)
        inner = _tasker_page_inner(cfg)
        return web.Response(
            text=_page_shell("/tasker", "Tasker — управление с телефона", inner),
            content_type="text/html",
        )

    async def _handle_tasker_save(self, request: web.Request) -> web.Response:
        """POST /tasker_save — сохранить тумблеры и IP:Port (SettingsTasker
        .handleSaveAll): RAW-ключи tasker_* конфига провайдера."""
        form = await request.post()

        def _flag(name: str) -> str:
            return "true" if str(form.get(name) or "").strip().lower() == "true" else "false"

        ip = str(form.get("tasker_ip") or "").strip() or TASKER_DEFAULTS["tasker_ip"]
        port = str(form.get("tasker_port") or "").strip()
        if not port.isdigit():
            port = TASKER_DEFAULTS["tasker_port"]
        try:
            delay = max(0.0, min(10.0, float(str(form.get("tasker_delay") or "")
                                           or TASKER_DEFAULTS["tasker_delay"])))
        except ValueError:
            delay = float(TASKER_DEFAULTS["tasker_delay"])
        try:
            pl_lines = max(0, min(50, int(str(form.get("tasker_playlist_lines") or "")
                                            or TASKER_DEFAULTS["tasker_playlist_lines"])))
        except ValueError:
            pl_lines = int(TASKER_DEFAULTS["tasker_playlist_lines"])
        try:
            crop = max(10, min(300, int(str(form.get("tasker_playlist_crop") or "")
                                         or TASKER_DEFAULTS["tasker_playlist_crop"])))
        except ValueError:
            crop = int(TASKER_DEFAULTS["tasker_playlist_crop"])
        try:
            gp_lines = max(0, min(50, int(str(form.get("tasker_getplaylist_lines") or "")
                                            or TASKER_DEFAULTS["tasker_getplaylist_lines"])))
        except ValueError:
            gp_lines = int(TASKER_DEFAULTS["tasker_getplaylist_lines"])
        _save_tasker_settings(self.ctx, {
            "tasker_refresh": _flag("tasker_refresh"),
            "tasker_add_player_name": _flag("tasker_add_player_name"),
            "tasker_ip": ip,
            "tasker_port": port,
            "tasker_delay": str(delay),
            "tasker_playlist_lines": str(pl_lines),
            "tasker_playlist_crop": str(crop),
            "tasker_getplaylist_lines": str(gp_lines),
        })
        return web.Response(status=302, headers={"Location": "/tasker"})

    def _buttons_enabled_state(self) -> list[str]:
        """Включённые кнопки (провайдер; sim/standalone — BUTTONS_DEFAULT)."""
        provider = getattr(self.ctx, "provider", None)
        getter = getattr(provider, "buttons_enabled", None)
        if callable(getter):
            try:
                return list(getter())
            except Exception as exc:  # noqa: BLE001 — страница переживает всё
                LOGGER.warning("buttons_enabled failed: %s", exc)
        return list(BUTTONS_DEFAULT)

    async def _handle_buttons(self, request: web.Request) -> web.Response:
        """GET /settings_buttons — «Устройства-Действия», живая логика как
        SettingsButtons sa_client: 8 тумблеров ToggleButton (java-enum)
        → POST /settings_buttons_save (персист CONF_BUTTONS).

        Кнопки создаются в УДЯ только в комнатах, где у плеера включены
        «Действия» (General → колонка «Действия»).
        """
        enabled = set(self._buttons_enabled_state())
        rows = "".join(
            f"<label style='display:block;margin:4px 0'>"
            f"<input type='checkbox' name=\"{html_mod.escape(BUTTONS_JAVA_KEYS[name])}\" "
            f"value=\"true\"{' checked' if name in enabled else ''}> "
            f"{html_mod.escape(name)}</label>"
            for name in BUTTONS_ALL
        )
        inner = (
            "<fieldset><legend><b>Устройства-Действия</b></legend>"
            "<form method='POST' action='/settings_buttons_save'>"
            + rows
            + "<br><button type='submit' class='btn'>Сохранить все</button>"
            "</form></fieldset>"
            "<fieldset><legend><b>Примеры команд</b></legend>"
            "<p>Алиса, что играет<br>"
            "Алиса, дальше<br>"
            "Алиса, назад<br>"
            "Алиса, повтор<br>"
            "Алиса, рандом<br>"
            "Алиса, переключи сюда</p>"
            "</fieldset>"
            "<fieldset><legend><b>Тумблеры-Действия</b></legend>"
            "<p>Для прямого вызова дополнительных действий, которые не "
            "поддерживает устройство «Музыка» в УДЯ. Для root-станций "
            "тумблеры создавать не надо — там эти команды работают напрямую.</p>"
            "<img src='https://raw.githubusercontent.com/knovash/ma-yandex-bridge/main/img/device_toggles.png' "
            "style='max-width:100%' alt='Тумблеры-Действия'>"
            "</fieldset>"
        )
        return web.Response(
            text=_page_shell("/settings_buttons", "Устройства-Действия", inner),
            content_type="text/html",
        )

    async def _handle_buttons_save(self, request: web.Request) -> web.Response:
        """POST /settings_buttons_save — сохранение тумблеров кнопок (как
        handleSaveAll SettingsBase sa_client: redirect назад на страницу)."""
        form = await request.post()
        enabled = [
            name for name, key in BUTTONS_JAVA_KEYS.items()
            if str(form.get(key) or "").strip().lower() == "true"
        ]
        provider = getattr(self.ctx, "provider", None)
        setter = getattr(provider, "set_buttons_toggles", None)
        if not callable(setter):
            LOGGER.info(
                "buttons (sim): POST /settings_buttons_save → %s — провайдера нет",
                enabled,
            )
        else:
            try:
                saved = await setter(enabled)
                LOGGER.info("buttons: POST /settings_buttons_save → %s", saved)
            except Exception as exc:
                LOGGER.exception("buttons: сохранение не удалось")
                return web.Response(
                    text=f"ERROR save buttons: {exc}",
                    status=500,
                    content_type="text/plain",
                )
        raise web.HTTPFound("/settings_buttons")

    async def _handle_player_buttons(self, request: web.Request) -> web.Response:
        """POST /buttons — переключение «Действия вкл/выкл» плеера (форма в
        колонке «Действия» на General; паритет ma_player_room_set sa_client)."""
        form = await request.post()
        player_id = str(form.get("player_id") or "").strip()
        enabled = str(form.get("enabled") or "").strip().lower() == "true"
        back = str(form.get("back") or "/")
        if not back.startswith("/"):
            back = "/"
        provider = getattr(self.ctx, "provider", None)
        setter = getattr(provider, "set_player_buttons", None)
        if player_id:
            if not callable(setter):
                LOGGER.info(
                    "buttons (sim): POST /buttons %s → %s — провайдера нет",
                    player_id, "вкл" if enabled else "выкл",
                )
            else:
                try:
                    await setter(player_id, enabled)
                    LOGGER.info(
                        "buttons: POST /buttons %s → %s — сохранено в конфиг MA",
                        player_id, "вкл" if enabled else "выкл",
                    )
                except Exception as exc:
                    LOGGER.exception("buttons: сохранение не удалось")
                    return web.Response(
                        text=f"ERROR save player buttons: {exc}",
                        status=500,
                        content_type="text/plain",
                    )
        raise web.HTTPFound(back)

    async def _handle_alice_debug(self, request: web.Request) -> web.Response:
        """GET /alice_debug[?alice=<quasar_device_id>] — диагностика озвучки
        голосом Алисы: состав кук (только имена), GET сценариев, csrf с двух
        источников и PUT-тест с телом ответа (причина 403)."""
        alice = str(request.query.get("alice") or "").strip().lower() or None
        try:
            cookies = alice_say._cookies(self.ctx)
            report = await alice_say.debug_report(cookies, alice)
        except Exception as exc:  # noqa: BLE001 — страница диагностики переживает всё
            report = f"ERROR: {exc}"
        return web.Response(text=report, content_type="text/plain")

    def _cmd_source(self, action: str, peer: str | None) -> str:
        """Источник /cmd для журнала действий: root (станция) / bt (пульт) /
        tasker (RAW tasker_ip) / other. next/prev со станции помечаются root —
        URL лок.команд и BT-пульта неотличим."""
        if not action:
            return "other"
        peer = (peer or "").strip()
        provider = getattr(self.ctx, "provider", None)
        station_ips: set[str] = set()
        try:
            root = stations_mod.parse_stations_root(
                self.ctx.provider.stations_raw()
            )
            for st in root.get("stations") or []:
                if st.get("ip"):
                    station_ips.add(str(st["ip"]))
        except Exception:  # noqa: BLE001 — хранилище недоступно
            station_ips = set()
        if peer in station_ips:
            return "bt" if action in BT_REMOTE_ACTIONS else "root"
        try:
            raw_ip = str(self.ctx.mass.config.get_raw_provider_config_value(
                provider.instance_id, "tasker_ip"
            ) or "").strip()
            if peer and peer == raw_ip:
                return "tasker"
        except Exception:  # noqa: BLE001
            pass
        # выученный IP (learn из refresh-запросов) — тоже Tasker, даже если
        # конфиг tasker_ip протух после смены DHCP-адреса телефона
        if peer and peer == _TASKER_LAST_IP:
            return "tasker"
        return "other"

    async def _handle_tts_file(self, request: web.Request) -> web.Response:
        """GET /tts/<имя>.wav — отдача wav-файла синтеза Piper (станция качает
        и играет; только имена файлов из каталога data/tts)."""
        try:
            from . import piper_tts
        except ImportError:  # standalone-загрузка модуля по файлу (тесты)
            import piper_tts  # type: ignore[no-redef]
        path = piper_tts.safe_tts_file(request.match_info.get("name") or "")
        if path is None:
            raise web.HTTPNotFound()
        return web.FileResponse(path)

    async def _handle_piper_on(self, request: web.Request) -> web.Response:
        """POST /piper_on — тумблер Piper-фолбэка озвучки (кнопка на General)."""
        form = await request.post()
        enabled = str(form.get("enabled") or "").strip().lower() == "true"
        back = str(form.get("back") or "/")
        if not back.startswith("/"):
            back = "/"
        provider = getattr(self.ctx, "provider", None)
        setter = getattr(provider, "set_piper_enabled", None)
        if not callable(setter):
            LOGGER.info(
                "piper (sim): POST /piper_on → %s — провайдера нет",
                "ВКЛ" if enabled else "ВЫКЛ",
            )
        else:
            try:
                await setter(enabled)
            except Exception as exc:  # noqa: BLE001
                LOGGER.exception("piper_on: сохранение не удалось")
                return web.Response(
                    text=f"ERROR save piper toggle: {exc}",
                    status=500,
                    content_type="text/plain",
                )
        raise web.HTTPFound(back)

    async def _handle_player_timevol(self, request: web.Request) -> web.Response:
        """POST /timevol — расписание плеера «22:3,08:5» (колонка «Время-
        Громкость» на General, паритет player_schedule_value sa_client).
        Провайдер канонизирует строку и персистит (timevol_<player_id>)."""
        form = await request.post()
        player_id = str(form.get("player_id") or "").strip()
        value = str(form.get("timevol") or "").strip()
        back = str(form.get("back") or "/")
        if not back.startswith("/"):
            back = "/"
        provider = getattr(self.ctx, "provider", None)
        setter = getattr(provider, "set_player_timevol", None)
        if player_id:
            if not callable(setter):
                LOGGER.info(
                    "timevol (sim): POST /timevol %s → «%s» — провайдера нет",
                    player_id, value or "(нет)",
                )
            else:
                try:
                    normalized = await setter(player_id, value)
                    LOGGER.info(
                        "timevol: POST /timevol %s → «%s» — сохранено в конфиг MA",
                        player_id, normalized or "(нет)",
                    )
                except Exception as exc:  # noqa: BLE001
                    LOGGER.exception("timevol: сохранение не удалось")
                    return web.Response(
                        text=f"ERROR save player timevol: {exc}",
                        status=500,
                        content_type="text/plain",
                    )
        raise web.HTTPFound(back)

    async def _handle_timevol_on(self, request: web.Request) -> web.Response:
        """POST /timevol_on — глобальный тумблер «Время-Громкость» (кнопка под
        таблицей General): выкл = фича заблокирована для всех плееров сразу."""
        form = await request.post()
        enabled = str(form.get("enabled") or "").strip().lower() == "true"
        back = str(form.get("back") or "/")
        if not back.startswith("/"):
            back = "/"
        provider = getattr(self.ctx, "provider", None)
        setter = getattr(provider, "set_timevol_enabled", None)
        if not callable(setter):
            LOGGER.info(
                "timevol (sim): POST /timevol_on → %s — провайдера нет",
                "ВКЛ" if enabled else "ВЫКЛ",
            )
        else:
            try:
                await setter(enabled)
            except Exception as exc:  # noqa: BLE001
                LOGGER.exception("timevol_on: сохранение не удалось")
                return web.Response(
                    text=f"ERROR save timevol toggle: {exc}",
                    status=500,
                    content_type="text/plain",
                )
        raise web.HTTPFound(back)

    async def _save_ya_cookies(self, cookies: str) -> None:
        """Колбэк YaPhoneLogin: сохранить куки в конфиг провайдера (сразу)."""
        provider = getattr(self.ctx, "provider", None)
        setter = getattr(provider, "set_ya_cookies", None)
        if not callable(setter):
            LOGGER.info("ya_login (sim): куки получены, но провайдера нет")
            return
        try:
            await setter(cookies)
            LOGGER.info("ya_login: куки сохранены в конфиг MA")
        except Exception as exc:
            LOGGER.exception("ya_login: сохранение кук не удалось: %s", exc)

    async def _handle_ya_qr_start(self, request: web.Request) -> web.Response:
        """POST /ya_qr_start — шаги 1-5: fresh-сессия паспорта, трек, пуш кода
        на телефон (YandexQrLogin.start sa_client)."""
        form = await request.post()
        login = str(form.get("ya_qr_login") or "")
        await self.ya_flow.start(login)
        LOGGER.info("ya_login: start %s → %s", login or "-", self.ya_flow.last_status)
        raise web.HTTPFound("/ya_cookies")

    async def _handle_ya_qr_code(self, request: web.Request) -> web.Response:
        """POST /ya_qr_code — шаги 6-7: проверка кода + коммит; куки при успехе
        сохраняются в конфиг (CONF_YA_COOKIES) колбэком флоу."""
        form = await request.post()
        code = str(form.get("ya_qr_code") or "")
        status = await self.ya_flow.submit_code(code)
        LOGGER.info("ya_login: submit_code → %s", status)
        raise web.HTTPFound("/ya_cookies")

    async def _handle_voice_map_save(self, request: web.Request) -> web.Response:
        """POST /voice_map_save — карта «комната → УДЯ-id станции» (JSON)."""
        form = await request.post()
        raw = str(form.get("voice_map") or "").strip()
        provider = getattr(self.ctx, "provider", None)
        setter = getattr(provider, "_update_config_value", None)
        if not callable(setter):
            return web.Response(text="провайдера нет — карта не сохранена (sim)",
                                content_type="text/plain")
        setter(CONF_VOICE_MAP, raw, immediate=True)
        LOGGER.info("voice_map: сохранено (%s симв)", len(raw))
        raise web.HTTPFound("/ya_cookies")

    async def _handle_ya_cookies_save(self, request: web.Request) -> web.Response:
        """POST /ya_cookies_save — ручная вставка кук (PageYaCookies.save sa_client).

        Пустое поле — сброс. Из вставки любого вида (таблица devtools, заголовок
        Cookie, пары имя=значение) извлекаются нужные куки и сохраняются
        в нормализованном виде «name=value; …»; не распознано ни одной —
        вставка сохраняется как есть (как sa_client).
        """
        form = await request.post()
        raw = str(form.get("ya_cookies") or "").strip()
        if not raw:
            await self._save_ya_cookies("")
            LOGGER.info("ya_cookies: ручной ввод — сброс")
            raise web.HTTPFound("/ya_cookies")
        parsed = _extract_cookies(raw)
        if parsed:
            LOGGER.info("ya_cookies: распознаны: %s", _cookie_names(parsed))
            await self._save_ya_cookies(parsed)
        else:
            LOGGER.warning(
                "ya_cookies: не распознано ни одной известной куки — "
                "сохраняю вставку как есть"
            )
            await self._save_ya_cookies(raw)
        raise web.HTTPFound("/ya_cookies")

    async def _handle_ya_cookies(self, request: web.Request) -> web.Response:
        """GET /ya_cookies — «cookies яндекс» (PageYaCookies sa_client): статус
        кук + ручная вставка ключа (форма /ya_cookies_save) + «Войти по коду
        с телефона» (ya_login.YaPhoneLogin, временно отложен)."""
        provider = getattr(self.ctx, "provider", None)
        getter = getattr(provider, "ya_cookies_raw", None)
        raw = str(getter() or "").strip() if callable(getter) else ""
        set_now = bool(raw) and raw != "---"
        # достаточно ли кук для озвучки (минимум Session_id+sessionid2+yandexuid)
        missing = _missing_required_cookies(raw) if set_now else list(ya_login.REQUIRED_COOKIES)
        if not set_now:
            status = "<b>Cookies не заданы</b> — озвучка идёт локальным синтезатором Piper"
        elif missing:
            status = (
                "<b style='color:#b8860b'>Получены не все куки</b> — есть: "
                f"({html_mod.escape(_cookie_names(raw))}), не хватает: "
                f"({html_mod.escape(', '.join(missing))}). Для озвучки голосом "
                "настоящей Алисы пока <b>недостаточно</b> — вставьте все куки "
                "(инструкция ниже)"
            )
        else:
            status = (
                f"<b>Cookies заданы</b> ({html_mod.escape(_cookie_names(raw))}) — "
                "озвучка будет голосом настоящей Алисы"
            )
        current = html_mod.escape(raw) if set_now else ""
        inner = (
            "<fieldset><legend><b>Ключ из cookie Яндекса</b></legend>"
            f"<p>{status}</p>"
            "<form method=post action=/ya_cookies_save>"
            f"<textarea name=ya_cookies rows=8 cols=90 "
            "placeholder='Вставьте как угодно: всю таблицу из F12 → Application → "
            "Cookies, заголовок Cookie из Network или просто пары имя=значение — "
            f"нужные куки извлекутся автоматически'>{current}</textarea><br>"
            "<button type=submit>Сохранить</button> "
            "<small>(применяется сразу, рестарт не нужен; чтобы сбросить — "
            "очистите поле)</small>"
            "</form>"
            "</fieldset>"
            "<fieldset><legend><b>Как получить ключ</b></legend>"
            "<p>На компьютере откройте <b>yandex.ru</b> в браузере, где залогинены в "
            "аккаунт Яндекса. Нажмите F12 → Application → Cookies → yandex.ru, "
            "выделите все строки (Ctrl+A) и вставьте их в поле выше — нужные куки "
            "(Session_id, sessionid2, yandex_login, yandexuid, i, yp, sessar, L, "
            "yuidss, ymex) извлекутся автоматически. Подойдёт и заголовок Cookie из "
            "вкладки Network любого запроса к yandex.ru, и просто пары "
            "«имя=значение».</p>"
            "<p><small>Только Session_id+yandexuid недостаточно — Яндекс вернёт 403 "
            "на изменение сценариев, нужны все куки из списка.</small></p></fieldset>"
            "<fieldset><legend><b>Для чего это нужно</b></legend>"
            "<p>Cookies аккаунта Яндекса позволяют клиенту говорить <b>голосом настоящей "
            "Алисы</b>: текст отправляется в облачный сценарий УДЯ (yandex.ru/iot), и колонка "
            "синтезирует его своим движком. Без cookies — автоматический фолбэк "
            "на локальный синтезатор Piper.</p></fieldset>"
            "<fieldset><legend><b>Безопасность</b></legend>"
            "<p>Строка cookies — это <b>полная сессия аккаунта</b> Яндекс. Храните её "
            "только на своём сервере. Отзыв доступа: сменить пароль или «Выйти на всех "
            "устройствах» в аккаунте.</p></fieldset>"
        )
        return web.Response(
            text=_page_shell("/ya_cookies", "cookies яндекс", inner),
            content_type="text/html",
        )

    async def _handle_requests(self, request: web.Request) -> web.Response:
        """GET /requests — журнал всех входящих действий (значки источников)
        + история поисковых фраз «включи …» (PageRequests sa_client)."""
        events = requests_log.read_events(200)
        ev_rows = "".join(
            f"<p style=\"margin:0\">{html_mod.escape(ln)}</p>" for ln in events
        )
        lines = requests_log.read_lines()
        rows = "".join(
            f"<p style=\"margin:0\">{html_mod.escape(ln)}</p>" for ln in lines
        )
        legend = (
            "🔴 root (станция) · 🔵 Раз Два (навык) · 🟢 УДЯ · 🟠 Tasker · "
            "🟡 BT-пульт · ➡️ MA (команды плагина) · ⚪ не опознано"
        )
        inner = (
            "<fieldset><legend><b>Журнал действий (входящие + команды в MA)</b></legend>"
            f"<p style=\"margin:0\"><small>{legend}</small></p>"
            "<div style=\"font-family:monospace\">"
            + (ev_rows or "— пока пусто —")
            + "</div>"
            "<form method='POST' action='/requests_clear' style='margin-top:6px'>"
            "<button class='btn-s'>Очистить журнал действий</button></form>"
            "</fieldset>"
            "<fieldset><legend><b>История запросов «включи …»</b></legend>"
            "<div style=\"font-family:monospace\">"
            + (rows or "— пока пусто —")
            + "</div></fieldset>"
            "<p><small>Журнал поисковых фраз со станций и из навыка «раз два»: "
            "«спотифай …», «включи альбом/трек/плейлист/радио …», «избранное …». "
            "Файлы: data/actions_log.txt (действия, 600 строк), "
            "data/search_requests.txt (запросы, 300 строк).</small></p>"
        )
        return web.Response(
            text=_page_shell("/requests", "Журнал действий", inner),
            content_type="text/html",
        )

    async def _handle_requests_clear(self, request: web.Request) -> web.Response:
        """POST /requests_clear — очистить журнал действий."""
        requests_log.clear_events()
        raise web.HTTPFound("/requests")

    async def _handle_razdva(self, request: web.Request,
                             share_skill_id: str | None = None,
                             share_result: str = "") -> web.Response:
        """GET /razdva — описание навыка «раз два» + текущие привязки станций.

        share_skill_id/share_result — для POST /razdva_share: значение поля
        «ID навыка» и HTML результата генерации одноразовой ссылки."""
        provider = getattr(self.ctx, "provider", None)
        data = self._alice_rooms_binds()
        binds = (
            "".join(
                f"<p style=\"margin:0\">{html_mod.escape(str(k))} → "
                f"{html_mod.escape(str(v))}</p>"
                for k, v in sorted(data.items())
            )
            or "<p>пока нет привязанных станций — скажите «это комната …»</p>"
        )
        if share_skill_id is None:
            getter = getattr(provider, "get_config_value", None)
            if callable(getter):
                try:
                    share_skill_id = str(getter(CONF_SKILL_ID) or "").strip()
                except Exception:  # noqa: BLE001
                    share_skill_id = ""
        share_skill_id = share_skill_id or SKILL_ID_DEFAULT
        share_fs = (
            "<fieldset><legend><b>Одноразовая ссылка доступа к навыку</b></legend>"
            "<p>Генерирует ссылку <code>dialogs.yandex.ru/share?key=…</code>: "
            "первый переход даёт доступ к приватному навыку, потом ссылка "
            "гаснет. Ссылку генерируют куки со страницы Cookies — сессия "
            "аккаунта автора навыка (чужой аккаунт навык расшарить не может); "
            "пользователям ссылку выдаёт автор: t.me/yandex_bridge</p>"
            "<form method='POST' action='/razdva_share'>"
            " <button type='submit' class='btn'>Сгенерировать ссылку</button>"
            "</form>" + share_result + "</fieldset>"
        )
        inner = (
            "<fieldset><legend><b>Навык «раз два»</b></legend>"
            "<p>Приватный навык Яндекса: фразы <b>«Алиса, скажи раз два, …»</b> "
            "управляют плеером комнаты, к которой привязана колонка.</p>"
            "<p><b>Примеры:</b><br>"
            "«включи Kraftwerk» — топ-треки артиста<br>"
            "«включи альбом Depeche Mode Violator»<br>"
            "«включи трек Depeche Mode Personal Jesus»<br>"
            "«включи плейлист …»<br>"
            "«включи избранное джаз» — закладка Избранного MA по названию<br>"
            "«что играет» — что играет и громкость<br>"
            "«какая громкость»<br>"
            "«лимит 60» — громкость 60</p>"
            "<p><b>Настройка:</b><br>"
            "«это комната Гостиная» — привязать ЭТУ колонку к комнате<br>"
            "«это комната Душ с колонкой HomePod2» — комната + плеер<br>"
            "«выбери колонку HomePod2» — сменить плеер комнаты<br>"
            "«лимит 60» — громкость 60</p>"
            "<p>Навык приватный — подключение: t.me/yandex_bridge</p>"
            "</fieldset>"
            "<fieldset><legend><b>Привязанные станции (aliceId → комната)</b></legend>"
            + binds
            + "</fieldset>"
            + share_fs
        )
        return web.Response(
            text=_page_shell("/razdva", "Навык «раз два»", inner),
            content_type="text/html",
        )

    async def _handle_razdva_share(self, request: web.Request) -> web.Response:
        """POST /razdva_share — сохранить ID навыка и сгенерировать одноразовую
        ссылку доступа (dialogs_share.generate_share_link, куки владельца),
        отрендерить /razdva со ссылкой и текущим списком доступа."""
        form = await request.post()
        skill_id = str(form.get("skill_id") or "").strip()
        provider = getattr(self.ctx, "provider", None)
        if not skill_id:
            getter = getattr(provider, "get_config_value", None)
            if callable(getter):
                try:
                    skill_id = str(getter(CONF_SKILL_ID) or "").strip()
                except Exception:  # noqa: BLE001
                    skill_id = ""
        skill_id = skill_id or SKILL_ID_DEFAULT
        if provider is not None:
            setter = getattr(provider, "_update_config_value", None)
            if callable(setter):
                try:
                    setter(CONF_SKILL_ID, skill_id, immediate=True)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("razdva_share: сохранение skill_id: %s", exc)
        result_html = ""
        try:
            link, account = await dialogs_share.share_link_with_account(
                self.ctx, skill_id
            )
            result_html = (
                "<p><b>Одноразовая ссылка</b> (гаснет после первого перехода):</p>"
                f"<input readonly value=\"{html_mod.escape(link)}\" "
                "style=\"width:100%\" onclick=\"this.select()\">"
                f"<p><a href=\"{html_mod.escape(link)}\">"
                f"{html_mod.escape(link)}</a></p>"
                f"<p><b>Аккаунт:</b> {html_mod.escape(account)} "
                "(куки автора навыка)</p>"
            )
        except dialogs_share.DialogsShareError as exc:
            result_html = f"<p style='color:#c00'>{html_mod.escape(str(exc))}</p>"
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("razdva_share: генерация: %s", exc)
            result_html = (
                f"<p style='color:#c00'>ошибка: {html_mod.escape(str(exc))}</p>"
            )
        return await self._handle_razdva(
            request, share_skill_id=skill_id, share_result=result_html
        )

    def _bindings_by_pid(self) -> dict[str, str]:
        """RAW-привязки {player_id: комната} для страницы (fallback/sim — инверт ctx.rooms)."""
        provider = getattr(self.ctx, "provider", None)
        getter = getattr(provider, "player_rooms_raw", None)
        if callable(getter):
            try:
                return dict(getter())
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("player_rooms_raw failed: %s", exc)
        return invert_rooms(dict(getattr(self.ctx, "rooms", {}) or {}))

    def _buttons_by_pid_state(self) -> dict[str, bool]:
        """RAW-флаги «Действия» {player_id: вкл/выкл} для страницы (sim — {})."""
        provider = getattr(self.ctx, "provider", None)
        getter = getattr(provider, "player_buttons_raw", None)
        if callable(getter):
            try:
                return dict(getter())
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("player_buttons_raw failed: %s", exc)
        return {}

    def _timevol_by_pid(self) -> dict[str, str]:
        """RAW-строки «Время-Громкость» {player_id: «22:3,08:5»} (sim — {})."""
        provider = getattr(self.ctx, "provider", None)
        getter = getattr(provider, "player_timevol_raw", None)
        if callable(getter):
            try:
                return dict(getter())
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("player_timevol_raw failed: %s", exc)
        return {}

    def _timevol_enabled_state(self) -> bool:
        """Глобальный тумблер «Время-Громкость» (sim/нет провайдера — False)."""
        provider = getattr(self.ctx, "provider", None)
        getter = getattr(provider, "timevol_enabled", None)
        if callable(getter):
            try:
                return bool(getter())
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("timevol_enabled failed: %s", exc)
        return False

    def _piper_enabled_state(self) -> bool:
        """Тумблер Piper-фолбэка озвучки (sim/нет провайдера — False)."""
        provider = getattr(self.ctx, "provider", None)
        getter = getattr(provider, "piper_enabled", None)
        if callable(getter):
            try:
                return bool(getter())
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("piper_enabled failed: %s", exc)
        return False

    def _players_html(self, yandex_rooms: list[str],
                      iot_devices: dict | None = None) -> str:
        """Плееры MA таблицей: имя | состояние | vol | Время-Громкость (input
        «22:3,08:5», POST /timevol — пресеты громкости по часам, Player.schedule
        sa_client) | Комната УДЯ (select+ok, как PageGeneral.playerRooms
        sa_client) | УДЯ id/external_id/room (связь с УДЯ по /user/info) |
        Действия (кнопка-тоггл Включено/Выключено — createButtons) | Tasker
        (Скрыть/Показать) | MA (Скрыть/Показать — из списка на странице
        настроек MA). Под таблицей — глобальный тумблер «Время-Громкость»
        (POST /timevol_on: выкл = фича заблокирована для всех плееров). Пустой
        список комнат УДЯ (API не ответил) — варианты из KNOWN_ROOMS + уже
        привязанные."""
        mass = getattr(self.ctx, "mass", None)
        if mass is None:
            return "-"
        try:
            players = sorted(
                mass.players.all_players(),
                key=lambda p: str(getattr(p, "display_name", None) or p.name or ""),
            )
        except Exception:  # noqa: BLE001
            return "-"
        if not players:
            return "-"
        bindings = self._bindings_by_pid()
        buttons_by_pid = self._buttons_by_pid_state()
        timevol_by_pid = self._timevol_by_pid()
        devices_map = iot_devices if isinstance(iot_devices, dict) else {}
        tasker_hidden = _load_tasker_hidden(self.ctx)
        ma_hidden = _load_ma_hidden(self.ctx)
        rooms_list = list(yandex_rooms) or sorted(
            set(KNOWN_ROOMS) | {r for r in bindings.values() if r}
        )
        rows = []
        for p in players:
            if getattr(p, "is_web_player", False):
                continue  # браузерный web-плеер MA — не цель для фраз «комната …»
            cur = bindings.get(p.player_id, "")
            # колонка связи с УДЯ: external_id считается детерминированно
            # (device_ids.music_device_id), id/room берутся из /user/info
            if cur:
                ext_id = device_ids_mod.music_device_id(self.ctx.uid, cur)
                dev = devices_map.get(ext_id) or {}
                dev_id = dev.get("id") or "нет в УДЯ"
                room_id = dev.get("room") or "—"
                room_nm = dev.get("room_name") or ""
                room_sfx = f" ({room_nm})" if room_nm else ""
                yd_cell = (
                    "<small style='font-family:monospace'>"
                    f"id: {html_mod.escape(dev_id)}<br>"
                    f"ext: {html_mod.escape(ext_id)}<br>"
                    f"room: {html_mod.escape(room_id + room_sfx)}"
                    "</small>"
                )
            else:
                yd_cell = "<small style='color:#888'>— нет комнаты —</small>"
            opts = [f"<option value=''{'' if cur else ' selected'}>— нет —</option>"]
            for room in rooms_list:
                selected = " selected" if room == cur else ""
                opts.append(
                    f"<option value='{html_mod.escape(room)}'{selected}>"
                    f"{html_mod.escape(room)}</option>"
                )
            if cur and cur not in rooms_list:
                opts.append(
                    f"<option value='{html_mod.escape(cur)}' selected>"
                    f"{html_mod.escape(cur)}</option>"
                )
            btn_on = buttons_by_pid.get(p.player_id, False)
            # «Действия» — одна кнопка-тоггл (пункт 6 бэклога): label = текущее
            # состояние, hidden enabled = противоположное значение (POST /buttons
            # читает строку "true"/"false" — контракт прежний)
            btn_label = "Включено" if btn_on else "Выключено"
            btn_next = "false" if btn_on else "true"
            btn_title = (
                "выключить кнопки-действия УДЯ" if btn_on
                else "включить кнопки-действия УДЯ"
            )
            # колонка «MA»: Скрыть/Показать плеер со страницы настроек MA
            # (доработка пункта 5: кнопки живут здесь, на :8888 General;
            # RAW ma_hidden — как tasker_hidden)
            ma_hid = p.player_id in ma_hidden
            ma_btn = "Показать" if ma_hid else "Скрыть"
            ma_title = (
                "вернуть в список на странице настроек провайдера в MA"
                if ma_hid
                else "не показывать в списке на странице настроек провайдера в MA"
            )
            # колонка Tasker: Скрыть/Показать (скрытый плеер не попадает в
            # get_refresh_json — виджет его не видит)
            hid = p.player_id in tasker_hidden
            task_btn = "Показать" if hid else "Скрыть"
            task_title = "вернуть в виджеты Tasker" if hid else "не показывать в Tasker"
            disp_name = str(getattr(p, "display_name", None) or p.name or p.player_id)
            rows.append(
                f"<tr><td><b>{html_mod.escape(disp_name)}</b><br>"
                f"<small style='color:#888'>{html_mod.escape(p.player_id)}</small><br>"
                f"<form method='POST' action='/player_rename' style='display:inline'>"
                f"<input type='hidden' name='player_id' value='{html_mod.escape(p.player_id)}'>"
                f"<input type='hidden' name='back' value='/'>"
                f"<input type='text' name='name' size='10' "
                f"value='{html_mod.escape(disp_name)}' title='кастомное имя плеера в MA'> "
                f"<button type='submit' class='btn-s' "
                f"title='переименовать (display_name = config.name || имя анонса)'>✎</button>"
                f"</form></td>"
                f"<td><form method='POST' action='/rooms' style='display:inline'>"
                f"<input type='hidden' name='player_id' value='{html_mod.escape(p.player_id)}'>"
                f"<input type='hidden' name='back' value='/'>"
                f"<select name='room' onchange='this.form.submit()'>{''.join(opts)}</select>"
                f"</form></td>"
                f"<td><form method='POST' action='/buttons' style='display:inline' "
                f"title='{btn_title}'>"
                f"<input type='hidden' name='player_id' value='{html_mod.escape(p.player_id)}'>"
                f"<input type='hidden' name='back' value='/'>"
                f"<input type='hidden' name='enabled' value='{btn_next}'>"
                f"<button type='submit' class='btn-s'>{btn_label}</button></form></td>"
                f"<td><form method='POST' action='/timevol' style='display:inline'>"
                f"<input type='hidden' name='player_id' value='{html_mod.escape(p.player_id)}'>"
                f"<input type='hidden' name='back' value='/'>"
                f"<input type='text' name='timevol' size='10' "
                f"value='{html_mod.escape(timevol_by_pid.get(p.player_id, ''))}' "
                f"placeholder='22:3,08:5'> "
                f"<button type='submit' class='btn-s'>ok</button></form></td>"
                f"<td>{html_mod.escape(_playback_str(p))}</td>"
                f"<td>{int(getattr(p, 'volume_level', 0) or 0)}</td>"
                f"<td>{yd_cell}</td>"
                f"<td><form method='POST' action='/tasker_hide' style='display:inline' "
                f"title='{task_title}'>"
                f"<input type='hidden' name='player_id' value='{html_mod.escape(p.player_id)}'>"
                f"<input type='hidden' name='back' value='/'>"
                f"<button type='submit' class='btn-s'>{task_btn}</button></form></td>"
                f"<td><form method='POST' action='/ma_hide' style='display:inline' "
                f"title='{ma_title}'>"
                f"<input type='hidden' name='player_id' value='{html_mod.escape(p.player_id)}'>"
                f"<input type='hidden' name='back' value='/'>"
                f"<button type='submit' class='btn-s'>{ma_btn}</button></form></td>"
                f"</tr>"
            )
        pp_on = self._piper_enabled_state()
        pp_label = "ВКЛ" if pp_on else "ВЫКЛ"
        pp_next = "false" if pp_on else "true"
        pp_btn = "Выключить" if pp_on else "Включить"
        pp_title = (
            "выключить локальный синтез Piper (озвучка только облачная)" if pp_on
            else "включить локальный синтез Piper, когда Алиса (облако) недоступна"
        )
        return (
            "<table style='margin:0'><tr><th>плеер</th><th>Комната УДЯ</th><th>Действия</th>"
            "<th>Время-Громкость</th><th>состояние</th><th>vol</th>"
            f"<th>УДЯ: id / ext / room</th><th>Tasker</th><th>MA</th></tr>{''.join(rows)}</table>"
            "<p><small>Выбор комнаты = «музыка» в этой комнате отвечает на команды "
            "УДЯ. <b>Время-Громкость</b> = пресеты громкости по часам "
            "(«22:3,08:5» = в 22:00 → 3, в 08:00 → 5), как Player.schedule "
            "sa_client; ставится <b>при включении плеера</b> (wake sa_client), "
            "в т.ч. при присоединении к группе; если плеер играл ≤5 мин назад — "
            "включается на текущей громкости. По умолчанию у всех плееров — "
            "дефолт sa_client «0:10,7:15,9:20,20:15,22:5» (ночью 5, к утру 15, "
            "днём 20, вечером 15); пустое поле возвращает дефолт. Глобальный "
            "тумблер блокирует фичу для всех плееров. «Действия» вкл = в комнате "
            "создаются кнопки-действия УДЯ "
            "(<a href='/settings_buttons'>Устройства-Действия</a>). "
            "После сохранения обнови устройства в приложении Яндекса. "
            "<b>Tasker Скрыть</b> = плеер не показывается в ответе на рефреш "
            "виджетов (get_refresh_json: PLAYERS_*/ROOMSPLAYERS/MODES/…). "
            "<b>MA Скрыть</b> = плеер не показывается в списке на странице "
            "настроек провайдера в MA.</small></p>"
        )

    def _current_channel_source(self) -> str:
        """Текущий источник каналов (property провайдера; sim — favorite_radios)."""
        provider = getattr(self.ctx, "provider", None)
        try:
            return channel_source(str(getattr(provider, "channel_source", None) or ""))
        except Exception as exc:  # noqa: BLE001 — страница переживает всё
            LOGGER.warning("channel_source read failed: %s", exc)
            return DEFAULT_CHANNEL_SOURCE

    def _channels_html(self) -> str:
        """Выбор источника каналов УДЯ 1–9 (форма: Favorite Radio stations |
        Shortcuts, названия — как в UI MA; сохранение POST /channels)."""
        cur = self._current_channel_source()
        opts = [
            f"<option value='{key}'{' selected' if key == cur else ''}>"
            f"{html_mod.escape(title)}</option>"
            for key, title in CHANNEL_SOURCES.items()
        ]
        return (
            "<form method='POST' action='/channels' style='display:inline'>"
            f"<select name='channel_source'>{''.join(opts)}</select> "
            "<button type='submit' class='btn-s'>ok</button></form> "
            "<small style='color:#888'>— что играет на «канал N» в УДЯ "
            "(Favorite Radio stations = Избранное радио MA, Shortcuts = закладки "
            "на главной MA; порядок Shortcuts — как в UI)</small>"
        )

    async def _handle_auth(self, request: web.Request) -> web.Response:
        """GET /auth — «Логин в яндекс»: 302 в OAuth sa_server + фоновый поллинг /token."""
        state = uuid.uuid4().hex
        auth_url = f"{self._cloud_http()}/authorize?state={state}"
        task = asyncio.create_task(self._poll_auth_token(state), name=f"auth-poll-{state[:8]}")
        self._auth_tasks.add(task)
        task.add_done_callback(self._auth_tasks.discard)
        LOGGER.info("/auth: redirect → %s", auth_url)
        raise web.HTTPFound(auth_url)

    async def _poll_auth_token(self, state: str) -> None:
        """Опрашивать <cloud>/token?state=... до выдачи пакета (3 мин, как sa_client)."""
        url = f"{self._cloud_http()}/token?state={state}"
        LOGGER.info("auth poll: жду пакет токенов (%s)", url)
        timeout = aiohttp.ClientTimeout(total=10)
        for _ in range(AUTH_POLL_ATTEMPTS):
            await asyncio.sleep(AUTH_POLL_INTERVAL_S)
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(url) as resp:
                        if resp.status != 200:
                            continue  # авторизация ещё не завершена
                        data = await resp.json()
                token = str(data.get("token") or "").strip()
                if not token:
                    continue
                await self._apply_auth(
                    token,
                    str(data.get("uid") or "").strip(),
                    str(data.get("name") or "").strip(),
                )
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — поллинг переживает всё
                LOGGER.warning("auth poll error: %r", exc)
        LOGGER.warning("auth poll: токен не получен за 3 мин (state=%s)", state)

    async def _apply_auth(self, token: str, uid: str, name: str) -> None:
        """Сохранить токен/uid в конфиг провайдера и перезапустить WS-коннектор."""
        provider = getattr(self.ctx, "provider", None)
        if provider is None:
            LOGGER.info(
                "auth: токен получен (uid=%s name=%s), провайдера нет (sim) — только лог",
                uid, name,
            )
            return
        # CONF_CLOUD_TOKEN — SECURE_STRING: храним зашифрованным, как при вводе в UI
        provider._update_config_value(CONF_CLOUD_TOKEN, token, encrypted=True, immediate=True)
        if uid:
            provider._update_config_value(CONF_YANDEX_UID, uid, immediate=True)
            provider.id_gen_uid = uid
        if name:
            provider.yandex_name = name  # runtime-кэш (страница статуса берёт имя из API)
        LOGGER.info("AUTH OK: uid=%s name=%s — токен сохранён в конфиг провайдера", uid, name)
        # перезапуск WS с новым токеном (PhraseServer не трогаем — работаем внутри него)
        old = getattr(provider, "_connector", None)
        if old is not None:
            await old.stop()
            provider._connector = None
        url = str(provider.get_config_value(CONF_CLOUD_URL) or "").strip() or DEFAULT_CLOUD_URL
        if url:
            try:
                from .cloud import CloudConnector
            except ImportError:  # standalone-загрузка модуля по файлу
                from cloud import CloudConnector  # type: ignore[no-redef]
            provider._connector = CloudConnector(self.ctx, url, token)
            provider._connector.start()
            LOGGER.info("auth: cloud connector перезапущен (%s)", url)

    async def _check_yandex_name(self, token: str) -> str | None:
        """display_name владельца токена (login.yandex.ru/info) или None, если токен мёртв."""
        try:
            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    "https://login.yandex.ru/info?format=json",
                    headers={"Authorization": f"OAuth {token}"},
                ) as resp:
                    if resp.status != 200:
                        return None
                    data = await resp.json()
            return str(data.get("display_name") or data.get("login") or "").strip() or None
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("yandex token check failed: %s", exc)
            return None

    async def _yandex_iot_raw(self, token: str) -> tuple[dict, int]:
        """Полный /user/info (Authorization: OAuth, как Yandex.java sa_client):
        (данные, HTTP-статус). Данные — комнаты (id/name/devices) + устройства
        (id/external_id/room) — по ним строятся варианты комнат и колонка связи
        плеера с УДЯ. status 401 = OAuth-токен протух (строка-предупреждение на
        «Настройках»), 0 = запроса не было (нет токена/сеть упала). Любая
        ошибка/таймаут → ({}, 0): страница деградирует на KNOWN_ROOMS и «—».
        """
        if not token:
            return {}, 0
        try:
            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    YANDEX_IOT_INFO_URL,
                    headers={"Authorization": f"OAuth {token}"},
                ) as resp:
                    if resp.status != 200:
                        LOGGER.warning("iot user/info: HTTP %s — данные УДЯ недоступны", resp.status)
                        return {}, resp.status
                    data = await resp.json()
            if not isinstance(data, dict):
                return {}, resp.status
            LOGGER.info(
                "iot user/info: комнат %d, устройств %d",
                len(data.get("rooms") or []), len(data.get("devices") or []),
            )
            return data, resp.status
        except Exception as exc:  # noqa: BLE001 — страница статуса переживает всё
            LOGGER.warning("iot user/info failed: %s — варианты комнат: KNOWN_ROOMS", exc)
            return {}, 0

    async def _handle_room_set(self, request: web.Request) -> web.Response:
        """POST /rooms — выбор комнаты в списке плеера (форма на строку, как sa_client).

        player_id + room ('' = отвязать) → provider.set_player_room (персист в
        конфиг MA без рестарта) → 302 назад на страницу (как back=/general в java).
        Без провайдера (standalone/sim) — прямое обновление ctx.rooms.
        """
        form = await request.post()
        player_id = str(form.get("player_id") or "").strip()
        room = str(form.get("room") or "").strip()
        back = str(form.get("back") or "/")
        if not back.startswith("/"):
            back = "/"
        provider = getattr(self.ctx, "provider", None)
        if player_id:
            if provider is not None:
                try:
                    await provider.set_player_room(player_id, room)
                    LOGGER.info(
                        "rooms: POST /rooms %s → «%s» — сохранено в конфиг MA", player_id, room or "(нет)"
                    )
                except Exception as exc:  # noqa: BLE001
                    LOGGER.exception("rooms: сохранение не удалось")
                    return web.Response(
                        text=f"ERROR save room: {exc}", status=500, content_type="text/plain"
                    )
            else:  # standalone/sim: правим динамическую карту напрямую
                for bound_room in [r for r, pid in self.ctx.rooms.items() if pid == player_id]:
                    del self.ctx.rooms[bound_room]
                if room:
                    self.ctx.rooms[room] = player_id
                LOGGER.info("rooms (sim): %s → «%s»; комнаты: %s", player_id, room, dict(self.ctx.rooms))
        raise web.HTTPFound(back)

    async def _handle_jsonrpc(self, request: web.Request) -> web.Response:
        """POST/GET /jsonrpc.js — СОВМЕСТИМОСТЬ с LMS slim.request для Tasker.

        Tasker v50 тянет список избранного напрямую из LMS: POST /jsonrpc.js
        {"id":…,"method":"slim.request","params":["<player>",
        ["favorites","items","0","<count>","want_url:1"]]} и парсит
        result.loop_loop[].name; выбор пункта играет штатный
        /cmd?action=channel&player=…&value=<индекс>. Здесь отдаём тот же
        формат: result.loop_loop ≤20 записей текущего «Источник каналов»
        (Shortcuts | Favorite Radio). Прочие методы LMS не поддерживаются.
        """
        body: dict = {}
        if request.can_read_body:
            try:
                loaded = await request.json()
                if isinstance(loaded, dict):
                    body = loaded
            except Exception:  # noqa: BLE001 — мусорное тело не роняет эндпоинт
                body = {}
        rid = body.get("id") if isinstance(body, dict) else None
        params = body.get("params") if isinstance(body, dict) else None
        cmdlist = params[1] if isinstance(params, list) and len(params) > 1 else []
        if not isinstance(cmdlist, list):
            cmdlist = []
        low = [str(x).lower() for x in cmdlist]
        # slim.request favorites: ["favorites", "items", "<start>", "<count>", …]
        nums = [int(x) for x in low if x.isdigit()]
        start = nums[0] if nums else 0
        count = nums[1] if len(nums) > 1 else 20
        count = max(1, min(20, count))

        loop: list[dict] = []
        if "favorites" in low and "items" in low:
            try:
                items = await ma_api.channel_list(
                    self.ctx.mass,
                    source=self._current_channel_source(),
                    order_by=radio_order_key(
                        getattr(self.ctx.provider, "radio_order", None)
                    ),
                    limit=20,
                )
                loop = [
                    {
                        "name": str(getattr(it, "name", "") or ""),
                        "url": str(getattr(it, "uri", "") or ""),
                    }
                    for it in items[start:start + count]
                ]
            except Exception as exc:  # noqa: BLE001 — отдаём пустой список
                LOGGER.warning("jsonrpc favorites failed: %s", exc)
        return web.json_response(
            {
                "id": rid,
                "result": {"loop_loop": loop, "count": len(loop)},
                "params": params if isinstance(params, list) else [],
            }
        )

    async def _handle_channel_set(self, request: web.Request) -> web.Response:
        """POST /channels — источник каналов УДЯ 1–9 (форма на странице статуса).

        channel_source (favorite_radios|shortcuts) → provider.set_channel_source
        (персист в конфиг MA, рестарт не нужен) → 302 назад на страницу.
        Без провайдера (standalone/sim) — только лог (персиста нет).
        """
        form = await request.post()
        value = str(form.get("channel_source") or "").strip()
        back = str(form.get("back") or "/")
        if not back.startswith("/"):
            back = "/"
        provider = getattr(self.ctx, "provider", None)
        if provider is None:
            LOGGER.info("channels (sim): POST /channels %s — провайдера нет", value or "(пусто)")
        else:
            try:
                saved = await provider.set_channel_source(value)
                LOGGER.info("channels: POST /channels → %s — сохранено в конфиг MA", saved)
            except Exception as exc:
                LOGGER.exception("channels: сохранение не удалось")
                return web.Response(
                    text=f"ERROR save channel source: {exc}",
                    status=500,
                    content_type="text/plain",
                )
        raise web.HTTPFound(back)

    def _cloud_http(self) -> str:
        """http-база облака (OAuth-брокер): из CONF_CLOUD_URL провайдера или дефолт."""
        provider = getattr(self.ctx, "provider", None)
        raw = ""
        if provider is not None:
            try:
                raw = str(provider.get_config_value(CONF_CLOUD_URL) or "").strip()
            except Exception:  # noqa: BLE001
                raw = ""
        return cloud_http_url(raw)


def _playback_str(player) -> str:
    """Человекочитаемое состояние плеера MA для страницы статуса."""
    state = str(getattr(player, "playback_state", "")).rsplit(".", maxsplit=1)[-1].lower()
    return {"playing": "играет", "paused": "пауза", "idle": "простаивает"}.get(state, state or "-")


# --- роутинг фраз (чистая логика, тестируется без aiohttp) --------------------


async def handle_phrase(ctx, params: dict) -> str:
    """Выполнить фразу, вернуть текст для озвучки станцией.

    Параметры как в java: action, room, value, volume, player, redirect
    (redirect обрабатывает HTTP-слой PhraseServer). value: '+' на станциях
    кодирует пробел — aiohttp сам декодирует и %20, и '+'.
    """
    action = (params.get("action") or "").strip()
    if not action:
        return "BAD REQUEST NO ACTION IN QUERY"

    # --- Tasker-эндпоинты (без привязки к комнате) ---
    if action == "stop_all":
        return await _stop_all_text(ctx)
    if action == "spotify_link":
        return await _spotify_link_text(ctx, params)
    if action == "get_playlist":
        # get_playlist (Tasker): ОТДЕЛЬНОЕ правило окна — 10 строк вверх/вниз
        # от играющего (настройка tasker_getplaylist_lines, поле на /tasker);
        # явный value в запросе перекрывает настройку
        params.setdefault("value", str(_tasker_getplaylist_lines(ctx)))
        return _tasker_playlist_text(ctx, params)
    if action == "get_refresh_json":
        return json.dumps(
            await _tasker_refresh_data(ctx, params), ensure_ascii=False
        )
    # v1.0.6: room из «room» ИЛИ «player» (Tasker-виджеты шлют player=Комната
    # или player=имя плеера; резолвится обеими цепочками _room_command:
    # комнаты → имена плееров, регистронезависимо).
    room = (params.get("room") or params.get("player") or "").strip() or None
    value = params.get("value")
    if value is not None:
        value = str(value).replace("+", " ").strip()
    volume = params.get("volume")  # пока не используется (зарезервировано как в java)

    # v1.0.6 (28.12): источник команды — Tasker (learned/конфиг IP) или
    # станции/пульт. Tasker-пауза/стоп = «выключи музыку» (music_off:
    # выход из universal-группы + стоп, как УДЯ on=false).
    peer = str(params.get("_peer") or "").strip()
    tasker_peers = {_TASKER_LAST_IP.strip(),
                    str(_tasker_settings(ctx).get("tasker_ip") or "").strip()} - {""}
    tasker_hit = bool(peer) and peer in tasker_peers

    # поиск/избранное/радио — MA-комната обязательна
    if action.startswith("spotify_") or action in (
        "favorite_name", "radio_station", "find_artist", "find_file",
    ):
        return await _search_play(ctx, action, room, value)

    # базовые команды плеера комнаты (порт CommandsWithPlayer) + кнопки BT-пульта
    if action in (
        "toggle_music", "play", "pause", "next", "prev", "volume", "stop",
        "whats_playing", "whats_playing_text", "title",
        "switch_room", "switch_here",
        "play_pause", "volume_up", "volume_dn",
        "channel", "next_channel", "prev_channel",
        "volume_get", "bind_player", "repeat_toggle", "shuffle_toggle",
        "repeat_on", "repeat_off", "shuffle_on", "shuffle_off",
        "queue_debug",
    ):
        return await _room_command(ctx, action, room, value, tasker=tasker_hit)

    # jump_track (Tasker): переход на позицию плейлиста. index = номер строки
    # из get_playlist («3. …» — 1-базный); MA play_index — 0-базный.
    # Обрабатываем здесь (вне _room_command): нужен params.index.
    if action == "jump_track":
        try:
            pos = int(str(params.get("index") or value or "").strip())
        except (TypeError, ValueError):
            return "ERROR jump_track: index не задан (jump_track&index=N)"
        if pos < 1:
            return f"ERROR jump_track: index=1..N, пришло: {pos}"
        pid = ctx.resolve_player_id(room) if room else None
        if not pid and room:
            pid = _player_ref(ctx, room)
        if not pid:
            return f"ERROR: комната не найдена или плеер недоступен (room={room})"
        try:
            await ctx.mass.player_queues.play_index(pid, pos - 1)
            ma_api._note_playing(pid)
            return f"MA: перешёл на позицию {pos}"
        except Exception as exc:  # noqa: BLE001 — ошибка очереди в ответ
            return f"ERROR jump_track: {exc}"

    # voice (Tasker): команды навыка «раз два» («включи kraftwerk», «что
    # играет», «дальше»…) — та же логика process_command, комната/плеер
    # приходит явно (player=/room= из запроса Tasker).
    if action == "voice":
        return await alice_handler.process_command(
            ctx, None, value or "", room_override=room)

    # ma_* команды (порт MaCommands.java): player по имени/id, room как fallback
    if action == "ma_players":
        return _players_text(ctx)
    if action == "ma_state":
        return _player_state_text(ctx, (params.get("player") or room or "").strip())
    if action == "ma_volume":
        return await _volume_set_text(ctx, params.get("player"), value)
    if action in ("ma_vol_up", "ma_vol_dn"):
        return await _volume_step_text(ctx, params.get("player"), action)
    if action in ("ma_play_pause", "ma_next", "ma_prev"):
        return await _ma_simple_text(ctx, action, params.get("player"))

    if action == "voice_say":
        # этап 2 готов: облачный сценарий УДЯ — колонка говорит голосом Алисы
        # (порт YandexAliceSay sa_client; cookies — CONF_YA_COOKIES)
        return await alice_say.voice_say(ctx, params.get("alice"), value)
    return f"ERROR unknown action: {action}"


_VKL_RE = re.compile(r"^\s*(?:включи|включить)(?:\s+|$)", re.IGNORECASE)
_RADIO_RE = re.compile(r"^\s*радио(?:\s+|$)", re.IGNORECASE)
_NAIDI_RE = re.compile(r"^\s*(?:найди|найти)(?:\s+|$)", re.IGNORECASE)
_FILE_RE = re.compile(
    r"^\s*(?:файл|файлы)(?:\s+(?:на\s+)?диск\w*)?(?:\s+|$)", re.IGNORECASE
)
_FAV_RE = re.compile(r"^\s*избранное(?:\s+|$)", re.IGNORECASE)


def _strip_optional_vkluchi(
    query: str,
    keyword_radio: bool = False,
    keyword_find: bool = False,
    keyword_file: bool = False,
    keyword_favorite: bool = False,
) -> str:
    """Необязательное «включи»/«включить» в начале value («(включи) спотифай X»,
    «(включи) радио X»); для радио — ещё и ключевое «радио» («включи радио Дорожное»
    → «Дорожное»); для find_artist — ключевое «найди/найти» («найди Depeche Mode»
    → «Depeche Mode»); для find_file — ещё и «файл/файлы (на диске)»
    («найди файл на диске demo.mp3» → «demo.mp3»); для favorite_name — ключевое
    «избранное» («Избранное chillout» → «chillout»; кейс владельца 17.12:
    станция Лайт шлёт value целиком, «Избранное …» с заглавной — срез
    «избранное » в слушателе станции регистрозависим, ${PH#избранное } не
    берёт «Избранное …»). Колонка обычно срезает всё это сама, но /cmd —
    публичный контракт, поэтому сервер терпим к лишним словам."""
    query = _VKL_RE.sub("", query, count=1).strip()
    if keyword_radio:
        query = _RADIO_RE.sub("", query, count=1).strip()
    if keyword_find:
        query = _NAIDI_RE.sub("", query, count=1).strip()
    if keyword_file:
        query = _FILE_RE.sub("", query, count=1).strip()
    if keyword_favorite:
        query = _FAV_RE.sub("", query, count=1).strip()
    return query


async def _search_play(ctx, action: str, room: str | None, value: str | None) -> str:
    """spotify_*/find_artist/find_file/favorite_name/radio_station + журнал запросов."""
    query = _strip_optional_vkluchi(
        value or "",
        keyword_radio=action == "radio_station",
        keyword_find=action in ("find_artist", "find_file"),
        keyword_file=action == "find_file",
        keyword_favorite=action == "favorite_name",
    )
    requests_log.log_request(f"[{room or chr(0x2014)}] {query or action}")
    answer = await _search_play_do(ctx, action, room, value)
    requests_log.log_result(answer.splitlines()[0] if answer else "")
    return answer


async def _search_play_do(ctx, action: str, room: str | None, value: str | None) -> str:
    """MA-комната → player_id → ma_api."""
    pid = ctx.resolve_player_id(room) if room else None
    if not pid and room:
        # имя/id плеера MA напрямую (кейс владельца 17.12: HA-дашборд «Музыка»
        # шлёт название ПЛЕЕРА в поле room — «Улица», «HomePod1» и т.п.)
        pid = _player_ref(ctx, room)
    if not pid:
        return f"ERROR: комната не найдена или плеер недоступен (room={room})\n{_players_text(ctx)}"
    query = _strip_optional_vkluchi(
        value or "",
        keyword_radio=action == "radio_station",
        keyword_find=action in ("find_artist", "find_file"),
        keyword_file=action == "find_file",
        keyword_favorite=action == "favorite_name",
    )
    if not query:
        return "ERROR пустое value"
    mass = ctx.mass
    # включение воспроизведения поиском: перед стартом — пресет
    # «Время-Громкость» (wake sa_client: громкость по времени при включении)
    await timevol_mod.apply_for_player(ctx, pid)
    if action == "spotify_artist":
        return await ma_api.artist_top_tracks_play(mass, pid, query)
    if action in ("find_artist", "find_file"):
        # единый поиск Excel «(найди | файл | диск) [вид] X»: диск → фолбэк
        # глобально; триггеры/вид разбирает ma_api.find_media_play (raw value)
        return await ma_api.find_media_play(
            mass, pid, value or "",
            default_media="artist" if action == "find_artist" else "track",
        )
    if action == "favorite_name":
        return await ma_api.favorite_name_play(
            mass, pid, query,
            source=channel_source(str(getattr(ctx.provider, "channel_source", None) or "")),
        )
    if action == "radio_station":
        return await ma_api.radio_search_play(mass, pid, query)
    media_type = {
        "spotify_track": ("track", "трек"),
        "spotify_album": ("album", "альбом"),
        "spotify_playlist": ("playlist", "плейлист"),
    }.get(action)
    if not media_type:
        return f"ERROR unknown action: {action}"
    return await ma_api.search_first_play(mass, pid, query, media_type[0], media_type[1])


def _remote_volume_step(ctx) -> int:
    """Шаг громкости кнопок Vol+/Vol− BT-пульта: config провайдера
    CONF_REMOTE_VOLUME_STEP (глобально для всех пультов, страница /btremote),
    парсинг/кламп/дефолт — config.remote_volume_step."""
    provider = getattr(ctx, "provider", None)
    getter = getattr(provider, "get_config_value", None)
    raw = getter(CONF_REMOTE_VOLUME_STEP) if callable(getter) else None
    return remote_volume_step(raw)


async def _room_command(ctx, action: str, room: str | None, value: str | None,
                        tasker: bool = False) -> str:
    """Команды «в комнате» (в т.ч. кнопки BT-пульта): toggle/play_pause/play/pause,
    next/prev/volume/volume_up/dn/channel(±)/whats_playing/switch.
    tasker=True — команда пришла из Tasker: пауза/стоп = «выключи музыку»
    (music_off: выход из universal-группы + стоп), как УДЯ on=false."""
    pid = ctx.resolve_player_id(room) if room else None
    if not pid and room:
        # имя/id плеера MA напрямую (кейс владельца 17.12: HA-дашборд «Музыка»
        # шлёт название ПЛЕЕРА в поле room — «Улица», «HomePod1» и т.п.)
        pid = _player_ref(ctx, room)
    if action in ("whats_playing", "whats_playing_text", "title"):
        # ЕДИНЫЙ текст (владелец 18.12) — ДО guard'а: работает и когда плеер
        # комнаты недоступен (спека: «плеер не играет → Сейчас <Плеер> не
        # играет, играет …»); pid None = считаем не играющим
        mass = ctx.mass
        pname = ""
        if pid:
            pl = mass.players.get_player(pid)
            pname = str(getattr(pl, "name", "") or "") if pl else ""
        text = await ma_api.whats_playing_report(mass, pid, pname or room or "")
        return re.sub(r"^MA:\s*", "", text, count=1)
    if not pid:
        return f"ERROR: комната не найдена или плеер недоступен (room={room})\n{_players_text(ctx)}"
    mass = ctx.mass
    if action == "queue_debug":
        parts_dbg = []
        for pl in mass.players.all_players():
            pid = str(pl.player_id)
            try:
                q = mass.player_queues.get_active_queue(pid)
            except Exception:  # noqa: BLE001
                q = None
            ci = getattr(q, "current_item", None) if q is not None else None
            st = ma_api.player_state(mass, pid).get("playback", "?")
            parts_dbg.append(
                f"{pl.name} [{pid}] pb={st} "
                f"q={ma_api._queue_state(mass, pid)} "
                f"synced_to={getattr(pl, 'synced_to', None)} "
                f"group={list(getattr(pl, 'group_members', []) or [])} "
                f"static={list(getattr(pl, 'static_group_members', []) or [])} "
                f"item={getattr(ci, 'name', None) if ci is not None else None}"
            )
        return " | ".join(parts_dbg)
    if action in ("toggle_music", "play_pause"):
        # play_pause — кнопка пульта: тот же toggle по текущему состоянию
        st = ma_api.player_state(mass, pid)
        if st["playback"] == "playing":
            # v3 (30.12, правило владельца): кнопки pause/play — ТОЛЬКО через
            # логику «выключи музыку», прямых pause плеера не юзаем. Прямая
            # пауза участника universal-группы = пауза ВСЕЙ группы (кейс
            # 30.12 07:18: Улица+Гостиная играли, ⏯ на Улице — обе молчали).
            # music_off: выход из группы (очередь переносится оставшимся
            # с автозапуском, группа удаляется) + стоп; одиночка — стоп.
            return ("MA: выключаю" if await ma_api.music_off(mass, pid)
                    else "ERROR ma music_off")
        # включение плеера: пресет «Время-Громкость» + правила «включи музыку»
        # v3 (Universal Group Player: подключение к играющим / своя очередь /
        # первое из избранного)
        await timevol_mod.apply_for_player(ctx, pid)
        return "MA: играем" if await ma_api.music_on(
            mass, pid,
            source=channel_source(getattr(ctx.provider, "channel_source", None)),
            order_by=radio_order_key(getattr(ctx.provider, "radio_order", None)),
            provider=getattr(ctx, "provider", None),
            ctx=ctx,
        ) else "ERROR ma play"
    if action == "play":
        # включение плеера: пресет «Время-Громкость» + правила «включи музыку» v3
        await timevol_mod.apply_for_player(ctx, pid)
        return "MA: играем" if await ma_api.music_on(
            mass, pid,
            source=channel_source(getattr(ctx.provider, "channel_source", None)),
            order_by=radio_order_key(getattr(ctx.provider, "radio_order", None)),
            provider=getattr(ctx, "provider", None),
            ctx=ctx,
        ) else "ERROR ma play"
    if action == "pause":
        # v3 (30.12): пауза = «выключи музыку» для любого источника
        # (Tasker/УДЯ/пульт/HTTP) — прямых pause плеера не юзаем
        return ("MA: выключаю" if await ma_api.music_off(mass, pid)
                else "ERROR ma music_off")
    if action == "stop":
        # v3 (30.12): стоп = та же логика «выключи музыку» (turn off music)
        return ("MA: выключаю" if await ma_api.music_off(mass, pid)
                else "ERROR ma music_off")
    if action == "next":
        return "ma next OK" if await ma_api.next_track(mass, pid) else "ERROR ma next"
    if action == "prev":
        return "ma prev OK" if await ma_api.previous_track(mass, pid) else "ERROR ma prev"
    if action == "volume":
        try:
            level = int((value or "").strip())
        except ValueError:
            return f"ERROR volume: value=0..100, пришло: {value}"
        if not 0 <= level <= 100:
            return f"ERROR volume: 0..100, пришло: {level}"
        _REMOTE_LAST_VOL[pid] = (time.monotonic(), level)  # резерв до await (см. volume_up)
        ok = await ma_api.volume_set(mass, pid, level)
        if not ok:
            _REMOTE_LAST_VOL.pop(pid, None)
        # Tasker (27.12): на изменение громкости — только цифра реальной громкости
        return str(level) if ok else "ERROR ma volume_set"
    if action in ("volume_up", "volume_dn"):
        # кнопки пульта Vol+/Vol−: шаг громкости — глобальная настройка
        # /btremote (CONF_REMOTE_VOLUME_STEP, дефолт 3) с клампом 0..100;
        # база уровня — с optimistic-учётом последнего set (см. _REMOTE_LAST_VOL)
        step = _remote_volume_step(ctx)
        cur = ma_api.player_state(mass, pid)["volume"]
        now = time.monotonic()
        last_ts, last_val = _REMOTE_LAST_VOL.get(pid, (0.0, cur))
        if 0 < now - last_ts < _REMOTE_LAST_VOL_TTL and last_val != cur:
            cur = last_val  # состояние MA ещё не подтянулось — считаем от set
        level = max(0, min(100, cur + (step if action == "volume_up" else -step)))
        # резерв ДО await: перекрывающиеся запросы (hold-to-repeat пульта)
        # не смогут прочитать старую базу в окне event loop; при сбое — откат
        _REMOTE_LAST_VOL[pid] = (now, level)
        ok = await ma_api.volume_set(mass, pid, level)
        if not ok:
            _REMOTE_LAST_VOL.pop(pid, None)
        # Tasker (27.12): на изменение громкости — только цифра реальной громкости
        return str(level) if ok else "ERROR ma volume_set"
    if action == "channel":
        # кнопки 1..9 пульта: абсолютный канал → N-я запись источника
        # (тот же путь, что голосовое «канал N» УДЯ — ctx.do_command)
        try:
            ch = int((value or "").strip())
        except ValueError:
            return f"ERROR channel: value=1..9, пришло: {value}"
        if not await ctx.do_command(room, "channel", ch, False):
            return f"ERROR ma channel {ch}"
        return f"MA: канал {ctx.current_channel(room)}"
    if action in ("next_channel", "prev_channel"):
        # ▲/▼ пульта: листание каналов ±1 по источнику (кламп 1..размер списка)
        delta = 1 if action == "next_channel" else -1
        if not await ctx.do_command(room, "channel", delta, True):
            return "ERROR ma channel step"
        return f"MA: канал {ctx.current_channel(room)}"
    if action == "switch_here":
        return await ma_api.switch_here(ctx.mass, ctx, room)
    if action == "switch_room":
        # value — целевая комната ИЛИ имя плеера: switch_here сам разрулит
        # (комната, неточная комната, имя колонки — фаззи, как в избранном);
        # пусто (пульт без хвоста) — текущая комната станции
        target = (value or "").strip() or room
        return await ma_api.switch_here(ctx.mass, ctx, target)
    if action in (
        "repeat_toggle", "shuffle_toggle", "repeat_on", "repeat_off",
        "shuffle_on", "shuffle_off",
    ):
        # тумблеры станционного скрипта v6/v7 (целые слова «повтор»/«рандом»):
        # состояние очереди читает мост — LMS-jstat станции больше не нужен.
        # _on/_off — явные set-команды java-контракта (stateForRun «Повтор»/
        # «Рандом», их шлют Tasker-виджеты и пульты; кейс владельца 17.12
        # 07:40-41: «ERROR unknown action: shuffle_on»).
        is_repeat = action.startswith("repeat")
        if action.endswith("_toggle"):
            on = not ma_api.queue_flags(mass, pid)[("repeat" if is_repeat else "shuffle")]
        else:
            on = action.endswith("_on")
        setter = ma_api.repeat_set if is_repeat else ma_api.shuffle_set
        if await setter(mass, pid, on):
            if is_repeat:
                return "повтор включён" if on else "повтор выключен"
            return "рандом включён" if on else "рандом выключен"
        return "ERROR ma repeat" if is_repeat else "ERROR ma shuffle"
    if action == "volume_get":
        # чтение громкости (паритет «какая громкость» навыка «Раз Два»)
        return f"громкость {ma_api.player_state(mass, pid)['volume']}"
    if action == "bind_player":
        # привязка плеера (колонки) к комнате: value — имя/id плеера
        # (паритет «выбери/включи колонку Y» навыка «Раз Два»)
        provider = getattr(ctx, "provider", None)
        setter = getattr(provider, "set_player_room", None)
        if not callable(setter):
            return "ERROR: провайдера нет (sim)"
        if not (value or "").strip():
            return "ERROR bind_player: укажите имя плеера (value)"
        target = _player_ref(ctx, value.strip())
        if not target:
            return f"ERROR: плеер «{value}» не найден"
        await setter(target, room)
        return f"MA: колонка {value.strip()} → {room}"
    return f"ERROR unknown action: {action}"


# --- ma_* хелперы (порт MaCommands.java: резолв плеера по имени/id) ------------


def _all_players(ctx) -> list:
    try:
        return sorted(ctx.mass.players.all_players(), key=lambda p: p.name)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("players listing failed: %s", exc)
        return []


def _player_ref(ctx, ref: str | None) -> str | None:
    """player_id по точному id или уникальному имени (дубль имени → None, как в java)."""
    ref = (ref or "").strip()
    if not ref:
        return None
    players = _all_players(ctx)
    for p in players:
        if p.player_id == ref:
            return p.player_id
    matches = [p for p in players if (p.name or "").lower() == ref.lower()]
    return matches[0].player_id if len(matches) == 1 else None


def _playback_str(player) -> str:
    st = getattr(player, "playback_state", None)
    return st.value if st is not None and hasattr(st, "value") else str(st or "idle")


def _players_text(ctx) -> str:
    players = _all_players(ctx)
    if not players:
        return "MA плееров нет"
    lines = []
    for p in players:
        lines.append(
            f"{p.name} | {p.player_id} | {_playback_str(p)}"
            f" | vol {int(getattr(p, 'volume_level', 0) or 0)}"
            + ("" if getattr(p, "available", True) else " | UNAVAILABLE")
        )
    return "\n".join(lines)


def _player_state_text(ctx, ref: str) -> str:
    pid = _player_ref(ctx, ref)
    if pid is None:
        return f"ERROR: плеер не найден (player={ref})\n{_players_text(ctx)}"
    p = ctx.mass.players.get_player(pid)
    return (
        f"{p.name}: {_playback_str(p)}, громкость {int(getattr(p, 'volume_level', 0) or 0)}"
        + ("" if getattr(p, "available", True) else ", UNAVAILABLE")
        + f" ({pid})"
    )


async def _ma_simple_text(ctx, action: str, ref: str | None) -> str:
    """ma_play_pause / ma_next / ma_prev → ma_api (текст ответа как в java)."""
    pid = _player_ref(ctx, ref)
    if pid is None:
        return f"ERROR: плеер не найден (player={ref})\n{_players_text(ctx)}"
    if action == "ma_play_pause":
        # v3 (30.12): play_pause кнопки — только через логику
        # «включи/выключи музыку» (правило владельца)
        st = ma_api.player_state(ctx.mass, pid)
        if st.get("playback") == "playing":
            ok = await ma_api.music_off(ctx.mass, pid)
        else:
            if timevol_mod is not None:
                await timevol_mod.apply_for_player(ctx, pid)
            ok = await ma_api.music_on(
                ctx.mass, pid,
                source=channel_source(getattr(ctx.provider, "channel_source", None)),
                order_by=radio_order_key(getattr(ctx.provider, "radio_order", None)),
                provider=getattr(ctx, "provider", None),
                ctx=ctx,
            )
        what = "play_pause"
    elif action == "ma_next":
        ok = await ma_api.next_track(ctx.mass, pid)
        what = "next"
    else:
        ok = await ma_api.previous_track(ctx.mass, pid)
        what = "prev"
    if not ok:
        return f"ERROR ma {what}"
    p = ctx.mass.players.get_player(pid)
    return f"ma {what} OK ({p.name if p else pid})"


async def _volume_set_text(ctx, ref: str | None, value: str | None) -> str:
    pid = _player_ref(ctx, ref)
    if pid is None:
        return f"ERROR: плеер не найден (player={ref})\n{_players_text(ctx)}"
    try:
        level = int((value or "").strip())
    except ValueError:
        return f"ERROR ma_volume: value=0..100, пришло: {value}"
    if not 0 <= level <= 100:
        return f"ERROR ma_volume: 0..100, пришло: {level}"
    ok = await ma_api.volume_set(ctx.mass, pid, level)
    if not ok:
        return "ERROR ma volume_set"
    p = ctx.mass.players.get_player(pid)
    return f"ma volume_set {level} OK ({p.name if p else pid})"


async def _volume_step_text(ctx, ref: str | None, action: str) -> str:
    pid = _player_ref(ctx, ref)
    if pid is None:
        return f"ERROR: плеер не найден (player={ref})\n{_players_text(ctx)}"
    cur = ma_api.player_state(ctx.mass, pid)["volume"]
    step = VOL_STEP if action == "ma_vol_up" else -VOL_STEP
    level = max(0, min(100, cur + step))
    ok = await ma_api.volume_set(ctx.mass, pid, level)
    if not ok:
        return "ERROR ma volume_set"
    p = ctx.mass.players.get_player(pid)
    return f"ma volume {cur}→{level} OK ({p.name if p else pid})"


# --- Tasker-эндпоинты (порт sa_client Tasker.java / CommandsWith*) ----------

# ссылка из «Поделиться» Spotify: open.spotify.com/<тип>/<id> или spotify:<тип>:<id>
_SPOTIFY_LINK_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[a-z]{2}/)?(track|album|playlist|artist)/([A-Za-z0-9]+)"
    r"|spotify:(track|album|playlist|artist):([A-Za-z0-9]+))",
    re.IGNORECASE,
)
_SPOTIFY_LABELS = {
    "track": "трек",
    "album": "альбом",
    "playlist": "плейлист",
    "artist": "артиста",
}


async def _stop_all_text(ctx) -> str:
    """stop_all: пауза всех привязанных комнат (java CommandsWithoutPlayer)."""
    rooms = dict(ctx.rooms)
    if not rooms:
        return "MA: комнат не найдено"
    done = 0
    for room in rooms:
        try:
            # on=False = пауза ( Ungroup при группе), как «выключи музыку»
            if await ctx.do_command(room, "on", False, False):
                done += 1
        except Exception as exc:  # noqa: BLE001 — идём дальше по комнатам
            LOGGER.warning("stop_all %s failed: %s", room, exc)
    if not done:
        return "MA: никого не удалось остановить"
    return f"MA: пауза на {done}/{len(rooms)}"


async def _spotify_link_text(ctx, params: dict) -> str:
    """spotify_link: ссылка из «Поделиться» Spotify → play_media по uri.
    Плеер: player= (id/имя) или room= (комната УДЯ)."""
    ref = str(params.get("player") or params.get("room") or "").strip()
    pid = _player_ref(ctx, ref) if ref else None
    if not pid and ref:
        pid = ctx.resolve_player_id(ref) if ref in ctx.rooms else None
    if not pid:
        return f"ERROR: плеер не найден ({ref or 'player не задан'})"
    m = _SPOTIFY_LINK_RE.search(str(params.get("value") or ""))
    if not m:
        return "ERROR: в value нет ссылки Spotify"
    kind = (m.group(1) or m.group(3)).lower()
    item_id = m.group(2) or m.group(4)
    uri = f"spotify:{kind}:{item_id}"
    label = _SPOTIFY_LABELS.get(kind, kind)
    # включение воспроизведения по ссылке — пресет «Время-Громкость» (wake)
    await timevol_mod.apply_for_player(ctx, pid)
    ok = await ma_api.play_media(ctx.mass, pid, uri)
    if not ok:
        return "ERROR ma play_media"
    return f"MA: играю {label} по ссылке"


# --- Tasker: настройки виджетов и колбэк обновления (порт SettingsTasker +
# Tasker.sendRequestToTaskerRunRefreshAsync sa_client) ------------------------

# действия, которые шлёт BT-пульт (btrcv) — отличить от лок.команд станции
BT_REMOTE_ACTIONS: tuple[str, ...] = ("play_pause", "vol_up", "vol_dn")

TASKER_DEFAULTS = {
    "tasker_refresh": "true",           # TASKER_TOGGLE_REFRESH (в java по умолчанию вкл)
    "tasker_add_player_name": "false",  # TASKER_ADD_PLAYER_NAME
    "tasker_ip": "192.168.1.126",       # TASKER_STRING_IP
    "tasker_port": "1821",              # TASKER_STRING_PORT
    "tasker_delay": "1.5",              # сек паузы перед сбором refresh-JSON
    "tasker_playlist_lines": "3",       # строк вверх/вниз от играющего в PLAYLIST
    "tasker_playlist_crop": "50",       # символов в названии позиции PLAYLIST
    "tasker_getplaylist_lines": "10",   # строк вверх/вниз от играющего в get_playlist
}

# последний IP, с которого приходил refresh от Tasker (request.remote): у
# телефона IP плавает (DHCP) — пингуем 1821 по свежему, конфиг tasker_ip —
# фолбэк. Выученный IP также распознаётся как источник «tasker» (_cmd_source).
_TASKER_LAST_IP = ""


def _learn_tasker_ip(ip: str) -> bool:
    """Запомнить IP устройства с Tasker (из request.remote refresh-запроса)."""
    global _TASKER_LAST_IP
    ip = (ip or "").strip()
    if not ip:
        return False
    _TASKER_LAST_IP = ip
    return True


# фоновые пинги Tasker (ответ /cmd не ждёт сбор состояния)
_TASKER_BG: set = set()
_TASKER_PING_LOCK: asyncio.Lock | None = None


def _tasker_ping_lock() -> asyncio.Lock:
    """Сериализация пингов: быстрые действия подряд не должны менять порядок
    refresh-ов (последнее состояние должно прийти последним)."""
    global _TASKER_PING_LOCK
    if _TASKER_PING_LOCK is None:
        _TASKER_PING_LOCK = asyncio.Lock()
    return _TASKER_PING_LOCK


def _tasker_delay_s(ctx) -> float:
    """Пауза (сек) после действия перед сбором refresh-JSON: MA применяет
    команду асинхронно — состояние надо снимать, когда оно уже применилось.
    RAW-ключ tasker_delay, клэмп 0..10."""
    try:
        return max(0.0, min(10.0, float(
            str(_tasker_settings(ctx).get("tasker_delay") or 1.5)
        )))
    except (TypeError, ValueError):
        return 1.5


def _tasker_playlist_lines(ctx) -> int:
    """Сколько строк вверх/вниз от играющего оставлять в PLAYLIST
    (RAW tasker_playlist_lines, дефолт 3, клэмп 0..50)."""
    try:
        return max(0, min(50, int(str(
            _tasker_settings(ctx).get("tasker_playlist_lines") or 3))))
    except (TypeError, ValueError):
        return 3


def _tasker_playlist_crop(ctx) -> int:
    """Обрезать название позиции PLAYLIST до N символов
    (RAW tasker_playlist_crop, дефолт 50, клэмп 10..300)."""
    try:
        return max(10, min(300, int(str(
            _tasker_settings(ctx).get("tasker_playlist_crop") or 50))))
    except (TypeError, ValueError):
        return 50


def _tasker_getplaylist_lines(ctx) -> int:
    """Строк вверх/вниз от играющего в get_playlist (отдельное правило окна
    для явного запроса плейлиста Tasker; RAW tasker_getplaylist_lines,
    дефолт 10, клэмп 0..50)."""
    try:
        return max(0, min(50, int(str(
            _tasker_settings(ctx).get("tasker_getplaylist_lines") or 10))))
    except (TypeError, ValueError):
        return 10


async def _tasker_notify_bg(ctx, params: dict) -> None:
    """Фоновый пинг Tasker (asyncio.create_task в /cmd): исключения гасим —
    ответ /cmd не должен ждать ни пинга, ни его задержки."""
    try:
        await _tasker_notify_for_params(ctx, params)
    except Exception as exc:  # noqa: BLE001 — виджеты не критичны
        LOGGER.warning("tasker notify failed: %s", exc)

# Действия, после которых мост пингует Tasker (обновление виджетов).
# Read-only действия (get_refresh_json/get_playlist/whats_playing*/title/
# favorites из /jsonrpc.js) в список НЕ входят: их дёргает сам таск Refresh
# Tasker — уведомление по ним дало бы бесконечный цикл.
TASKER_NOTIFY_ACTIONS = frozenset({
    "next", "prev", "jump_track", "play", "play_pause", "toggle_music",
    "turn_on_music", "stop",
    "pause",
    # volume/volume_up/volume_dn — ИСКЛЮЧЕНИЕ (27.12): на изменение громкости
    # рефреш не шлём, /cmd отвечает только цифрой реальной громкости
    "channel", "next_channel", "prev_channel",
    "switch_here", "switch_room",
    "repeat_on", "repeat_off", "shuffle_on", "shuffle_off",
    "spotify_artist", "spotify_album", "spotify_track", "spotify_playlist",
    "favorite_name", "radio_station", "spotify_link", "stop_all",
})

_ROOT_BADGE = (
    "<span style='background:#e8590c;color:#fff;border-radius:4px;"
    "padding:0 5px;font-size:0.75em;font-weight:bold'>root</span>"
)

# «Как поднять BT-приёмник на Linux» (/btreceiver) — текстовый перенос стека
# alice-root-wizard/bt_remote.sh (рут Лайт) на любой Linux с BT-донглом.
_BTRECEIVER_PAGE = (
    "<fieldset><legend><b>Что это</b></legend>"
    "<p>BT-приёмник пульта — это машина (ПК, Raspberry Pi, любой Linux с "
    "BT-донглом/встроенным BT), на которой работает связка: <b>BlueZ</b> "
    "(сопряжение пульта) + <b>evdev-демон</b> (читает кнопки из /dev/input и "
    "стреляет HTTP в мост). Итог — тот же, что на рутованной Станции Лайт: "
    "кнопки пульта управляют плеером <b>комнаты</b> через "
    "<code>/cmd</code> моста. Архитектура ROOM-ONLY: на приёмнике хранится "
    "только <b>комната</b>, плеер комнаты резолвит мост (привязки на "
    "<a href='/'>Настройках</a>).</p>"
    "<p>Готовый автомат для Лайт: <code>alice-root-wizard/bt_remote.sh</code> "
    "(репозиторий lyrion-yandex-bridge) — здесь те же шаги, но руками.</p>"
    "</fieldset>"
    "<fieldset><legend><b>1. Стек BlueZ</b></legend>"
    "<pre>Debian/Ubuntu/RPi:  sudo apt install bluez\n"
    "# демон под супервизором (упал — поднимется), как на Лайт:\n"
    "bluetoothd -n -E -p input,hog &\n"
    "rfkill unblock bluetooth; hciconfig hci0 up   # или: bluetoothctl power on</pre>"
    "<p>На встроенных системах (Entware на Стрите): "
    "<code>opkg install bluez-daemon bluez-libs bluez-utils wget</code>; "
    "D-Bus поднимайте на <b>отдельном сокете</b> (например /opt/var/run/dbus), "
    "вендорский не трогайте.</p>"
    "</fieldset>"
    "<fieldset><legend><b>2. Тюнинг BlueZ (эталон, без него BLE HID-пары падают)</b></legend>"
    "<pre># /etc/bluetooth/input.conf\n"
    "[General]\n"
    "UserspaceHID = true\n"
    "LEAutoSecurity = true\n"
    "ClassicBondedOnly = false\n"
    "IdleTimeout = 0\n\n"
    "# /etc/bluetooth/main.conf\n"
    "[General]\n"
    "ControllerMode = dual\n"
    "TemporaryTimeout = 0\n"
    "Experimental = true\n"
    "KernelExperimental = true\n"
    "Privacy = device\n\n"
    "[GATT]\n"
    "Cache = off</pre>"
    "</fieldset>"
    "<fieldset><legend><b>3. Сопряжение пульта</b></legend>"
    "<pre>bluetoothctl\n"
    "  power on; agent on; default-agent; discoverable on; pairable on; scan on\n"
    "# зажмите комбо паринга на пульте (LED мигает), затем:\n"
    "  pair &lt;MAC&gt;; trust &lt;MAC&gt;; connect &lt;MAC&gt;</pre>"
    "<p>Комбо: <b>G20S PRO</b> OK+Return · <b>ATV3</b> Back+Home · "
    "<b>Xiaomi RC</b> Home+Menu · <b>BPR2S</b> OK+Vol− (3-5 сек).</p>"
    "<p>Устройство ввода: <code>ls /dev/input/by-id</code>; проверить кнопки: "
    "<code>evtest</code>.</p>"
    "</fieldset>"
    "<fieldset><legend><b>4. Демон кнопок → HTTP /cmd моста</b></legend>"
    "<p>Открывайте input-устройство с <code>EVIOCGRAB</code> (<b>только один</b> "
    "grab-процесс — иначе драка), поток строк <code>code value</code> "
    "(value=1 — нажатие) и маппинг, как btkeys-grab v5.2 на Лайт:</p>"
    "<pre>105|165 → prev          106|163 → next\n"
    "353|164|272 → play_pause          115 → volume_up      114 → volume_dn\n"
    "113 → stop_all (все комнаты)      172 → switch_here (Home)\n"
    "103|280 → prev_channel            108|281 → next_channel\n"
    "408|418|217|582 → «что играет» (whats_playing_text + voice_say)\n"
    "2..11 → channel &amp;value=1..9 (избранное)</pre>"
    "<p>Запрос: <code>wget -qO- \"http://МOСТ:8888/cmd?action=next&amp;room=Гостиная\"</code>. "
    "Конфиг приёмника (аналог /data/opt/bt.conf): "
    "<code>server ip:8888</code>, <code>default Комната</code>, "
    "<code>&lt;MAC пульта&gt; Комната</code> — по слушателю на пульт.</p>"
    "</fieldset>"
    "<fieldset><legend><b>5. «Что играет» с озвучкой (кнопка Search)</b></legend>"
    "<p><code>/cmd?action=whats_playing_text&amp;room=X</code> → текст ответа → "
    "<code>/cmd?action=voice_say&amp;alice=&lt;quasar-id станции комнаты&gt;&amp;value=…</code> "
    "(голос настоящей Алисы через облако; id — из привязок «это комната» навыка, "
    "ключ <code>alice_rooms</code>).</p>"
    "</fieldset>"
    "<fieldset><legend><b>6. Автозапуск</b></legend>"
    "<pre># /etc/systemd/system/btrcv.service (для каждого пульта свой инстанс)\n"
    "[Service]\n"
    "ExecStart=/usr/local/bin/btkeys-grab.sh 00:11:22:33:44:55 Гостиная\n"
    "Restart=always\n"
    "RestartSec=5\n"
    "[Install]\n"
    "WantedBy=multi-user.target</pre>"
    "</fieldset>"
    "<fieldset><legend><b>7. Грабли (опыт Лайт)</b></legend>"
    "<ul>"
    "<li>EVIOCGRAB берёт <b>один</b> процесс — два демона дерутся за поток;</li>"
    "<li>перезапись работающего демона = «Text file busy» — гасите перед апдейтом;</li>"
    "<li>на busybox-системах wget глючит на ответах моста — полноценный wget;</li>"
    "<li>персист бондов: /var/lib/bluetooth должен переживать ребут (на read-only "
    "root — symlink на data-раздел, как /data/opt/bluetooth на Лайт);</li>"
    "<li>аэромышь (BPR2S) шлёт REL-поток от гироскопа — фильтруйте «M code value» "
    "и предупреждайте бипами.</li>"
    "</ul>"
    "<p>Вопросы: <a href='https://t.me/yandex_bridge' target='_blank' "
    "rel='noopener'>t.me/yandex_bridge</a></p>"
    "</fieldset>"
)


def _iot_room_names(iot: dict | list) -> list[str]:
    """Имена комнат УДЯ из /user/info (варианты выпадающих списков).

    Терпит упрощённые ответы: dict /user/info → имена комнат; готовый список
    имён (тестовые фейки) → как есть; пусто/неизвестное → [] (фолбэк
    KNOWN_ROOMS на странице).
    """
    if isinstance(iot, list):
        return [str(r).strip() for r in iot if str(r).strip()]
    if not isinstance(iot, dict):
        return []
    rooms = [str(r.get("name") or "").strip() for r in (iot.get("rooms") or [])]
    return [r for r in rooms if r]


def _iot_device_map(iot: dict | list) -> dict[str, dict]:
    """Карта устройств УДЯ по external_id: {ext: {"id", "room", "room_name"}}.

    Устройства «музыка» нашего скилла тоже приходят в /user/info (см. живой
    ответ владельца 2026-12-13: skill_id брокера, external_id = uuid3 от
    «музыка|uid|комната») — по ней строится колонка связи плеера с УДЯ.
    Не-dict (упрощённые/пустые ответы) → {}.
    """
    if not isinstance(iot, dict):
        return {}
    room_names = {
        str(r.get("id") or ""): str(r.get("name") or "").strip()
        for r in (iot.get("rooms") or [])
    }
    out: dict[str, dict] = {}
    for dev in (iot.get("devices") or []):
        ext = str(dev.get("external_id") or "").strip()
        if not ext:
            continue
        rid = str(dev.get("room") or "")
        out[ext] = {
            "id": str(dev.get("id") or ""),
            "room": rid,
            "room_name": room_names.get(rid, ""),
        }
    return out


def _tasker_settings(ctx) -> dict[str, str]:
    """Настройки Tasker: RAW-ключи конфига провайдера (tasker_*), дефолты как
    в SettingsTasker; RAW-чтение переживает рестарт без ConfigEntry (правило
    CLINE.md 2026-12-11, паттерн alice_rooms); sim/standalone — ctx._tasker_raw."""
    values = dict(TASKER_DEFAULTS)
    provider = getattr(ctx, "provider", None)
    if provider is not None:
        try:
            for key in TASKER_DEFAULTS:
                raw = ctx.mass.config.get_raw_provider_config_value(
                    provider.instance_id, key)
                if raw is not None and str(raw).strip():
                    values[key] = str(raw)
        except Exception as exc:  # noqa: BLE001 — конфиг недоступен
            LOGGER.warning("tasker: чтение настроек не удалось: %s", exc)
    sim = getattr(ctx, "_tasker_raw", None)
    if isinstance(sim, dict):
        for key in TASKER_DEFAULTS:
            if sim.get(key) is not None and str(sim[key]).strip():
                values[key] = str(sim[key])
    return values


def _save_tasker_settings(ctx, values: dict[str, str]) -> None:
    """Персист tasker_*: provider._update_config_value(immediate=True);
    в sim/standalone (провайдера нет) — атрибут ctx._tasker_raw."""
    provider = getattr(ctx, "provider", None)
    setter = getattr(provider, "_update_config_value", None)
    if callable(setter):
        try:
            for key, val in values.items():
                setter(key, val, immediate=True)
            LOGGER.info("tasker: настройки сохранены в конфиг MA: %s", values)
            return
        except Exception as exc:  # noqa: BLE001 — падаем в sim-режим
            LOGGER.warning("tasker: сохранение в конфиг не удалось: %s", exc)
    sim = getattr(ctx, "_tasker_raw", None)
    if not isinstance(sim, dict):
        sim = {}
        try:
            ctx._tasker_raw = sim
        except Exception:  # noqa: BLE001 — совсем фейковый ctx
            return
    sim.update(values)


TASKER_HIDDEN_KEY = "tasker_hidden"  # RAW-ключ: JSON-список player_id, скрытых из Tasker


def _load_tasker_hidden(ctx) -> set:
    """Скрытые для Tasker плееры (RAW-ключ tasker_hidden, JSON-список id);
    sim/standalone — атрибут ctx._tasker_hidden_raw (список)."""
    raw: Any = None
    provider = getattr(ctx, "provider", None)
    if provider is not None:
        try:
            raw = ctx.mass.config.get_raw_provider_config_value(
                provider.instance_id, TASKER_HIDDEN_KEY
            )
        except Exception:  # noqa: BLE001 — конфиг недоступен
            raw = None
    if raw is None:
        raw = getattr(ctx, "_tasker_hidden_raw", None)
    try:
        data = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except Exception:  # noqa: BLE001 — битый json
        data = []
    return {str(x) for x in (data if isinstance(data, (list, tuple)) else [])}


def _save_tasker_hidden(ctx, pids: set) -> None:
    """Персист tasker_hidden (паттерн _save_tasker_settings)."""
    payload = json.dumps(sorted(pids), ensure_ascii=False)
    provider = getattr(ctx, "provider", None)
    setter = getattr(provider, "_update_config_value", None)
    if callable(setter):
        try:
            setter(TASKER_HIDDEN_KEY, payload, immediate=True)
            LOGGER.info("tasker: скрытые плееры сохранены: %s", sorted(pids))
            return
        except Exception as exc:  # noqa: BLE001 — падаем в sim-режим
            LOGGER.warning("tasker: сохранение скрытых не удалось: %s", exc)
    try:
        ctx._tasker_hidden_raw = sorted(pids)
    except Exception:  # noqa: BLE001
        pass


MA_HIDDEN_KEY = "ma_hidden"  # RAW-ключ: JSON-список player_id, скрытых из списка настроек MA


def _load_ma_hidden(ctx) -> set:
    """Скрытые из списка настроек MA плееры (RAW-ключ ma_hidden, JSON-список
    id); sim/standalone — атрибут ctx._ma_hidden_raw (список)."""
    raw: Any = None
    provider = getattr(ctx, "provider", None)
    if provider is not None:
        try:
            raw = ctx.mass.config.get_raw_provider_config_value(
                provider.instance_id, MA_HIDDEN_KEY
            )
        except Exception:  # noqa: BLE001 — конфиг недоступен
            raw = None
    if raw is None:
        raw = getattr(ctx, "_ma_hidden_raw", None)
    try:
        data = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except Exception:  # noqa: BLE001 — битый json
        data = []
    return {str(x) for x in (data if isinstance(data, (list, tuple)) else [])}


def _save_ma_hidden(ctx, pids: set) -> None:
    """Персист ma_hidden (паттерн _save_tasker_hidden)."""
    payload = json.dumps(sorted(pids), ensure_ascii=False)
    provider = getattr(ctx, "provider", None)
    setter = getattr(provider, "_update_config_value", None)
    if callable(setter):
        try:
            setter(MA_HIDDEN_KEY, payload, immediate=True)
            LOGGER.info("ma: скрытые плееры сохранены: %s", sorted(pids))
            return
        except Exception as exc:  # noqa: BLE001 — падаем в sim-режим
            LOGGER.warning("ma: сохранение скрытых не удалось: %s", exc)
    try:
        ctx._ma_hidden_raw = sorted(pids)
    except Exception:  # noqa: BLE001
        pass


async def _http_post_json(url: str, payload: str, timeout: float = 5.0) -> None:
    """POST {"pleer":…, "room":…} на Tasker-устройство (HTTP Request таск)."""
    async with aiohttp.ClientSession() as session:
        async with session.post(
            url, data=payload.encode("utf-8"),
            headers={"Content-Type": "application/json"},
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            await resp.read()


async def _tasker_notify(ctx, player_name: str, room_name: str,
                         reason: str = "", delay: float | None = None) -> None:
    """Пинг Tasker на обновление виджетов после действия. В теле — ПОЛНЫЙ
    refresh-JSON (тот же формат, что get_refresh_json: PLAYERS_PLAY/STOP,
    PLAYLIST, NOWPLAYING, CURRENT*), + pleer/room для совместимости старых
    тасков; выключен/недоступен — молча. Отправка журналируется в действия
    (источник tasker_out)."""
    cfg = _tasker_settings(ctx)
    if str(cfg["tasker_refresh"]).strip().lower() != "true":
        return
    ip = str(cfg["tasker_ip"]).strip()
    port = str(cfg["tasker_port"]).strip()
    ref = room_name or player_name
    if delay is None:
        delay = _tasker_delay_s(ctx)
    data: dict = {}
    body = ""
    # сериализация + задержка: MA применяет команду асинхронно — refresh-JSON
    # собираем ПОСЛЕ применения (кейс 27.12: пинг уносил ещё не применившееся
    # состояние), быстрые действия подряд не меняют порядок пингов
    async with _tasker_ping_lock():
        if delay > 0:
            await asyncio.sleep(delay)
        data = await _tasker_refresh_data(ctx, {"player": ref, "value": "10"})
        data["pleer"] = player_name or str(data.get("CURRENTPLAYER") or "")
        data["room"] = room_name or str(data.get("CURRENTROOM") or "")
        body = json.dumps(data, ensure_ascii=False)
    url = f"http://{ip}:{port}/"
    why = f" ({reason})" if reason else ""
    ips: list[str] = []
    learned = _TASKER_LAST_IP.strip()
    if learned:
        ips.append(learned)
    if ip and ip not in ips:
        ips.append(ip)
    if not ips:
        return
    last_exc: Exception | None = None
    for try_ip in ips:
        url = f"http://{try_ip}:{port}/"
        try:
            await _http_post_json(url, body)
            LOGGER.info("tasker: refresh ping → %s (%s | %s)", url,
                        data.get("CURRENTPLAYER"), data.get("PLAYLIST"))
            mark = " [learned]" if try_ip == learned and ip and try_ip != ip else ""
            requests_log.log_event(
                "tasker_out",
                f"→ refresh ping {try_ip}:{port}{why}{mark}",
                f"{data.get('CURRENTPLAYER')} | {str(data.get('PLAYLIST'))[:100]}",
            )
            return
        except Exception as exc:  # noqa: BLE001 — следующий кандидат
            last_exc = exc
            LOGGER.warning("tasker: refresh ping %s не удался: %s", try_ip, exc)
    requests_log.log_event(
        "tasker_out",
        f"→ refresh ping не удался ({'; '.join(ips)}){why}: {last_exc}",
        "",
    )


async def _tasker_ping_after_grouping(ctx, player_id: str) -> None:
    """Полный refresh-пинг после подключения плеера к группе (вызывается из
    ma_api.music_on ленивым импортом: phrases импортирует ma_api)."""
    try:
        # группировка устаканивается дольше (set_members + transfer) — пауза 3с
        await _tasker_notify(ctx, player_id, "", reason="после группировки",
                             delay=3.0)
    except Exception as exc:  # noqa: BLE001 — виджеты не критичны
        LOGGER.debug("tasker ping (grouping) failed: %s", exc)


async def _tasker_notify_for_params(ctx, params: dict) -> None:
    """Колбэк после действия из /cmd: резолв плеера/комнаты по player=/room=;
    stop_all уведомляет с пустыми именами (как ActionsAsync в java)."""
    action = str(params.get("action") or "").strip().lower()
    if action not in TASKER_NOTIFY_ACTIONS:
        return
    if action == "stop_all":
        await _tasker_notify(ctx, "", "")
        return
    ref = str(params.get("player") or params.get("room") or "").strip()
    pid = _player_ref(ctx, ref) if ref else None
    if not pid:
        rooms = dict(ctx.rooms)
        pid = rooms.get(ref) if ref in rooms else None
    player_name, room_name = "", ""
    if pid:
        try:
            p = next((x for x in ctx.mass.players.all_players()
                      if x.player_id == pid), None)
            if p is not None:
                player_name = p.name
        except Exception:  # noqa: BLE001 — список плееров недоступен
            player_name = ""
        for room, room_pid in dict(ctx.rooms).items():
            if room_pid == pid:
                room_name = room
                break
    else:  # плеер не резолвится (бут MA и т.п.) — уходим именами из запроса
        player_name = str(params.get("player") or "")
        room_name = "" if params.get("player") else str(params.get("room") or "")
    await _tasker_notify(ctx, player_name, room_name, reason=f"после {action}")


def _tasker_page_inner(cfg: dict[str, str]) -> str:
    """Контент /tasker: форма настроек (SettingsTasker) + краткая инструкция."""
    refresh = str(cfg.get("tasker_refresh", "true")).strip().lower() == "true"
    add_name = str(cfg.get("tasker_add_player_name", "false")).strip().lower() == "true"
    ip = html_mod.escape(str(cfg.get("tasker_ip") or ""))
    port = html_mod.escape(str(cfg.get("tasker_port") or ""))

    def _sel(on: bool) -> str:
        return (
            "<option value=\"true\"%s>вкл</option>"
            "<option value=\"false\"%s>выкл</option></select>"
            % (" selected" if on else "", "" if on else " selected")
        )

    form = (
        "<form method='POST' action='/tasker_save'>"
        "<fieldset><legend><b>Отправлять запрос в Tasker для обновления "
        "виджетов после каждого действия</b></legend>"
        f"<select name='tasker_refresh'>{_sel(refresh)}</select> "
        "<span style='font-size:0.8em;color:gray'>tasker_refresh</span>"
        "</fieldset><br>"
        "<fieldset><legend><b>Добавлять имя плеера к комнате "
        "(Гостиная - HomePod)</b></legend>"
        f"<select name='tasker_add_player_name'>{_sel(add_name)}</select> "
        "<span style='font-size:0.8em;color:gray'>tasker_add_player_name</span>"
        "</fieldset><br>"
        "<fieldset><legend><b>Tasker (IP:Port)</b></legend>"
        "IP устройства где установлен Tasker: "
        f"<input name='tasker_ip' value='{ip}' size='16'> "
        "Port в настройках Tasker: "
        f"<input name='tasker_port' value='{port}' size='6'>"
        f" Задержка перед сбором JSON, сек: "
        f"<input name='tasker_delay' value='{html_mod.escape(str(cfg.get('tasker_delay') or '1.5'))}' size='4'>"
        "</fieldset><br>"
        "<fieldset><legend><b>PLAYLIST: строк вверх/вниз от играющего</b></legend>"
        f"<input name='tasker_playlist_lines' "
        f"value='{html_mod.escape(str(cfg.get('tasker_playlist_lines') or '3'))}' size='4'> "
        "<span style='font-size:0.8em;color:gray'>tasker_playlist_lines (дефолт 3: "
        "3 выше + играющий + 3 ниже)</span>"
        "</fieldset><br>"
        "<fieldset><legend><b>PLAYLIST: обрезать названия позиций до символов</b></legend>"
        f"<input name='tasker_playlist_crop' "
        f"value='{html_mod.escape(str(cfg.get('tasker_playlist_crop') or '50'))}' size='4'> "
        "<span style='font-size:0.8em;color:gray'>tasker_playlist_crop (дефолт 50 "
        "символов на позицию)</span>"
        "</fieldset><br>"
        "<fieldset><legend><b>get_playlist: строк вверх/вниз от играющего</b></legend>"
        f"<input name='tasker_getplaylist_lines' "
        f"value='{html_mod.escape(str(cfg.get('tasker_getplaylist_lines') or '10'))}' size='4'> "
        "<span style='font-size:0.8em;color:gray'>tasker_getplaylist_lines (дефолт 10: "
        "10 выше + играющий + 10 ниже; отдельное правило окна для явного "
        "запроса плейлиста)</span>"
        "<button type='submit' class='btn'>Сохранить все</button>"
        "</form>"
    )
    help_block = (
        "<fieldset><legend><b>Настройка Tasker</b></legend>"
        "<p>1. Импортируй проект виджетов <code>tasker/</code> (репозиторий "
        "LMS-моста / taskernet) в Tasker на телефоне.</p>"
        "<p>2. Глобальная переменная <code>%SERVER</code> = "
        "<code>http://&lt;ip этого сервера&gt;:8888</code>: избранное виджета "
        "читает <code>%SERVER/jsonrpc.js</code> (совместимый с LMS ответ "
        "<code>result.loop_loop[].name</code>), кнопки шлют "
        "<code>%SERVER/cmd?action=…</code> (toggle_music, volume_up, next, "
        "get_playlist…), выбор пункта избранного — "
        "<code>channel&amp;value=&lt;индекс&gt;</code>.</p>"
        "<p>3. Обновление виджетов: таск Refresh шлёт "
        "<code>/cmd?action=get_refresh_json&amp;player=%WIDGET&amp;value=N</code> "
        "и парсит <code>%http_data</code> (PLAYERS_PLAY/STOP, MODES, SEPARATES, "
        "PLAYLIST, NOWPLAYING…). Мост также сам пингует Tasker (POST "
        "<code>{\"pleer\":…, \"room\":…}</code>) после каждого действия — "
        "тумблер выше; на <code>IP:Port</code> прилетает HTTP Request → "
        "запусти таск Refresh.</p>"
        f"<p>4. {_ROOT_BADGE} Функции рут-колонок: локальные фразы станций "
        "(«дальше/назад», «спотифай…», «избранное…», «переключи сюда»), "
        "BT-пульты — работают только на рутированных Станциях с "
        "commandslistener.</p>"
        "<p>5. Голосовой поиск — через навык Алисы «раз два» "
        "(<a href='/razdva'>страница навыка</a>, рут не нужен); ответ "
        "«Что играет» озвучивается голосом настоящей Алисы.</p>"
        "<p>6. В УДЯ добавь устройство из навыка <b>Lyrion Music Server</b> "
        "(«+» → Устройство → навыки) — появятся устройства «музыка» и "
        "кнопки-действия.</p>"
        "</fieldset>"
    )
    return form + "<br>" + help_block


def _tasker_playlist_text(ctx, params: dict) -> str:
    """get_playlist: текст плейлиста для виджета Tasker (порт forTaskerPlaylist):
    «N. Исполнитель — Трек», «>» у текущей позиции, запятые из названий
    убраны (в Tasker запятая = разделитель строк), окно value строк вокруг
    текущей (по умолчанию 10), «empty»/«no player» если ничего."""
    ref = str(params.get("player") or params.get("room") or "").strip()
    pid = _player_ref(ctx, ref) if ref else None
    if not pid and ref:
        pid = ctx.resolve_player_id(ref) if ref in ctx.rooms else None
    if not pid:
        return "no player"
    try:
        queue = ctx.mass.player_queues.get_active_queue(pid)  # СИНХРОННЫЙ (MA)
    except Exception:  # noqa: BLE001
        queue = None
    if queue is None:
        return "no player"
    # wire-модель PlayerQueue несёт только items-счётчик; список треков —
    # в серверном состоянии контроллера (_queue_data[queue_id].items)
    items: list = []
    qid = getattr(queue, "queue_id", None)
    qdata = getattr(ctx.mass.player_queues, "_queue_data", None)
    if qid is not None and qdata is not None and hasattr(qdata, "get"):
        q = qdata.get(qid)
        items = list(getattr(q, "items", None) or [])
    if not items:
        # sim/фейк: items лежат прямо на queue-объекте
        fake_items = getattr(queue, "items", None)
        if fake_items and not isinstance(fake_items, int):
            items = list(fake_items)
    if not items:
        return "empty"
    cur = getattr(queue, "current_item", None)
    cur_uri = getattr(cur, "uri", None)
    crop = _tasker_playlist_crop(ctx)
    rows = []
    cur_i = -1
    for i, it in enumerate(items):
        title = str(getattr(it, "name", "") or "").replace(",", " ")
        if len(title) > crop:
            title = title[:crop]  # Tasker (28.12): обрезка длинных названий
        rows.append(f"{i + 1}. {title}")
        if (cur is not None and it is cur) or (
            cur_uri and getattr(it, "uri", None) == cur_uri
        ):
            cur_i = i
    if 0 <= cur_i < len(rows):
        rows[cur_i] = ">" + rows[cur_i]
    # v1.0.6 (28.12): симметричное окно вокруг играющего — N строк вверх +
    # играющий + N строк вниз (порт Utils.linesFromList sa_client); у краёв
    # плейлиста окно сдвигается, чтобы оставаться полным (total = 2N+1).
    # value в запросе перекрывает настройку (число строк вверх/вниз).
    try:
        updown = max(0, min(50, int(str(params.get("value") or "").strip())))
    except (TypeError, ValueError):
        updown = _tasker_playlist_lines(ctx)
    start = max(0, cur_i - updown)
    end = min(len(rows), start + updown * 2 + 1)
    delta = updown * 2 + 1 - (end - start)
    start = max(0, start - delta)
    rows = rows[start:end]
    return ", ".join(rows)  # ", " — заменяется в Tasker на %BREAK (перевод строки)


def _mode_str(player) -> str:
    st = getattr(getattr(player, "playback_state", None), "value",
                 getattr(player, "playback_state", None))
    return {"playing": "play", "paused": "pause"}.get(str(st), "stop")


def _current_track_title(ctx, pid: str) -> str:
    """«Исполнитель — Трек» текущего элемента очереди (для NOWPLAYING)."""
    try:
        queue = ctx.mass.player_queues.get_active_queue(pid)  # СИНХРОННЫЙ (MA)
    except Exception:  # noqa: BLE001
        return ""
    it = getattr(queue, "current_item", None) if queue else None
    if it is None:
        return ""
    name = str(getattr(it, "name", "") or "")
    artist = str(getattr(it, "artist", "") or "")
    return f"{name} — {artist}" if artist else name


def _is_group_player(p) -> bool:
    """Группа MA: лидер с непустым group_members или авто-имя groupNNNN.
    В Tasker-виджеты отдаем только названия плееров (кейс владельца 27.12)."""
    if list(getattr(p, "group_members", None) or []):
        return True
    return bool(re.match(r"^group\d+$", str(getattr(p, "name", "") or ""), re.IGNORECASE))


async def _tasker_refresh_data(ctx, params: dict) -> dict:
    """get_refresh_json — JSON-состояние для виджетов Tasker
    (порт forTaskerWidgetsRefreshJson/forTaskerWidgetsIcons)."""
    ref = str(params.get("player") or params.get("room") or "").strip()
    rooms = dict(ctx.rooms)
    players = _all_players(ctx)
    hidden = _load_tasker_hidden(ctx)
    if hidden:  # Скрыть/Показать на Настройках: скрытый плеер не попадает в
        players = [p for p in players if p.player_id not in hidden]  # refresh
    # v1.0.6: группы MA — не для Tasker-виджетов (кейс 27.12: в PLAYERS_PLAY
    # светилось «group5052»): лидеры с group_members и авто-имена groupNNNN.
    players = [p for p in players if not _is_group_player(p)]
    # 28.12: PLAYERS_PLAY/STOP обрезаются до tasker_playlist_crop (50 по умолчанию)
    crop = _tasker_playlist_crop(ctx)
    by_id = {p.player_id: p for p in players}
    add_pname = (_tasker_settings(ctx).get("tasker_add_player_name", "false")
                 .strip().lower() == "true")

    covered = set(rooms.values())
    icons = [r for r in rooms.keys() if rooms[r] not in hidden]
    icons += [p.name for p in players
              if p.player_id not in covered and p.name not in set(icons)]
    names_l: list[str] = []
    modes_l: list[str] = []
    syncs_l: list[str] = []
    seps_l: list[str] = []
    for icon in icons:
        room_pid = rooms.get(icon)
        p = by_id.get(room_pid) if room_pid else None
        if p is None:
            p = next((x for x in players if x.name == icon), None)
        if p is None:
            names_l.append(icon)
            modes_l.append("null")
            syncs_l.append("false")
            seps_l.append("false")
            continue
        sync = bool(getattr(p, "synced_to", None))
        if not sync:
            # v1.0.6: «true» и для плееров, играющих в составе universal-группы
            # (не только sync-слейвы) — кейс владельца 27.12
            try:
                sync = ma_api.universal_group_playing_for(ctx.mass, p.player_id)
            except Exception:  # noqa: BLE001 — детект группы не ломает refresh
                pass
        if add_pname and icon in rooms and p is not None:
            names_l.append(f"{icon} - {p.name}")  # «Гостиная - HomePod»
        else:
            names_l.append(icon)  # ROOMSPLAYERS — имена иконок (комнаты + плееры)
        modes_l.append(_mode_str(p))
        syncs_l.append("true" if sync else "false")
        seps_l.append("false")

    # v1.0.6 (27.12): формат элементов PLAYERS_PLAY/STOP по владельцу;
    # строка обрезается до tasker_playlist_crop (50 по умолчанию);
    # tasker_add_player_name выкл → имя плеера не добавляем (только комната)
    def _player_entry(p) -> str:
        room = next((r for r, p2 in rooms.items() if p2 == p.player_id), "")
        vol = str(int(getattr(p, "volume_level", 0) or 0))
        title = str(_current_track_title(ctx, p.player_id) or "").strip()
        if add_pname:
            # «Комната - Плеер - Громкость - Что играет»
            return " - ".join((room or p.name, p.name, vol, title))[:crop]
        # «Комната - Громкость - Что играет» (имя плеера не добавляем)
        return " - ".join((room or p.name, vol, title))[:crop]

    playing = [_player_entry(p) for p in players if _mode_str(p) == "play"]
    stopped = [_player_entry(p) for p in players if _mode_str(p) != "play"]

    # выбранный плеер: player=/room= → иначе первая играющая → иначе первая
    # комната; явно выбранный скрытый плеер игнорируется (скрыт из Tasker)
    pid = _player_ref(ctx, ref) if ref else None
    if not pid and ref:
        pid = ctx.resolve_player_id(ref) if ref in rooms else None
    if pid in hidden:
        pid = None
    if not pid:
        playing_pids = [p.player_id for p in players if _mode_str(p) == "play"]
        pid = (playing_pids or [None])[0] or next(
            (rp for rp in rooms.values() if rp not in hidden), None)
    player = by_id.get(pid) if pid else None
    p_name = str(getattr(player, "name", "") or "") if player else (ref or "unknown")
    p_volume = str(int(getattr(player, "volume_level", 0) or 0)) if player else "0"
    p_mode = _mode_str(player) if player else "stop"
    p_room = next((r for r, p2 in rooms.items() if p2 == pid), ref or "")
    title = _current_track_title(ctx, pid) if pid else ""

    return {
        # PLAYLIST: симметричное окно из настройки tasker_playlist_lines
        "PLAYLIST": _tasker_playlist_text(ctx, {"player": p_name or ref}),
        "PLAYERS_PLAY": ",".join(playing) or "all players stop",
        "PLAYERS_STOP": ",".join(stopped) or "all players play",
        "ROOMSPLAYERS": ",".join(names_l),
        "MODES": ",".join(modes_l),
        "SYNCS": ",".join(syncs_l),
        "SEPARATES": ",".join(seps_l),
        "NOWPLAYING": title,
        "NOWPLAYINGTV": f"{p_name} - {p_volume} - {p_mode} - {title}",
        "CURRENTVOLUME": p_volume,
        "CURRENTPLAYER": p_name,
        "CURRENTROOM": p_room,
    }



