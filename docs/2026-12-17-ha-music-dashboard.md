# Дашборд «Музыка» в Home Assistant (custom integration `ma_music`)

Нативный дашборд HA для управления музыкой через плагин ma_client:
**выпадающий список плеера**, поле **исполнителя**, кнопка **Включить**,
сенсор **«Сейчас играет»**. Реализовано как **custom integration**
(`custom_components/ma_music/`) — никаких input_*/автоматизаций/
rest_command в конфигах HA: вся логика живёт в коде интеграции, настройка
— один диалог в UI HA.

## Как это работает

```
выбор плеера (select.player) + ввод исполнителя (text.artist)
   → нажатие button.play
   → GET http://<хост-MA>:8888/cmd?action=spotify_artist
                              &room=<плеер>&value=<исполнитель>
   → плагин: поиск артиста → top tracks → play_media на плеере
```

Список плееров — живой: интеграция раз в 5 минут читает
`http://<хост-MA>:8888/rooms.json` (комнаты «Комнаты УДЯ» + все плееры MA)
и обновляет опции селекта. Сенсор `sensor.dom_ma_music_now_playing` раз в минуту
спрашивает «что играет».

## Установка

1. Скопировать `custom_components/ma_music/` в `/config` HA
   (в этом сетапе — `/config/custom_components/ma_music/` в контейнере
   `homeassistant`), рестарт HA.
2. Настройки → Устройства и сервисы → **Добавить интеграцию** →
   **MA Music (мост ma_client)** → адрес моста (предзаполнен
   `192.168.1.112:8888`) → Подтвердить.
3. Появятся сущности: `select.dom_ma_music_player`, `text.dom_ma_music_artist`, `button.dom_ma_music_play`,
   `sensor.dom_ma_music_now_playing` (устройство **MA Music**).

## Дашборд dashboards/music.yaml

```yaml
title: Музыка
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
```

Регистрация в сайдбаре — в `configuration.yaml` секция `lovelace:
dashboards:` (как у «Отопления»):

```yaml
lovelace:
  dashboards:
    lovelace-music:
      mode: yaml
      title: Музыка
      icon: mdi:music
      show_in_sidebar: true
      filename: dashboards/music.yaml
```

## Проверка и проблемы

1. Сайдбар → «Музыка»: выбрать плеера, вписать исполнителя, нажать ▶.
2. Не играет:
   - История голосовых запросов моста (`:8888/requests`) — дошёл ли
     запрос и что ответил (`▶ имя` = играет; `ERROR` = смотри текст);
   - «что играет» по имени плеера:
     `http://<хост-MA>:8888/cmd?action=whats_playing_text&room=<плеер>`;
   - У AirPlay-колонок первый старт занимает 10–20 с — не жми повторно
     до появления звука (пересоздание сессии начинает ожидание заново).
3. В `room=` работает: комната УДЯ, уникальное имя плеера MA, player_id.
4. Если HA открывается по HTTPS (Nabu Casa) — iframe-варианты блокируются
   браузером; этот дашборд на нативных сущностях, ограничений нет.

## Файлы интеграции

```
custom_components/ma_music/
├── manifest.json     # домен ma_music, config_flow: true
├── const.py          # домен, таймауты, интервалы опроса
├── __init__.py       # setup_entry: сессия, координаторы /rooms.json и
│                     # «что играет», форвард на платформы
├── runtime.py        # MaMusicRuntime: сессия, выбор, options, play()
├── config_flow.py    # UI-диалог: адрес моста, проверка /rooms.json
├── select.py         # select.player: options из /rooms.json
├── text.py           # text.artist
├── button.py         # button.play → /cmd spotify_artist
├── sensor.py         # sensor.now_playing → /cmd whats_playing_text
├── strings.json      # строки UI (en-фолбэк)
└── translations/ru.json
```

## Устаревший вариант (input_* + автоматизации)

До интеграции дашборд собирался на helpers: input_select.music_room /
input_text.music_artist / input_button.music_go + rest_command + rest
сенсор + две автоматизации (см. git-историю этого файла). После установки
интеграции эти сущности/автоматизация не используются и могут быть
удалены из конфигов HA (сущности select.player/text.artist/button.play/
sensor.now_playing создаются интеграцией ma_music).

## Ускорение появления плееров после рестарта MA

После рестарта MA часть mDNS-событий теряется (в логе MA:
«DiscoveryController is not initialized»), и AirPlay-плееры (HomePod-ы)
появляются только через ~5 минут — на спонтанных анонсах. Мост решает это
автоматически: после поднятия PhraseServer он каждые ~10 с рассылает
mDNS-опросы `_airplay._tcp`/`_raop._tcp` (MA в network=host слышит
ответы мультикастом и регистрирует плееры за 10–15 с; цикл до 3 мин).
На странице /music есть и ручная кнопка «Разбудить плееры (mDNS-опрос)».
