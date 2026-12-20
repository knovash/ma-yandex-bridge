# Бэклог

## Переключение канала относительно текущего (голос + якорь по факту)

**Добавлено:** 17.12.2026 · **Статус:** ✅ РЕАЛИЗОВАНО 18.12 (commit после `cf3a813`)

### Как работает сейчас (состояние на 17.12)

- Источник каналов: **Favorite Radio stations** (порядок `radio_order`) или **Shortcuts** MA — config `channel_source` провайдера.
- **«канал N»** (нативная УДЯ) и кнопки **1..9** BT-пульта — **АБСОЛЮТНО**: включается N-я запись источника (`play_radio_channel`); мост запоминает `_last_channel[room] = N` в RAM.
- **▲/▼ пульта** (`next_channel`/`prev_channel` через `/cmd`) — **ОТНОСИТЕЛЬНО**: база = `_last_channel.get(room, 0)`, цель = кламп базы ±1 в 1..размер списка.
- **Якорь `_last_channel` — слабое место (именно оно в вопросе):**
  - это словарь в памяти моста: **теряется при рестарте MA** — после рестарта «вперёд» всегда даёт канал 1;
  - **не обновается**, если музыку включили вне моста (MA UI, LMS, AirPlay, «включи музыку», избранное напрямую) — «вперёд» листает от последнего мостового переключения, а не от того, что реально играет.

### Желаемое поведение (спецификация владельца)

Голос «переключи канал» (вперёд/назад) — **нативные команды УДЯ**, идут в мост
через `do_command(channel, relative=True)` (тот же путь, что ▲/▼ BT-пульта).
**Триггеры в commandslistener НЕ добавляем** — скрипт станции не участвует.

1. При каждом относительном переключении **сверять якорь с фактом**:
   посмотреть, что сейчас играет на плеере комнаты, и найти эту запись
   в источнике каналов (Shortcuts или Favorite radio) по uri/имени.
2. **Если найдено в избранном — переопределить якорь** на найденный индекс
   (ручные включения через MA UI/LMS перестают сбивать листание).
3. Если не найдено — использовать сохранённый якорь (нет якоря → база 0,
   «вперёд» = канал 1).
4. Выполнить ±1 от якоря (кламп 1..размер списка) и сохранить результат
   в `_last_channel`.

### Из чего состоит

- Относительное листание уже есть: `do_command(channel, relative=True)` /
  `/cmd next_channel` / `prev_channel` (BT-пульт ▲/▼) — меняется ТОЛЬКО
  резолв якоря внутри `do_command`.
- Скрипт станции не трогаем (фраза нативная) — таблица на /stations
  не меняется.
- Резолв якоря: `players/all` → uri/трек играющего → матч в `channel_list`
  (по uri станции/имени) → индекс.

### Критерии приёмки

- После рестарта MA: играет запись №5 избранного → «переключи канал»
  включает №6 (назад — №4).
- Ручное включение записи №2 через MA UI → следующее «вперёд» = №3.
- Единое поведение для ▲/▼ BT-пульта и нативной УДЯ (один путь do_command).

### Реализация и живая проверка (18.12)

- `MassBridgeContext._channel_anchor_by_playback(player_id, items)`: uri
  активной очереди против uri записи (равно/префикс), фолбэк — точное имя;
  None → сохранённый якорь (нет — база 0).
- В `do_command(channel, relative=True)` якорь сверяется и переопределяется
  при КАЖДОМ переключении.
- Живой прогон (Веранда/Radiotechnika): канал 5 (якорь 5) → вне моста
  включено избранное «Chill EDM» (якорь не тронут) → «вперёд» = **канал 2**
  (index Chill EDM + 1), а не канал 6 по старой памяти ✅
- Нюанс: MA после рестарта не возобновляет радио (очередь пуста/пауза) —
  «вперёд» без факта и без якоря = канал 1; якорь по факту работает в
  пределах живой сессии (главный кейс — ручные переключения).


## MCP tools моста (mcp_tools → встроенный MCP-сервер MA)

**Добавлено:** 19.12.2026 · **Статус:** 📋 ПЛАН · **Ветка:** `exp/mcp-tools`

### Правило владельца (19.12.2026, после релиза v1.0.1 в Marketplace)
Всё после сегодняшнего релиза разрабатываем ТОЛЬКО локально и в отдельной
экспериментальной ветке (`exp/mcp-tools`); для тестирования — деплой на .112
(`scripts/deploy_112.sh`). Публичный `main` и релизы каталога не трогаем
до явного решения владельца «релизим».

### Цель
Объявить команды моста как `mcp_tools` в манифесте провайдера — тогда
AI-ассистенты, подключённые к встроенному MCP-серверу MA (Claude,
Home Assistant Assist, ChatGPT — описание builtin `mcp_server`), управляют
музыкой напрямую, без УДЯ и навыка «раз два».

