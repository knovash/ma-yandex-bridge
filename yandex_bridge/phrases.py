"""Приёмник фраз станций/Таскера: HTTP GET /cmd (замена java sa_client :8888).

Станция (bt.conf server=<ip-МА>:8888) шлёт /cmd?action=...&room=...&value=...
и ОЗВУЧИВАЕТ тело ответа (text/plain). Контракт совместим с HandlePathCmd.java:
- поиск/избранное: spotify_artist, spotify_track, spotify_album, spotify_playlist,
  favorite_name (MA-комната → player_id через ctx.resolve_player_id);
- команды плеера: ma_players, ma_state, ma_play_pause, ma_next, ma_prev, ma_volume,
  ma_vol_up, ma_vol_dn (порт MaCommands.java) и без префикса: play, pause, next,
  prev, volume, toggle_music, whats_playing/title, switch_room, switch_here;
- voice_say НЕ перенесён (этап 2: cookies+csrf+4 движка, см. план 2026-12-10).
redirect=<path> → 302 (как в java: Таскер открывает URL из ответа).
Запуск: из провайдера (__init__.py → PhraseServer(ctx, port)), MA в host-network,
поэтому порт слушается прямо на хосте .112.

GET / — страница статуса (как главная sa_client): «Логин в яндекс» (кнопка → /auth),
состояние WS к облаку, комнаты, плееры MA с ВЫПАДАЮЩИМ СПИСКОМ комнат УДЯ
(как PageGeneral.playerRooms sa_client): комната → player_id сохраняется POST /rooms
(provider.set_player_room: room_<player_id> + legacy CONF_ROOMS, рестарт не нужен).
Колонка «Действия» — опция вкл/выкл кнопок-действий УДЯ плеера (паритет createButtons
sa_client): POST /buttons → provider.set_player_buttons (buttons_<player_id>).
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
import logging
import uuid

import aiohttp
from aiohttp import web

try:
    from . import ma_api
    from . import ya_login
    from .config import (
        BUTTONS_ALL,
        BUTTONS_DEFAULT,
        BUTTONS_JAVA_KEYS,
        BUTTONS_UNSUPPORTED,
        CHANNEL_SOURCES,
        CONF_CLOUD_TOKEN,
        CONF_CLOUD_URL,
        CONF_YANDEX_UID,
        DEFAULT_CHANNEL_SOURCE,
        DEFAULT_CLOUD_URL,
        KNOWN_ROOMS,
        channel_source,
        cloud_http_url,
        invert_rooms,
    )
    from .ya_login import (
        cookie_names as _cookie_names,
        login_from_cookies as _login_from_cookies,
    )
except ImportError:  # standalone-загрузка модуля по файлу (тесты, scripts/local_run.py)
    import ma_api  # type: ignore[no-redef]
    import ya_login  # type: ignore[no-redef]
    from config import (  # type: ignore[no-redef]
        BUTTONS_ALL,
        BUTTONS_DEFAULT,
        BUTTONS_JAVA_KEYS,
        BUTTONS_UNSUPPORTED,
        CHANNEL_SOURCES,
        CONF_CLOUD_TOKEN,
        CONF_CLOUD_URL,
        CONF_YANDEX_UID,
        DEFAULT_CHANNEL_SOURCE,
        DEFAULT_CLOUD_URL,
        KNOWN_ROOMS,
        channel_source,
        cloud_http_url,
        invert_rooms,
    )
    from ya_login import (  # type: ignore[no-redef]
        cookie_names as _cookie_names,
        login_from_cookies as _login_from_cookies,
    )

LOGGER = logging.getLogger(__name__)

VOL_STEP = 10  # шаг ma_vol_up/ma_vol_dn
# поллинг /token после входа через Яндекс (как LocalAuthBase sa_client: 3с × 60 = 3 мин)
AUTH_POLL_INTERVAL_S = 3
AUTH_POLL_ATTEMPTS = 60
# УДЯ API: комнаты и устройства владельца (как sa_client Yandex.java)
YANDEX_IOT_INFO_URL = "https://api.iot.yandex.net/v1.0/user/info"

PAGE_TITLE = "Music Assistant Yandex Bridge"
# ряд закладок в шапке (как pageOuter java sa_client): General = статус-страница
PAGE_TABS = (
    ("/", "General"),
    ("/commands", "Свои команды"),
    ("/btremote", "BT remote"),
    ("/stations", "root Ястанции"),
    ("/tasker", "Tasker"),
    ("/settings_buttons", "Устройства-Действия"),
    ("/settings_voice", "Голосовые уведомления"),
    ("/ya_cookies", "cookies яндекс"),
    ("/requests", "Голосовые запросы"),
    ("/settings", "тесты"),
)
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
td:first-child{{font-weight:bold;color:#444;width:250px}}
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


def _cmd_row(phrase: str, action: str, what: str) -> str:
    """Строка таблицы «Свои команды»: фраза | action /cmd | описание."""
    return (
        f"<tr><td>{html_mod.escape(phrase)}</td>"
        f"<td><code>{html_mod.escape(action)}</code></td>"
        f"<td>{html_mod.escape(what)}</td></tr>"
    )


# плашка «заглушка» в начале страниц без логики
STUB_NOTE = (
    "<p><b>Страница-заглушка:</b> только оформление как в sa_client, "
    "логика будет добавлена отдельно.</p>"
)


def _toggle_stub(name: str, desc: str, on: bool) -> str:
    """Неактивный тумблер вкл/выкл как renderForm SettingsBase sa_client:
    fieldset с описанием, select (default из java-enum) и серым именем ключа."""
    sel_on = " selected" if on else ""
    sel_off = "" if on else " selected"
    return (
        "<fieldset style='opacity:0.5'>"
        f"<legend><b>{desc}</b></legend>"
        f"<select name={name} disabled>"
        f"<option value=\"true\"{sel_on}>вкл</option>"
        f"<option value=\"false\"{sel_off}>выкл</option></select> "
        f"<span style=\"font-size:0.8em;color:gray;\">{name}</span>"
        "</fieldset><br>"
    )


def _number_stub(name: str, desc: str, val: int) -> str:
    """Неактивное числовое поле как renderForm SettingsBase (ValueKey)."""
    return (
        "<fieldset style='opacity:0.5'>"
        f"<legend><b>{desc}</b></legend>"
        f"<input type=number value={val} disabled> "
        f"<span style=\"font-size:0.8em;color:gray;\">{name}</span>"
        "</fieldset><br>"
    )


def _string_stub(name: str, desc: str, val: str) -> str:
    """Неактивное строковое поле как renderForm SettingsBase (StringKey)."""
    return (
        "<fieldset style='opacity:0.5'>"
        f"<legend><b>{desc}</b></legend>"
        f"<input type=text value=\"{html_mod.escape(val)}\" disabled> "
        f"<span style=\"font-size:0.8em;color:gray;\">{name}</span>"
        "</fieldset><br>"
    )


def _toggle_field(name: str, on: bool, note: str = "") -> str:
    """Активный тумблер кнопки-действия (renderForm SettingsBase sa_client:
    legend = имя кнопки, select name=<java-ключ ToggleButton>, серый ключ)."""
    java_key = BUTTONS_JAVA_KEYS.get(name, name)
    sel_on = " selected" if on else ""
    sel_off = "" if on else " selected"
    return (
        "<fieldset>"
        f"<legend><b>{html_mod.escape(name)}</b>{note}</legend>"
        f"<select name=\"{html_mod.escape(java_key)}\">"
        f"<option value=\"true\"{sel_on}>вкл</option>"
        f"<option value=\"false\"{sel_off}>выкл</option></select> "
        f"<span style=\"font-size:0.8em;color:gray;\">{html_mod.escape(java_key)}</span>"
        "</fieldset><br>"
    )


class PhraseServer:
    """aiohttp-сервер /cmd внутри MA ( host-network → станции бьют напрямую)."""

    def __init__(self, ctx, port: int = 8888) -> None:
        """ctx — MassBridgeContext (rooms/mass), port — порт слушателя."""
        self.ctx = ctx
        self.port = int(port)
        self._runner: web.AppRunner | None = None
        self._auth_tasks: set[asyncio.Task] = set()
        # флоу «Войти по коду с телефона» (YandexQrLogin sa_client): куки —
        # в конфиг провайдера сразу (ya_login.CONF_YA_COOKIES через set_ya_cookies)
        self.ya_flow = ya_login.YaPhoneLogin(save_cookies=self._save_ya_cookies)

    async def start(self) -> bool:
        """Поднять HTTP-сервер. False = не удалось занять порт (не роняет провайдер)."""
        app = web.Application()
        app.router.add_get("/cmd", self._handle_cmd)
        app.router.add_get("/auth", self._handle_auth)
        app.router.add_post("/rooms", self._handle_room_set)
        app.router.add_post("/channels", self._handle_channel_set)
        app.router.add_post("/buttons", self._handle_player_buttons)
        app.router.add_post("/settings_buttons_save", self._handle_buttons_save)
        app.router.add_post("/ya_qr_start", self._handle_ya_qr_start)
        app.router.add_post("/ya_qr_code", self._handle_ya_qr_code)
        app.router.add_get("/", self._handle_root)
        app.router.add_get("/commands", self._handle_commands)
        app.router.add_get("/btremote", self._handle_btremote)
        app.router.add_get("/stations", self._handle_stations)
        app.router.add_get("/tasker", self._handle_tasker)
        app.router.add_get("/settings_buttons", self._handle_buttons)
        app.router.add_get("/settings_voice", self._handle_voice)
        app.router.add_get("/ya_cookies", self._handle_ya_cookies)
        app.router.add_get("/requests", self._handle_requests)
        app.router.add_get("/settings", self._handle_tests)
        self._runner = web.AppRunner(app)
        try:
            await self._runner.setup()
            site = web.TCPSite(self._runner, "0.0.0.0", self.port)
            await site.start()
        except OSError as exc:
            LOGGER.error("PhraseServer: не удалось занять :%s — %s", self.port, exc)
            await self.stop()
            return False
        LOGGER.info("PhraseServer: слушаю http://0.0.0.0:%s/cmd", self.port)
        return True

    async def stop(self) -> None:
        """Остановить HTTP-сервер (restарт провайдера / выгрузка MA)."""
        for task in list(self._auth_tasks):
            task.cancel()
        self._auth_tasks.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            LOGGER.info("PhraseServer остановлен")

    async def _handle_cmd(self, request: web.Request) -> web.Response:
        """GET /cmd: параметр redirect → 302, иначе тело ответа = текст озвучки."""
        params = dict(request.query)
        redirect = (params.get("redirect") or "").strip()
        try:
            text = await handle_phrase(self.ctx, params)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("phrase /cmd failed")
            text = f"ERROR phrase handler: {exc}"
        LOGGER.info("/cmd %s → %s", request.query_string, text.splitlines()[0][:120])
        if redirect.startswith("/"):
            return web.Response(status=302, headers={"Location": redirect})
        return web.Response(text=text, content_type="text/plain")

    async def _handle_root(self, request: web.Request) -> web.Response:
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
                    f"<small>(<a href='/auth'>перелогиниться</a>)</small>"
                )
            else:
                yandex_cell = (
                    "<span style='color:red'>токен не отвечает</span> "
                    "<a class=btn href='/auth'>Логин в яндекс</a>"
                )
            # комнаты УДЯ для вариантов выпадающих списков (как sa_client /user/info)
            yandex_rooms = await self._yandex_iot_info(token)
        else:
            yandex_cell = "<a class=btn href='/auth'>Логин в яндекс</a>"
            yandex_rooms = []

        connected = bool(getattr(getattr(provider, "_connector", None), "connected", False))
        cloud_cell = (
            "<span style='color:green'>connected</span>"
            if connected
            else "<span style='color:red'>отключен</span>"
        )
        # комнаты аккаунта УДЯ (пул для выпадающих списков); API не ответил —
        # комнаты, у которых уже есть привязки
        rooms_cell = html_mod.escape(
            ", ".join(yandex_rooms) or ", ".join(self.ctx.rooms) or "нет"
        )
        page = _page_shell(
            "/",
            "General — статус моста",
            f"""<table>
