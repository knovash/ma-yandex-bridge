# ma_client — Yandex Bridge провайдер для Music Assistant

Python-провайдер (plugin) для Music Assistant: берёт на себя УДЯ-коннектор для
MA-комнат (Душ, Улица). Работает в паре с [sa_client](https://github.com/knovash/lyrion-yandex-bridge)
(Java, LMS-комнаты) через общее облако sa_server (см. `/home/konstantin/IdeaProjects/sa_server`).

План работ: `/home/konstantin/IdeaProjects/cline/docs/plans/2026-12-10-ma-client-python-provider.md`
Снос MA (2026-12-14) и план переустановки на .112: `docs/2026-12-14-ma-install-plan.md`

## ⭐ Схема работы с 2026-12-12: ma_client — ЕДИНСТВЕННАЯ физическая копия

Отдельная папка `ma-yandex-bridge` упразднена. Всё здесь:

- **Код провайдера** — `yandex_bridge/` (синхронизирован с GitHub-версией,
  включая `stations.py` и навык «Раз Два» `alice_handler.py`);
- **Публикация в GitHub** (knovash/ma-yandex-bridge):
  `scripts/publish_github.sh ["сообщение"]` — собирает публичное дерево
  (`yandex_bridge/*.py` + `manifest.json` → корень, `publish/README.md` →
  `README.md`, `publish/img/`, `publish/install.sh`) во временном worktree и
  пушит `github main`. Рабочее дерево ma_client не трогает; внутреннее
  (этот README, docs/, logs/, .env.token, tests/, scripts/) в GitHub НЕ
  попадает. Публичная история продолжается (не переписывается).
- **Деплой на .112**: `scripts/deploy_112.sh` (бэкап в контейнере → scp →
  `cat >` → py_compile py3.14 → md5-сверка → rm __pycache__ → рестарт;
  `--no-restart` — без рестарта). ПРАВИЛО ВЛАДЕЛЬЦА (17.12.2026, взамен
  прежнего «запускать только по явному „да"»): после правок кода деплой
  на .112 — ВСЕГДА; фичи (commandslistener и др.) на всех рут-колонках
  обновлять, если менялись — патч in-place с бэкапом, НЕ перезапись файла
  целиком (ROOM/ALICEID у каждой станции свои); рут-колонка офлайн и фичи
  не обновлены → запись в бэклог (ниже) до следующего обновления.
- **Публичный README** (для GitHub) — `publish/README.md` + `publish/img/`;
  внутренний — этот файл.
- Тесты — `tests/` (14 файлов, standalone: `python3 tests/test_<имя>.py`).

Публичный репо: https://github.com/knovash/ma-yandex-bridge (remote `github`).
Контакт: https://t.me/yandex_bridge

## Архитектура

```
УДЯ (Алиса)
   │  HTTPS /v1.0/...
amvera: sa_server (релей; один слот WS-сессии на uid)
   └── ma_client (этот проект) → прямые вызовы API MA → все комнаты MA
       (sa_client/LMS на .131 выключены: «MA и LMS реально никогда не работают
        одновременно с одним облаком» — role-роутинг C1-C5 не потребовался)
```

Провайдер живёт ВНУТРИ процесса MA-сервера: команды УДЯ выполняются прямыми
python-вызовами (`self.mass.players`, `self.mass.player_queues`) — отдельный
WS-клиент к MA (как MaClient в sa_client) не нужен. Наружу — только WS-соединение
к облаку (role=ma).

## Структура

```text
yandex_bridge/            # папка провайдера MA (domain = yandex_bridge)
├── manifest.json         # манифест провайдера (type: plugin)
├── __init__.py           # setup() + YandexBridgeProvider (PluginProvider)
├── config.py             # ключи config entries (+ RAW-хранилища страниц моста)
├── context.py            # MassBridgeContext: комнаты, плееры, состояния, alice_rooms
├── device_ids.py         # детерминированные id «музыка|uid|room» (совместимо с sa_client)
├── cloud.py              # WS-клиент облака sa_server (?role=ma) — M1
├── yandex_handler.py     # обработка УДЯ-запросов (/user/devices, query, action) — M2
├── ma_api.py             # тонкие обёртки над API MA-сервера — M2/M3
├── phrases.py            # PhraseServer :8888 — все страницы моста + приёмник /cmd
├── alice_handler.py      # навык «раз два» (/alice): команды, привязка комнат
├── alice_say.py          # voice_say — озвучка голосом Алисы (облачный сценарий УДЯ)
├── ya_login.py           # «Войти по коду с телефона» → cookies (CONF_YA_COOKIES)
├── dialogs_share.py      # одноразовые ссылки доступа к навыку (куки автора в AUTHOR_COOKIES)
├── stations.py           # менеджер root-станций (вкладка «root Ястанции»)
└── requests_log.py       # журнал голосовых запросов (вкладка «История»)
tests/                    # 14 standalone-файлов (python3 tests/test_<имя>.py)
```

## Статус: ПРОД — единственный УДЯ-коннектор (2026-12-10)

| Этап | Что | Статус |
|---|---|---|
| M0 | каркас: манифест, провайдер, config entries, id-функция | ✅ git 5c07103 |
| M1 | cloud.py: WS к sa_server, реконнект | ✅ git cdc27a6/a264002 |
| M2 | УДЯ devices/query/action для MA-комнат | ✅ задеплоено в MA-аддон .112, живой e2e |
| — | линкование: OAuth через sa_server, страница :8888 «Логин в яндекс» | ✅ живой прогон 20:31 |
| — | PhraseServer :8888/cmd (фразы станций — замена sa_client) + статус-страница | ✅ git 9d64c6e/299a6db |
| — | zombie-защита: idle-watchdog в cloud.py (нет входящих 15 мин → reconnect) | ✅ git f3af762 |
| — | выбор комнат УДЯ для плееров на статус-странице :8888 (POST /rooms → конфиг MA, без рестарта) | ✅ задеплоено .112, живой bind/unbind |
| — | каналы УДЯ 1–9: источник «Каналы» на :8888 — Favorite Radio stations (порядок-настройка) или Shortcuts MA (закладки, как в UI); «канал N» → станция, ±1 → листание источника | ✅ git 7bebaf4 |
| M3 | push состояний (подписка PLAYERS_UPDATED) | TODO |
| M5 | упаковка: свой GitHub → PR в каталог MA | TODO |

Бэклог (2026-12-14): **Spotify-ветка «переключи сюда»** — перенос игрыющего
Spotify (в т.ч. с телефона, через Spotify Web API/OAuth как `switchToHere`
sa_client: контекст+трек → play на целевом) на целевой плеер. Нужен Spotify
OAuth в мосте (страница «Логин в Spotify», токен в конфиг). Пока команда
«переключи сюда» работает только с MA-плеерами (sa_client-паритет v2:
перенос с позицией / стоп остальных / включение цели; switch_here в ma_api).

M4 «перенос Душ/Улица» решён иначе: sa_client/LMS выключены, ma_client —
единственный коннектор прода (у облака один слот WS-сессии на uid; вытеснение
сессии «молча» компенсирует idle-watchdog в cloud.py).

Бэклог (2026-12-17): **«переключи на Y» из молчащей комнаты** — фраза в
комнате S (колонка F): «Алиса, скажи раз два, переключи на Y». Сейчас если
на F ничего не играет — «MA: сейчас ничего не играет — переключать нечего»,
хотя музыка может играть на другой колонке R. Wanted: если F не играет —
найти другую играющую R (R ≠ Y) и перенести с неё на Y. Замечание к
реализации: скан источников в `ma_api.switch_here` уже идёт по ВСЕМ
плеерам (играющий → первичный источник; застрявший с очередью → фолбэк с
запуском цели), поэтому сперва снять из отказа владельца лог-строку
«switch_here scan: target=…» — вероятно, пропущенный кейс: источник R
реально играет, но не распознан (AirPlay/PTP idle при живой очереди,
`current_item` пуст у протокольного игрока). Трогается
`ma_api.switch_here` + фразы «переключи музыку в/на X», «переключи на Y».

## Запуск в dev-режиме MA

Сервер MA грузит провайдеры из dev-папки только в dev-режиме
(`PYTHONDEVMODE=1` env ИЛИ наличие `.venv` рядом с кодом сервера):

```
python -m music_assistant --dev-providers-dir /home/konstantin/IdeaProjects/ma_client
```

(dev-папка сканируется на подпапки с manifest.json — здесь это `yandex_bridge/`).

## Детерминированные id (совместимость с sa_client)

sa_client (Java): `UUID.nameUUIDFromBytes(("музыка|" + uid + "|" + room).getBytes(UTF_8))`.
`yandex_bridge/device_ids.py` воспроизводит алгоритм (md5 + v3/variant биты) и проверен
на реальных данных .131: все четыре устройства совпали до последнего символа —
УДЯ не заметит смены исполнителя при переносе комнат (M4).

## Статус-страница :8888 — закладки как в sa_client

Каркас страницы повторяет java sa_client (PageIndex.pageOuter): тёмная шапка
«Music Assistant Yandex Bridge», под ней ряд закладок (.lms-tabs):

- **General** (`/`) — статус: Yandex, облако, Cookies, **Раз Два подключен**
  (станции, привязанные к навыку: aliceId → комната; пусто — красное
  «неподключено. скажите „Что играет“ или „Это комната (название комнаты)“»),
  комнаты УДЯ, плееры MA (комната УДЯ + опция «Действия» вкл/выкл);
- **Кнопки действия** (`/settings_buttons`) — 8 тумблеров ToggleButton
  (java-ключи `TOGGLE_BUTTON_*`) → `POST /settings_buttons_save` →
  `CONF_BUTTONS` провайдера; какие кнопки создавать в комнатах с
  включёнными «Действиями» (см. ниже);
- **Tasker** (`/tasker`) — живой: обновление виджетов (IP:Port Tasker,
  GET /cmd get_refresh_json), колонка «Скрыть/Показать» у плеера;
- **root Ястанции** (`/stations`) — живой менеджер root-станций (таблица,
  скан сети, SSH-доступ, скрипты слушателя);
- **Свои команды** (`/commands`) — справочник «Своих команд Алисы» (фича
  localcommands рутованных станций: фраза → GET /cmd → плеер комнаты);
- **BT remote** (`/btremote`) — раскладка кнопок BT-пультов + поддерживаемые
  пульты + шаг громкости (как renderBtSettings sa_client);
- **Cookies** (`/ya_cookies`) — живой «Войти по коду с телефона»
  (порт YandexQrLogin sa_client, `ya_login.py`): логин → POST /ya_qr_start
  (fresh-сессия паспорта, трек, пуш) → на телефоне приложение Яндекс/Yandex ID
  показывает Confirmation code → POST /ya_qr_code (check-push-code + коммит) →
  куки (Session_id, sessionid2, …) сохраняются в `CONF_YA_COOKIES` провайдера
  сразу, без рестарта (используются voice_say и ссылки доступа — фолбэк
  после AUTHOR_COOKIES). Ручная вставка кук — пока заглушка;
- **Раз Два** (`/razdva`) — описание навыка + привязанные станции +
  **одноразовая ссылка доступа**: кнопка «Сгенерировать ссылку» (внутренний
  API консоли Диалогов; куки автора зашиты в плагин —
  `dialogs_share.AUTHOR_COOKIES`; ID навыка на странице не показывается,
  рядом только аккаунт автора);
- **Музыка** (`/music`) — дашборд поиска: селектор комнаты + Spotify
  (артист/трек/альбом/плейлист) / Избранное / Радио; найденное сразу
  включается на плеере комнаты (`/cmd`), ответ виден в строке статуса.
  Для дашборда «Музыка» в HA: Webpage-карточка → `http://<хост-MA>:8888/music`;
- **Таблица команд** (`/command_table`) — справочник команд 1:1 как в Excel
  владельца (фраза / навык «Раз Два» / рут / кнопка УДЯ / действие);
- **История голосовых запросов** (`/requests`) — журнал поисков
  (`requests_log`).

Все вкладки живые (не-заглушки).

## Устройства-действия УДЯ (кнопки) — живая логика

Паритет java sa_client (SettingsButtons/SmartHome.createButtonsInAllRooms/
ProviderAction.RunOtherDevice/ProviderQuery.updateOtherDevice):

- **Включение**: колонка **«Действия»** на General (`/`) у каждого плеера —
  вкл/выкл (`POST /buttons` → `buttons_<player_id>` в конфиге MA; дефолт —
  выкл, opt-in: sa_client имел createButtons=true по умолчанию). В комнатах
  с включённой опцией `/v1.0/user/devices` выдаёт кнопки
  `devices.types.other` + `on_off`, имя = название кнопки. Устройства
  появляются в УДЯ после «Обновить устройства» в приложении Яндекса.
- **Id детерминированные**: seed «действие|uid|room|имя» (`device_ids.
  action_device_id`, MD5+v3/variant как java nameUUIDFromBytes) — без
  таблицы devices.json и без дублей при каждом опросе УДЯ.
- **Исполнение** (`/v1.0/user/devices/action` → `ctx.do_action`):
  «Переключи сюда» = `player_queues/transfer_queue` из играющей комнаты
  (нет играющей — play последней очереди); «Дальше»/«Назад» = next/previous
  трек; «Отдельно» = ungroup; «Вместе» = group к играющей комнате (нет —
  play); «Повтор» = `player_queues/repeat` (all/off); «Рандом» =
  `player_queues/shuffle`; «Что играет» = voice_say (озвучка голосом
  Алисы; нет станции в комнате — `NOT_SUPPORTED_IN_CURRENT_MODE`).
- **Состояния** (`/query`): одноразовые кнопки всегда off (ответ /action для
  них тоже state=false — как setResultDoneAndState(device, false));
  «Повтор»/«Рандом» — из очереди MA; «Отдельно»/«Вместе» — из
  синхрогруппы (`player.synced_to`).
- **Какие кнопки создавать**: тумблеры на `/settings_buttons` (строка
  `CONF_BUTTONS`), default = java-enum (Переключи сюда, Дальше, Назад,
  Отдельно, Вместе, Повтор, Рандом). «Тише»/«Громче» и «Где пульт»/
  «Подключи пульт» удалены (громкость — нативная Алиса УДЯ, пульт —
  отдельная BT-история).

## Одноразовые ссылки доступа к навыку (/razdva)

Навык «раз два» приватный: доступ выдаётся одноразовой ссылкой
`dialogs.yandex.ru/share?key=…` — первый переход добавляет пользователя,
потом ссылка гаснет. Кнопка «Сгенерировать ссылку» на **Раз Два**
(`/razdva`) делает это через внутренний API консоли Диалогов
(`dialogs_share.py`): GET страницы навыка с куками автора → secretkey
(CSRF) → POST `app-store-api/apps/<skill_id>/shares/link`.

- Куки автора навыка **зашиты в код плагина** (`dialogs_share.
  AUTHOR_COOKIES`) — пользователю моста ничего настраивать не нужно и
  куки не видны; фолбэк — CONF_YA_COOKIES.
- ID навыка на странице не показывается (хранится в конфиге провайдера,
  дефолт — навык владельца).
- Вместо списка чужих доступов страница показывает только аккаунт автора
  (displayName из консоли Диалогов).
- Протухшие куки → на странице «куки автора навыка протухли — обновите
  AUTHOR_COOKIES в плагине».

## Выбор комнат УДЯ на статус-странице (:8888)

Как PageGeneral.playerRooms sa_client: у каждого плеера строка с
выпадающим списком «Комната УДЯ» + кнопка ok (`POST /rooms` → 302 назад).
То же поле есть в настройках провайдера в UI MA («Плеер <имя> — комната
УДЯ»). Браузерные web-плееры MA (`is_web_player`, например «Web (Opera on
Linux)») не показываются ни на странице, ни в настройках, и игнорируются
в `ctx.rooms` — голос «комната …» играет только на железных плеерах.
Строка «Комнаты УДЯ» на :8888 — все комнаты умного дома аккаунта
(УДЯ `/user/info`): пул вариантов для списков.

- Хранение: `room_<player_id>` в конфиге MA (`provider.set_player_room`,
  `_update_config_value(immediate=True)` — рестарт не нужен, комнаты —
  динамическое свойство `ctx.rooms`). Пустая комната = отвязать; дубли
  комнат разрешены (`config.merge_room_bindings`, чистая функция).
- Legacy-ресинк: при каждом изменении переписывается и старый ключ
  конфига `rooms` («Комната:player_id,...») — иначе снятая привязка
  воскресает из legacy-фолбэка в `_collect_rooms`.
- Варианты комнат — из УДЯ `GET /user/info` (OAuth-токен, как
  Yandex.java sa_client); при ошибке API — KNOWN_ROOMS + уже привязанные.
  Устройства скилла в `/user/info` НЕ видны (там только first-party
  платформы), поэтому индикатора «в УДЯ» нет — после выбора комнаты
  «музыка» появляется в УДЯ через «Обновить устройства» в приложении.

## Протокол УДЯ: обязательный payload.user_id

В ответе на `GET /v1.0/user/devices` поле `payload.user_id` ОБЯЗАТЕЛЬНО:
без него приложение Яндекса отвечает «Не удалось обновить список
устройств», хотя релей возвращает 200 с валидным JSON (регрессия
10.12.2026 при переходе прода с sa_client на ma_client; прод-sa_client
всегда слал `user_id = yandexUid` — ProviderUserDevices.java:42).
ma_client: `yandex_handler._user_devices` → `user_id = str(ctx.uid)`.
При реализации M3 (push состояний) не забыть user_id и там
(DeviceStateUpdate.java:69).

## Цифровые каналы УДЯ 1–9 → «Избранное радио» MA

«Канал N» (абсолютный, не ±1) играет N-ю запись выбранного источника.
Источник — настройка провайдера «Каналы» (`channel_source`, выбор также на
странице статуса :8888, POST /channels, без рестарта):

- **Favorite Radio stations** (по умолчанию): избранное радио MA
  (Radio station → Favorite в UI). Источник списка — library_items:
  - standalone-режим: `mass.music.radios.library_items(...)`;
  - интегрированный (провайдер внутри сервера MA): у серверного
    MusicController НЕТ `.radios` →
    `mass.music.get_controller(MediaType.RADIO).library_items(...)`
    (регрессия 10.12: `'MusicController' object has no attribute 'radios'`).
- **Shortcuts**: закладки пользователя MA (плитки Shortcuts на главной UI;
  сервер хранит их в preferences auth-пользователя, ключ
  `sidebar.shortcuts`, список URI вида `library://radio/<id>`). Порядок
  каналов — как в UI (порядок списка); URI разрешаются через
  `mass.music.get_item_by_uri`, не разрешившаяся закладка оставляет «дыру»
  (номера остальных каналов не сдвигаются). Закладки берутся у первого
  пользователя с непустым списком (admin — первым).

Порядок для Favorite Radio stations — настройка провайдера
«Порядок каналов 1–9» (`radio_order`): `name` — по алфавиту (sort_name,
по умолчанию, стабильно); `added_desc` — «недавно добавленные»
(timestamp_added_desc, порядок сортировки по умолчанию на странице Radio
в UI MA; UI передаёт её в каждом запросе сам — сервер ничего не «помнит»,
поэтому ma_client передаёт её явно). Для Shortcuts настройка не действует.
Внимание: при added_desc новая станция в избранном становится каналом 1
и сдвигает остальные. Относительные ±1 («канал вперёд/назад») листают
выбранный источник: последний сыгранный канал комнаты ± 1 с клампом
1..размера списка («дыры» сохраняют нумерацию; память per комнату
сбрасывается рестартом — до первого «канала N» ±1 играет канал 1).
Реальный текущий канал возвращается в /user/devices/query (была статичная 1).

Список станций: `python3 scripts/list_radio_channels.py` (хост/порт/база —
константы внутри; печатает таблицу «канал → станция»).

## Тесты

14 standalone-файлов (stub, без сети; `python3 tests/test_<имя>.py` или
pytest): device_ids, ya_login, channel_radio, player_state, cloud_watchdog,
tasker_endpoints, provider_icon, requests_log, phrases, phrases_rooms,
alice_handler, alice_say, yandex_handler, dialogs_share.
