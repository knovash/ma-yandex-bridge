# ma_client — Yandex Bridge провайдер для Music Assistant

Python-провайдер (plugin) для Music Assistant: берёт на себя УДЯ-коннектор для
MA-комнат (Душ, Улица). Работает в паре с [sa_client](https://github.com/knovash/lyrion-yandex-bridge)
(Java, LMS-комнаты) через общее облако sa_server (см. `/home/konstantin/IdeaProjects/sa_server`).

План работ: `/home/konstantin/IdeaProjects/cline/docs/plans/2026-12-10-ma-client-python-provider.md`

## Архитектура

```
УДЯ (Алиса)
   │  HTTPS /v1.0/...
amvera: sa_server (релей; доработка C1-C5: ?role= routing)
   ├── role=lms → sa_client (Java, .131)   → LMS → Гостиная, Спальня + голос LMS
   └── role=ma  → ma_client (этот проект)  → прямые вызовы API MA → Душ, Улица
```

Провайдер живёт ВНУТРИ процесса MA-сервера: команды УДЯ выполняются прямыми
python-вызовами (`self.mass.players`, `self.mass.player_queues`) — отдельный
WS-клиент к MA (как MaClient в sa_client) не нужен. Наружу — только WS-соединение
к облаку (role=ma).

## Структура

```
yandex_bridge/            # папка провайдера MA (domain = yandex_bridge)
├── manifest.json         # манифест провайдера (type: plugin)
├── __init__.py           # setup() + YandexBridgeProvider (PluginProvider)
├── config.py             # ключи config entries
├── device_ids.py         # детерминированные id «музыка|uid|room» (совместимо с sa_client)
├── cloud.py              # WS-клиент облака sa_server (?role=ma) — M1
├── yandex_handler.py     # обработка УДЯ-запросов (/user/devices, query, action) — M2
└── ma_api.py             # тонкие обёртки над API MA-сервера — M2/M3
tests/
└── test_device_ids.py    # id совпадают с sa_client на РЕАЛЬНЫХ данных (Спальня/Улица/...)
```

## Статус: каркас (M0)

| Этап | Что | Статус |
|---|---|---|
| M0 | каркас: манифест, провайдер, config entries, id-функция | ✅ git 5c07103 |
| M1 | cloud.py: WS к sa_server ?role=ma, реконнект | TODO |
| M2 | УДЯ query/action для MA-комнат | TODO |
| M3 | push состояний (подписка PLAYERS_UPDATED) | TODO |
| M4 | перенос Душ/Улица: sa_client убирает MA-комнаты | TODO |
| M5 | упаковка: свой GitHub → PR в каталог MA | TODO |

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

## Тесты

```
python3 tests/test_device_ids.py     # или pytest
```