### Как устроено в MA 2.11 (проверено по коду .112, 19.12)
- Манифест: массив `mcp_tools` из `ProviderMCPTool` (models/provider.py:84):
  `id` (MCP-имя = `yandex_bridge__<id>`), `description` (English, для LLM,
  не переводится), `scope` (Scope-enum), `input_schema` (JSON Schema object),
  `requires_player: bool` (сервер сам добавляет аргумент «player», проверяет
  право юзера на игрока и передаёт `player_id` в хук).
- Хук провайдера: `async def handle_mcp_tool(self, tool_id: str, arguments:
  dict, player_id: str | None) -> dict` (models/provider.py:158). Сервер
  гарантирует: юзер держит скоуп тула, аргументы соответствуют схеме
  (каждое свойство: переданное / default / None), игрок разрешён. Возврат —
  dict JSON (медиа — по uri); ошибка → `MusicAssistantError`.
- Валидатор манифеста: `helpers/mcp_tools.py: read_mcp_tools(raw, domain)`.
- Транспорт: builtin `mcp_server` — stateless streamable HTTP (JSON-RPC POST
  через вебсервер MA), авторизация по Scope-токену юзера.

### Тулсет v1 (переиспользуют готовые функции ma_api/phrases)
| id | scope | req_player | args | реализация |
|---|---|---|---|---|
| what_is_playing | players.read | да | — | whats_playing JSON |
| play_pause | players.control | да | — | play_pause |
| next_track / prev_track | players.control | да | — | next / prev |
| set_volume | players.control | да | volume 0..100 | volume_set |
| switch_here | players.control | да | — | switch_here (разбор групп MA 2.11) |
| switch_room | players.control | нет | room/player_name | switch_room |
| play_radio_channel | players.control | да | channel 1..N | play_radio_channel (якорь по факту) |
| next_channel / prev_channel | players.control | да | — | do_command(channel, relative=True) |
| favorite_name | players.control | да | name | favorite_name |
| find_and_play | players.control | нет | query, media_type | find_* / spotify_* |
| group_ungroup / group_join | players.control | да | — | отдельно / вместе |

Отложено на v2: voice_say (куки), лимиты/пресеты времени, привязки комнат.

### Фазы
0. Ветка `exp/mcp-tools` от master — работаем только в ней; тест-деплой .112.
1. Дизайн тулсета (descriptions English, JSON Schema аргументов).
2. `manifest.json` + `YandexBridgeProvider.handle_mcp_tool` (dispatch на
   ma_api/phrases; room-имена — резолв через привязки ctx).
3. Тесты `tests/test_mcp_tools.py` (standalone): валидность mcp_tools
   по правилам read_mcp_tools, dispatch, схемы (required/properties),
   ошибки MusicAssistantError, requires_player.
4. Деплой .112 + живая проверка: включить провайдер `mcp_server` в MA,
   JSON-RPC POST `tools/list` (видны `yandex_bridge__*`), `tools/call
   what_is_playing` / `next_track` на реальном плеере; негатив — без скоупа.
5. Неделя эксплуатации в exp → слияние в master.
6. Публикация v1.1.0 — ТОЛЬКО по явному «релизим» от владельца.

### Риски/заметки
- mcp_tools меняют content_hash папки → для реестра это новый релиз
  (exp-ветка не публикуется — безопасно).
- descriptions только English; тулы без requires_player требуют явных args.
- Скоупы юзера: players.control / players.read; тестовый юзер .112 — полный.
- Конфликт имён исключён: MCP-имя всегда с доменом (yandex_bridge__*).

### Исследование GigaEdge (Сбер, 20.12) — вывод для MCP-плана
- GigaEdge-LLM (91МБ, MIT) установлен на ноутбуке (~/giga-edge-sdk, собран,
  виртуальный дом работает: wake → GigaAM v4 STT → LLM → MCP-тулы → TTS).
- **Для музыки НЕ подходит как «мозг»**: словарь модели — только smart-home
  функции; music/volume declines (прямо в config.yaml function_calling:
  «The vocabulary of the model has no music... the model declines such
  requests»). Проверено живым тестом: запрос «что сейчас играет» к MA /mcp
  (15 тулов, авторизация Bearer ок) → fallback без единого вызова тула.
- MCP-сервер MA (.112 :8095/mcp) работает с внешними клиентами: 15 тулов
  (search_music, play, control_player, set_volume, get_queue, favorites,
  группы), tools/call живым curl'ом с Bearer-токеном юзера — ок.
- Значит: mcp_tools моста (этот план) ценны для ПОЛНОЦЕННЫХ LLM-клиентов
  (Claude Desktop и т.п.), а Гига Ёж полезен как локальный ассистент
  умного дома (свет/чайник через HA MCP).
- Голосовое управление музыкой остаётся на существующих каналах моста
  (рутовые фразы Лайт, УДЯ, навык, BT-пульт).
- Теоретический путь «Гига Ёж поёт музыку» — fine-tune GigaEdge-LLM на
  музыкальные функции (модель MIT) — отдельный исследовательский проект.