<tr><td><b>Yandex</b></td><td>{yandex_cell}</td></tr>
<tr><td><b>Облако (WS sa_server)</b></td><td>{cloud_cell}</td></tr>
<tr><td><b>Комнаты УДЯ</b></td><td>{rooms_cell}</td></tr>
<tr><td><b>Каналы</b></td><td>{self._channels_html()}</td></tr>
<tr><td><b>Плееры MA</b></td><td>{self._players_html(yandex_rooms)}</td></tr>
</table>""",
        )
        return web.Response(text=page, content_type="text/html")

    async def _handle_commands(self, request: web.Request) -> web.Response:
        """GET /commands — справочник «Свои команды Алисы» (фича localcommands
        рутованных станций: фраза перехватывается на колонке → GET /cmd).
        Пока только справка, без настроек."""
        rows = "".join(
            _cmd_row(phrase, action, what)
            for phrase, action, what in (
                ("«музыка»", "toggle_music", "включить/выключить музыку комнаты (тумблер)"),
                ("«включи музыку»", "play", "играть на плеере комнаты"),
                ("«пауза»", "pause", "пауза плеера комнаты"),
                ("«дальше»", "next", "следующий трек плейлиста"),
                ("«назад»", "prev", "предыдущий трек"),
                ("«громкость сорок»", "volume", "громкость комнаты (value 0–100)"),
                ("«что играет»", "whats_playing_text", "голосовой ответ, что играет в комнате"),
                ("«переключи сюда»", "switch_here", "перенести играющую музыку в комнату колонки"),
                (
                    "«переключи музыку в/на X»",
                    "switch_room",
                    "перенести музыку в комнату X (комната УДЯ или имя плеера, нечётко)",
                ),
                ("«спотифай X»", "spotify_artist", "включить исполнителя X на плеере комнаты"),
                (
                    "«спотифай X альбом/трек/плейлист Y»",
                    "spotify_album / spotify_track / spotify_playlist",
                    "поиск и включение альбома/трека/плейлиста",
                ),
                ("«избранное X»", "favorite_name", "закладка Избранного MA по названию (нечётко)"),
            )
        )
        inner = (
            "<fieldset><legend><b>Свои команды Алисы</b></legend>"
            "<p>Фразы распознаются на самой колонке (рут-станция перехватывает локальное "
            "распознавание) — срабатывают быстрее ответа облака и работают без подписок. "
            "Действуют на плеер комнаты, в которой стоит колонка (как в УДЯ), ответ "
            "озвучивается станцией.</p>"
            "<table border=1 cellpadding=4 cellspacing=0 style=\"width:100%\">"
            "<tr><th>Фраза (сказать Алисе)</th><th>action /cmd</th><th>Что делает</th></tr>"
            f"{rows}</table></fieldset>"
        )
        return web.Response(
            text=_page_shell("/commands", "Свои команды Алисы", inner),
            content_type="text/html",
        )

    async def _handle_btremote(self, request: web.Request) -> web.Response:
        """GET /btremote — раскладка кнопок BT-пультов рутованных станций
        (как renderBtSettings sa_client). Пока только справка, без настроек."""
        rows = "".join(
            f"<tr><td><b>{html_mod.escape(btn)}</b></td>"
            f"<td>{html_mod.escape(cmd)}</td></tr>"
            for btn, cmd in BT_REMOTE_KEYS
        )
        inner = (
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
            "</fieldset>"
        )
        return web.Response(
            text=_page_shell("/btremote", "BT remote", inner),
            content_type="text/html",
        )

    async def _handle_stations(self, request: web.Request) -> web.Response:
        """GET /stations — «root Ястанции», заглушка в оформлении PageStations
        sa_client (список станций, скан сети, SSH-доступ). Логики пока нет:
        все кнопки/поля disabled, таблица пустая."""
        disabled = " disabled"
        inner = (
            "<p><b>Страница-заглушка:</b> только оформление как в sa_client, "
            "логика будет добавлена отдельно.</p>"
            "<fieldset><legend><b>Рутованные станции</b></legend>"
            "<p>Привязка станций к серверу: commandslistener шлёт локальные фразы "
            "на веб этого моста, squeezelite станции подключается к плееру. Кнопка "
            "<b>«Обновить»</b> обновит статус всех станций и, если IP сервера сменился, "
            "перепропишет адреса и перезапустит сервисы. Ничего автоматического "
            "не происходит.</p>"
            "<table border=1 cellpadding=4 cellspacing=0 style=\"width:100%\">"
            "<tr><th>Станция</th><th>Адрес</th><th>Комната</th><th>Плеер (пульт)</th>"
            "<th>squeezelite</th><th>AirPlay</th><th>лок.команды</th><th>пульт</th><th></th></tr>"
            "<tr><td colspan=9>станции не заданы — заглушка, логика будет позже</td></tr>"
            "</table><br>"
            f"<button type=button{disabled}>Обновить</button>"
            "</fieldset>"
            "<fieldset><legend><b>Поиск и добавление станций</b></legend>"
            f"<button type=button{disabled}>Найти станции с рутом в сети</button> "
            "<small>Скан подсети: :2222 открыт = рут (ssh), :5555 = adb; "
            "остальные живые хосты — по MAC.</small><br><br>"
            "Добавить вручную (скан не видит — другая подсеть): "
            f"<input type=text size=16 placeholder='192.168.1.115'{disabled}> "
            f"<button type=button{disabled}>Добавить</button>"
            "<h3>Доступ</h3>"
            "SSH-пароль root станций: "
            f"<input type=text size=20{disabled}> "
            "<small>(хранится в конфиге провайдера)</small> "
            f"<button type=button{disabled}>Сохранить</button>"
            "<p><b>Нет рута на станции?</b> Комплект для самостоятельной установки "
            "с ноутбука (Linux): "
            "<a href='https://raw.githubusercontent.com/knovash/lyrion-yandex-bridge/main/alice-root-wizard.zip'>"
            "Скачать скрипты получения рут (zip)</a> — распакуйте и действуйте по "
            "<a href='https://raw.githubusercontent.com/knovash/lyrion-yandex-bridge/main/alice-root-wizard/manual.txt'>"
            "manual.txt</a>.</p>"
            "</fieldset>"
        )
        return web.Response(
            text=_page_shell("/stations", "root Ястанции", inner),
            content_type="text/html",
        )

    async def _handle_tasker(self, request: web.Request) -> web.Response:
        """GET /tasker — «Tasker», заглушка в оформлении SettingsTasker sa_client
        (переключатели обновления виджетов, IP:Port Tasker). Логики пока нет."""
        disabled = " disabled"
        inner = (
            "<p><b>Страница-заглушка:</b> только оформление как в sa_client, "
            "логика будет добавлена отдельно.</p>"
            "<fieldset style='opacity:0.5'><legend><b>Отправлять запрос в Tasker "
            "для обновления виджетов после каждого действия</b></legend>"
            f"<select name=TASKER_TOGGLE_REFRESH{disabled}>"
            "<option value=\"true\" selected>вкл</option>"
            "<option value=\"false\">выкл</option></select> "
            "<span style=\"font-size:0.8em;color:gray;\">TASKER_TOGGLE_REFRESH</span>"
            "</fieldset><br>"
            "<fieldset style='opacity:0.5'><legend><b>Добавлять имя плеера к комнате "
            "(Гостиная - HomePod)</b></legend>"
            f"<select name=TASKER_ADD_PLAYER_NAME{disabled}>"
            "<option value=\"true\">вкл</option>"
            "<option value=\"false\" selected>выкл</option></select> "
            "<span style=\"font-size:0.8em;color:gray;\">TASKER_ADD_PLAYER_NAME</span>"
            "</fieldset><br>"
            "<fieldset><legend><b>Tasker (IP:Port)</b></legend>"
            "ещё не сообщал (ожидание первого обновления виджетов)"
            "<br><span style=\"font-size:0.8em;color:gray;\">Tasker сам присылает адрес "
            "через action=tasker_ip при каждом запросе рефреша виджетов</span>"
            "</fieldset><br>"
            f"<button type=button{disabled}>Сохранить все</button>"
        )
        return web.Response(
            text=_page_shell("/tasker", "Tasker", inner),
            content_type="text/html",
        )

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
        SettingsButtons sa_client: 12 тумблеров ToggleButton (первые 10 как в
        java-enum + «Тише»/«Громче» ma_client) → POST /settings_buttons_save
        (персист CONF_BUTTONS).

        Кнопки создаются в УДЯ только в комнатах, где у плеера включены
        «Действия» (General → колонка «Действия»).
        """
        enabled = set(self._buttons_enabled_state())
        fields = []
        for name in BUTTONS_ALL:
            mark = ""
            if name in BUTTONS_UNSUPPORTED:
                mark = " <small style='color:#888'>(пока без исполнения: нет голосового канала / LMS-пульта)</small>"
            fields.append(_toggle_field(name, name in enabled, mark))
        inner = (
            "<fieldset><legend><b>Как это работает</b></legend>"
            "<p>Для каждой комнаты с включённой опцией <b>«Действия»</b> "
            "(страница <a href='/'>General</a>, колонка «Действия» таблицы "
            "плееров) создаются УДЯ-устройства с именами включённых тумблеров "
            "(«Переключи сюда», «Дальше», …). Устройство появляется в "
            "приложении Яндекса после <b>«Обновить список устройств»</b>; "
            "«Включи Дальше в Спальне» / нажатие кнопки в УДЯ исполняет "
            "действие на плеере комнаты.</p></fieldset>"
            "<form method='POST' action='/settings_buttons_save'>"
            + "".join(fields)
            + "<button type='submit' class='btn'>Сохранить все</button>"
            "</form>"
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

    async def _handle_voice(self, request: web.Request) -> web.Response:
        """GET /settings_voice — «Голосовые уведомления», заглушка в оформлении
        SettingsVoice sa_client: 2 тумблера + 2 числовых поля, все disabled."""
        inner = (
            STUB_NOTE
            + _toggle_stub(
                "VOICE_TOGGLE_VOICE_TO_LMS", "уведомления через плеер в LMS", False
            )
            + _toggle_stub(
                "VOICE_TOGGLE_LMS_SAY_CHANNEL_NAME",
                "Говорить включаю канал &lt;название канала&gt;",
                False,
            )
            + _number_stub(
                "VOICE_VALUE_DELAY_AFTER_NOTIFICATION",
                "Добавлять задержку после голосового уведомления, 2000 мс",
                2000,
            )
            + _number_stub(
                "VOICE_VALUE_WAIT_FOR_NOTIFICATION_COMPLITED",
                "Ожидание завершения голосовых уведомлений, 15 c",
                15,
            )
            + "<button type=button disabled>Сохранить все</button>"
        )
        return web.Response(
            text=_page_shell("/settings_voice", "Голосовые уведомления", inner),
            content_type="text/html",
        )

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

    async def _handle_ya_cookies(self, request: web.Request) -> web.Response:
        """GET /ya_cookies — «cookies яндекс» (PageYaCookies sa_client): статус
        кук + ЖИВОЙ «Войти по коду с телефона» (ya_login.YaPhoneLogin).
        Ручная вставка кук — пока заглушка (textarea disabled)."""
        provider = getattr(self.ctx, "provider", None)
        getter = getattr(provider, "ya_cookies_raw", None)
        raw = str(getter() or "").strip() if callable(getter) else ""
        set_now = bool(raw) and raw != "---"
        status = (
            f"<b>Cookies заданы</b> ({html_mod.escape(_cookie_names(raw))}) — "
            "озвучка будет голосом настоящей Алисы"
            if set_now
            else "<b>Cookies не заданы</b> — озвучка идёт локальным синтезатором Piper"
        )
        prefill = html_mod.escape(_login_from_cookies(raw))
        inner = (
            "<fieldset><legend><b>Ключ из cookie Яндекса</b></legend>"
            f"<p>{status}</p>"
            "<textarea name=ya_cookies rows=8 cols=90 disabled "
            "placeholder='Вставьте как угодно: всю таблицу из F12 → Application → "
            "Cookies, заголовок Cookie из Network или просто пары имя=значение — "
            "нужные куки извлекутся автоматически'></textarea><br>"
            "<button type=button disabled>Сохранить</button> "
            "<small>(вставка кук — заглушка; куки получаются «кодом с телефона» "
            "ниже, поле показывает только статус)</small>"
            "</fieldset>"
            "<fieldset><legend><b>Войти по коду с телефона (без копирования кук)</b></legend>"
            f"<p>{html_mod.escape(self.ya_flow.status_for_page())}</p>"
            "<form method=post action=/ya_qr_start>"
            f"Логин Яндекса: <input name=ya_qr_login value='{prefill}' size=18> "
            "<button type=submit>Отправить запрос на телефон</button>"
            "</form>"
            "<form method=post action=/ya_qr_code>"
            "Код с телефона: <input name=ya_qr_code size=14 "
            "placeholder='например 477515' autocomplete=off> "
            "<button type=submit>Войти</button>"
            "</form>"
            "<p><small>На телефон придёт уведомление <b>Yandex ID</b> (приложение "
            "Яндекса) с кодом подтверждения — введите его здесь. Код живёт "
            "несколько минут: если истёк — запросите заново. Пароль не нужен. "
            "Это альтернатива ручной вставке кук выше.</small></p>"
            "</fieldset>"
            "<fieldset><legend><b>Для чего это нужно</b></legend>"
            "<p>Cookies аккаунта Яндекса позволяют клиенту говорить <b>голосом настоящей "
            "Алисы</b>: текст отправляется в облачный сценарий УДЯ (yandex.ru/iot), и колонка "
            "синтезирует его своим движком. Без cookies — автоматический фолбэк "
            "на локальный синтезатор Piper.</p></fieldset>"
            "<fieldset><legend><b>Как получить ключ</b></legend>"
            "<p>Нажмите «Отправить запрос на телефон», введите логин Яндекса — на "
            "телефон придёт код из приложения Yandex ID. Введите код здесь — куки "
            "(Session_id, sessionid2, yandex_login, yandexuid, i, yp, sessar, L, "
            "yuidss, ymex) будут сохранены автоматически.</p>"
            "<p><small>Запасной вариант — вставить куки вручную (позже): F12 → "
            "Application → Cookies → yandex.ru → Ctrl+A → Ctrl+C. Только "
            "Session_id+yandexuid недостаточно — Яндекс вернёт 403 на изменение "
            "сценариев.</small></p></fieldset>"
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
        """GET /requests — «Голосовые запросы», заглушка в оформлении PageRequests
        sa_client: журнал запросов «включи …» (пока пустой, mono-блок)."""
        inner = (
            STUB_NOTE
            + "<fieldset><legend><b>История запросов «включи …»</b></legend>"
            "<div style=\"font-family:monospace\">— пока пусто —</div></fieldset>"
        )
        return web.Response(
            text=_page_shell("/requests", "Голосовые запросы", inner),
            content_type="text/html",
        )

    async def _handle_tests(self, request: web.Request) -> web.Response:
        """GET /settings — «тесты», заглушка в оформлении Settings sa_client:
        тумблеры, числовое и строковые поля, все disabled (скрытые в java ключи
        Yandex-push не показываем — как на вебе sa_client)."""
        inner = (
            STUB_NOTE
            + _toggle_stub(
                "TOGGLE_WAKE",
                "Ожидание пробуждения колонки перед воспроизведением (вкл)",
                True,
            )
            + _toggle_stub(
                "TOGGLE_EXPIRED_ALWAYS",
                "Всегда будить плеер, считать время просроченным (откл)",
                False,
            )
            + _toggle_stub(
                "TOGGLE_SCHEDULER_SPOTIFY_REFRESH_TOKEN",
                "Периодически обновлять токен Spotify (вкл)",
                True,
            )
            + _toggle_stub(
                "TOGGLE_HLS_CHECK",
                "Проверять при синхронизации если ссылка на Apple HLS не "
                "синхронизировать (вкл если слушаете Apple радио) (не активно)",
                False,
            )
            + _number_stub(
                "VALUE_LOG_RESET_DAYS",
                "Обнулять логи клиента (data/log.txt и client-stdout.log) "
                "раз в N дней, 0 — не обнулять",
                5,
            )
            + _string_stub(
                "STRING_DEFAULT_CHANNEL",
                "Избранное по умолчанию для Включи музыку, если плейлист пуст",
                "1",
            )
            + _string_stub(
                "STRING_DEFAULT_LINK",
                "Ссылка по умолчанию для Включи музыку, если Избранного нет",
                "http://opml.radiotime.com/Tune.ashx?id=s291934&formats=aac,ogg,mp3,hls",
            )
            + "<button type=button disabled>Сохранить все</button>"
        )
        return web.Response(
            text=_page_shell("/settings", "тесты", inner),
            content_type="text/html",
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

    def _players_html(self, yandex_rooms: list[str]) -> str:
        """Плееры MA таблицей: имя | состояние | vol | Комната УДЯ (select+ok, как
        PageGeneral.playerRooms sa_client) | Действия (вкл/выкл — createButtons)
        | player_id. Пустой список комнат УДЯ (API не ответил) — варианты из
        KNOWN_ROOMS + уже привязанные."""
        mass = getattr(self.ctx, "mass", None)
        if mass is None:
            return "-"
        try:
            players = sorted(mass.players.all_players(), key=lambda p: p.name)
        except Exception:  # noqa: BLE001
            return "-"
        if not players:
            return "-"
        bindings = self._bindings_by_pid()
        buttons_by_pid = self._buttons_by_pid_state()
        rooms_list = list(yandex_rooms) or sorted(
            set(KNOWN_ROOMS) | {r for r in bindings.values() if r}
        )
        rows = []
        for p in players:
            if getattr(p, "is_web_player", False):
                continue  # браузерный web-плеер MA — не цель для фраз «комната …»
            cur = bindings.get(p.player_id, "")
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
            btn_sel_on = " selected" if btn_on else ""
            btn_sel_off = "" if btn_on else " selected"
            btn_opts = (
                f"<option value='true'{btn_sel_on}>вкл</option>"
                f"<option value='false'{btn_sel_off}>выкл</option>"
            )
            rows.append(
                f"<tr><td>{html_mod.escape(p.name)}</td>"
                f"<td>{html_mod.escape(_playback_str(p))}</td>"
                f"<td>{int(getattr(p, 'volume_level', 0) or 0)}</td>"
                f"<td><form method='POST' action='/rooms' style='display:inline'>"
                f"<input type='hidden' name='player_id' value='{html_mod.escape(p.player_id)}'>"
                f"<input type='hidden' name='back' value='/'>"
                f"<select name='room'>{''.join(opts)}</select> "
                f"<button type='submit' class='btn-s'>ok</button></form></td>"
                f"<td><form method='POST' action='/buttons' style='display:inline'>"
                f"<input type='hidden' name='player_id' value='{html_mod.escape(p.player_id)}'>"
                f"<input type='hidden' name='back' value='/'>"
                f"<select name='enabled'>{btn_opts}</select> "
                f"<button type='submit' class='btn-s'>ok</button></form></td>"
                f"<td><small style='color:#888'>{html_mod.escape(p.player_id)}</small></td></tr>"
            )
        return (
            "<table style='margin:0'><tr><th>плеер</th><th>состояние</th><th>vol</th>"
            f"<th>Комната УДЯ</th><th>Действия</th><th>player_id</th></tr>{''.join(rows)}</table>"
            "<p><small>Выбор комнаты = «музыка» в этой комнате отвечает на команды "
            "УДЯ. «Действия» вкл = в комнате создаются кнопки-действия УДЯ "
            "(<a href='/settings_buttons'>Устройства-Действия</a>). После сохранения "
            "обнови устройства в приложении Яндекса.</small></p>"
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

    async def _yandex_iot_info(self, token: str) -> list[str]:
        """Комнаты УДЯ из /user/info (Authorization: OAuth, как Yandex.java sa_client).

        Идут вариантами выпадающих списков «Комната УДЯ». Внимание: устройства
        скилла в /user/info НЕ входят (только first-party платформы) — индикатор
        «в УДЯ» по этому ответу построить нельзя. Любая ошибка/таймаут → []:
        страница деградирует на KNOWN_ROOMS.
        """
        if not token:
            return []
        try:
            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    YANDEX_IOT_INFO_URL,
                    headers={"Authorization": f"OAuth {token}"},
                ) as resp:
                    if resp.status != 200:
                        LOGGER.warning("iot user/info: HTTP %s — список комнат недоступен", resp.status)
                        return []
                    data = await resp.json()
            rooms = [str(r.get("name") or "").strip() for r in (data.get("rooms") or [])]
            rooms = [r for r in rooms if r]
            LOGGER.info("iot user/info: комнат %d", len(rooms))
            return rooms
        except Exception as exc:  # noqa: BLE001 — страница статуса переживает всё
            LOGGER.warning("iot user/info failed: %s — варианты комнат: KNOWN_ROOMS", exc)
            return []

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
    room = (params.get("room") or "").strip() or None
    value = params.get("value")
    if value is not None:
        value = str(value).replace("+", " ").strip()
    volume = params.get("volume")  # пока не используется (зарезервировано как в java)

    # поиск/избранное — MA-комната обязательна
    if action.startswith("spotify_") or action == "favorite_name":
        return await _search_play(ctx, action, room, value)

    # базовые команды плеера комнаты (порт CommandsWithPlayer)
    if action in (
        "toggle_music", "play", "pause", "next", "prev", "volume",
        "whats_playing", "whats_playing_text", "title",
        "switch_room", "switch_here",
    ):
        return await _room_command(ctx, action, room, value)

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
        return "ERROR voice_say не перенесён (этап 2, план 2026-12-10) — пока только на sa_client"
    return f"ERROR unknown action: {action}"


async def _search_play(ctx, action: str, room: str | None, value: str | None) -> str:
    """spotify_*/favorite_name: MA-комната → player_id → ma_api."""
    pid = ctx.resolve_player_id(room) if room else None
    if not pid:
        return f"ERROR: комната не найдена или плеер недоступен (room={room})\n{_players_text(ctx)}"
    query = (value or "").strip()
    if not query:
        return "ERROR пустое value"
    mass = ctx.mass
    if action == "spotify_artist":
        return await ma_api.artist_top_tracks_play(mass, pid, query)
    if action == "favorite_name":
        return await ma_api.favorite_name_play(mass, pid, query)
    media_type = {
        "spotify_track": ("track", "трек"),
        "spotify_album": ("album", "альбом"),
        "spotify_playlist": ("playlist", "плейлист"),
    }.get(action)
    if not media_type:
        return f"ERROR unknown action: {action}"
    return await ma_api.search_first_play(mass, pid, query, media_type[0], media_type[1])


async def _room_command(ctx, action: str, room: str | None, value: str | None) -> str:
    """Команды «в комнате»: toggle/play/pause/next/prev/volume/whats_playing/switch."""
    pid = ctx.resolve_player_id(room) if room else None
    if not pid:
        return f"ERROR: комната не найдена или плеер недоступен (room={room})\n{_players_text(ctx)}"
    mass = ctx.mass
    if action == "toggle_music":
        st = ma_api.player_state(mass, pid)
        if st["playback"] == "playing":
            return "MA: пауза" if await ma_api.pause(mass, pid) else "ERROR ma pause"
        return "MA: играем" if await ma_api.play(mass, pid) else "ERROR ma play"
    if action == "play":
        return "MA: играем" if await ma_api.play(mass, pid) else "ERROR ma play"
    if action == "pause":
        return "MA: пауза" if await ma_api.pause(mass, pid) else "ERROR ma pause"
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
        ok = await ma_api.volume_set(mass, pid, level)
        return f"MA: громкость {level}" if ok else "ERROR ma volume_set"
    if action in ("whats_playing", "whats_playing_text", "title"):
        return await ma_api.whats_playing_text(mass, pid)
    if action == "switch_here":
        return await _switch_transfer(ctx, room)
    if action == "switch_room":
        # value — целевая комната (если известна), иначе текущая комната станции
        target = value if value in ctx.rooms else room
        return await _switch_transfer(ctx, target)
    return f"ERROR unknown action: {action}"


async def _switch_transfer(ctx, target_room: str | None) -> str:
    """Перенос воспроизведения: первая играющая комната → target (transfer_queue).

    auto_play=True: источник может встать на паузу к моменту команды — переносим
    и запускаем. MA сам разбирает синхрогруппы целевого плеера.
    """
    target_pid = ctx.resolve_player_id(target_room) if target_room else None
    if not target_pid:
        return f"ERROR ma transfer: комната не найдена (room={target_room})\n{_players_text(ctx)}"
    for src_room in ctx.rooms:
        src_pid = ctx.resolve_player_id(src_room)
        if not src_pid or src_pid == target_pid:
            continue
        st = ma_api.player_state(ctx.mass, src_pid)
        if st["playback"] != "playing":
            continue
        try:
            await ctx.mass.player_queues.transfer_queue(src_pid, target_pid, True)
            return f"MA: перенёс воспроизведение из «{src_room}» в «{target_room}»"
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("transfer_queue(%s → %s) failed: %s", src_pid, target_pid, exc)
            return f"ERROR ma transfer: {exc}"
    return "ERROR ma transfer: нет играющей комнаты для переноса"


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
        ok = await ma_api.play_pause(ctx.mass, pid)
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
