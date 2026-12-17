# Дашборд «Музыка» в Home Assistant

Нативный дашборд HA для управления музыкой через плагин ma_client:
**выпадающий список плеера**, поле **исполнителя**, кнопка **Включить**.
Запрос уходит на мост плагина (`:8888/cmd`) — плагин ищет артиста в
Spotify (top tracks) и включает на выбранном плеере. Никаких iframe:
обычные карточки HA.

## Как это работает

```
кнопка ▶  или  Enter в поле «Исполнитель»
   → input_button.press / изменение input_text.music_artist
   → автоматизация music_spotify_play_ha
   → rest_command.music_spotify_play
   → GET http://<хост-MA>:8888/cmd?action=spotify_artist
                              &room=<плеер>&value=<исполнитель>
   → плагин: поиск артиста → top tracks → play_media на плеере комнаты
```

Требования: в MA установлен провайдер-мост (PhraseServer `:8888` отвечает),
плееры MA живы. Привязка комнат («Комнаты УДЯ») желательна, но **не
обязательна** — в `room=` можно передавать и **имя плеера MA**, и его `id`
(плагин резолвит все три варианта: комната → имя → id).

## 1. configuration.yaml

```yaml
# «Музыка» — выпадающий список плееров; источник — мост MA (/rooms.json),
# синк каждые 5 мин и при старте HA (автоматизация music_sync_rooms_ha)
input_select:
  music_room:
    name: Плеер
    options:              # запасной список, живой приходит из /rooms.json
      - Улица
      - Гостиная
      - Спальня
      - Веранда
      - Гараж
      - Душ

# «Музыка» — поле исполнителя
input_text:
  music_artist:
    name: Исполнитель
    max: 60

# «Музыка» — кнопка включения
input_button:
  music_go:
    name: Включить

# «Музыка» — запрос к мосту: spotify artist top tracks на плеер
rest_command:
  music_spotify_play:
    url: "http://<хост-MA>:8888/cmd?action=spotify_artist&room={{ player | urlencode }}&value={{ artist | urlencode }}"
    method: GET

# «Музыка» — живой список комнат/плееров из моста (для синка input_select)
rest:
  - resource: "http://<хост-MA>:8888/rooms.json"
    scan_interval: 300
    sensor:
      - name: music_rooms
        value_template: "{{ value_json.rooms | length }}"
        json_attributes:
          - rooms
          - players
```

Вместо `<хост-MA>` — адрес машины с Music Assistant (в этом сетапе
`192.168.1.112`).

## 2. automations.yaml

Две автоматизации: включение и обновление списка плееров.

```yaml
- id: music_spotify_play_ha
  alias: «Музыка» — включить исполнителя на плеере
  mode: single
  trigger:
    - platform: state
      entity_id: input_button.music_go
    - platform: state
      entity_id: input_text.music_artist     # Enter в поле = сразу играет
  condition:
    - condition: template
      value_template: "{{ states('input_select.music_room') not in ['unknown', 'unavailable', ''] }}"
    - condition: template
      value_template: "{{ states('input_text.music_artist') | trim | length > 0 }}"
  action:
    - action: rest_command.music_spotify_play
      data:
        player: "{{ states('input_select.music_room') }}"
        artist: "{{ states('input_text.music_artist') }}"

- id: music_sync_rooms_ha
  alias: «Музыка» — обновить список плееров (мост /rooms.json)
  mode: single
  trigger:
    - platform: time_pattern
      minutes: "/10"
    - platform: homeassistant
      event: start
  condition:
    - condition: template
      value_template: "{{ (state_attr('sensor.music_rooms', 'rooms') or []) | length > 0 }}"
  action:
    - action: input_select.set_options
      target:
        entity_id: input_select.music_room
      data:
        options: "{{ (state_attr('sensor.music_rooms', 'rooms') or []) + (state_attr('sensor.music_rooms', 'players') or []) | unique | list }}"
```

## 3. Дашборд dashboards/music.yaml

```yaml
title: Музыка
views:
  - title: Музыка
    path: music
    cards:
      - type: entities
        title: Поиск в Spotify
        entities:
          - entity: input_select.music_room
            name: Плеер / комната
            icon: mdi:speaker
          - entity: input_text.music_artist
            name: Исполнитель
            icon: mdi:artist
      - type: button
        entity: input_button.music_go
        name: Включить на плеере
        icon: mdi:play-circle
        show_state: false
        tap_action:
          action: perform
          perform_action: input_button.press
          target:
            entity_id: input_button.music_go
```

## 4. Регистрация дашборда в HA

Если другие дашборды уже в YAML-режиме (как здесь: «Отопление», «Газ») —
в `configuration.yaml` в секцию `lovelace: dashboards:` добавить:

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

Либо создать дашборд через UI (Настройки → Дашборды → Добавить) и
вставить карточки из п.3. После правок — рестарт HA
(`docker restart homeassistant`) и Ctrl+F5.

## Откуда берётся список плееров

Источник — **живые данные MA через мост**:

- `rooms` — привязки «Комнаты УДЯ» на странице Настроек моста (тот же
  список, что используют голосовые фразы и каналы 1–9);
- `players` — имена **всех** плееров MA, включая скрытые из УДЯ
  (JBL white, Radiotechnika и т.п.).

HA читает `http://<хост-MA>:8888/rooms.json` rest-сенсором
(`sensor.music_rooms`, раз в 5 мин + при старте), автоматизация
`music_sync_rooms_ha` копирует список в `input_select.music_room`
(комнаты + плееры, уникальные). Пока мост недоступен — работает
запасной статичный список из `input_select`.

## Проверка и проблемы

1. Сайдбар → «Музыка»: выбрать плеера, вписать исполнителя, **Enter**.
2. Не играет:
   - История голосовых запросов моста (`:8888/requests`) — дошёл ли
     запрос и что ответил (`▶ имя` = играет; `ERROR` = смотри текст);
   - «что играет» по имени плеера:
     `http://<хост-MA>:8888/cmd?action=whats_playing_text&room=<плеер>`;
   - У AirPlay-колонок первый старт занимает 10–20 с — не жми повторно
     до появления звука (пересоздание сессии начинает ожидание заново).
3. Повторный поиск того же исполнителя: поле не меняется — автотриггер
   не сработает, жми кнопку ▶.

## Замечания

- Поле сохраняется **по Enter**; кнопка берёт сохранённые значения.
- В `room=` работает: комната УДЯ, уникальное имя плеера MA, player_id.
- Если HA открывается по HTTPS (Nabu Casa) — вариант с iframe-карточкой
  на `http://…` браузер блокирует; нативный дашборд из этой инструкции
  от этого не зависит (запрос делает сам HA).
- Тип поиска меняется в `rest_command.url`:
  `spotify_artist` → `spotify_track` / `spotify_album` / `spotify_playlist`.
- Простой альтернативный вариант (без карточек HA) — дашборд-стратегия
  iframe или Webpage-карточка на страницу моста
  `http://<хост-MA>:8888/music` (там же поиск Избранного и Радио).

## Было живым испытанием

2026-12-17, HA 2026.12.2 (odroid-c2), MA-аддон `music-assistant-server`,
мост на `192.168.1.112:8888`: плеер `Гостиная` (HomePod1), исполнитель
`kraftwerk` → играет. Подводные камни, встреченные при настройке:
`panel_iframe` удалён из новых HA; карточка `webpage` заменена на
`iframe`-стратегию; `yaml.dump_all` для списка автоматизаций пишет
мультидокументный файл — использовать `safe_dump` единого списка через
json round-trip.
