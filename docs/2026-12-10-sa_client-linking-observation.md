# 2026-12-10 — Живое линкование sa_client: полный флоу и zombie-сессия ma_client

Эксперимент: владелец залогинился через **sa_client** (плагин LMS на .131, jar из
этого же репозитория sa_server) и привязал устройства в УДЯ, пока **ma_client**
(.112, контейнер `app_d5369777_music_assistant`) оставался подключён к sa_server.
Цель — зафиксировать эталонный флоу линкования для python-провайдера и проверить,
как sa_server ведёт себя при втором коннекторе с тем же uid.

Сырые логи эксперимента: `logs/2026-12-10-linking/` (этого репозитория).

## 1. Хронология линкования (.131, local time МСК; полный лог client-stdout-131.log)

| Время | Событие |
|---|---|
| 20:45:35 | Старт плагина: `LocalServer STARTED`, `MaClient.onOpen` (standalone-юнит), `NO TOKEN` — cloud disabled |
| 20:59:00–20:59:20 | Цикл рестартов, `NO TOKEN` ×5 — cloud не включён, WS к sa_server нет |
| 21:01:26 | Ещё рестарт (после включения cloudEnabled), снова `NO TOKEN` |
| 21:01:55 | Клик «Логин в яндекс» в UI плагина → `AUTH PAGE state=dc064926-1d0d-4ebe-b3e5-045d66fff81e` → `url=https://lyrion-yandex-bridge-novash.msk1.amvera.tech/authorize?state=dc064926-…` |
| 21:01:57–21:02:02 | Поллинг `/token?state=…` — пока `NO TOKEN` |
| 21:02:0x | `CONFIG SAVED TO config.json` |
| 21:02:04 | `YANDEX TOKEN RECEIVED uid=409821939 name=Константин Н.` |
| 21:02:07.296 | `GET https://api.iot.yandex.net/v1.0/user/info` (комнаты, для справочника) |
| 21:02:08.873 | `CONNECTED TO wss://lyrion-yandex-bridge-novash.msk1.amvera.tech/ws` → `YANDEX ROOMS: 14` |
| ~13 c | От клика до WS-коннекта |

Параллельно на .112 (ma_client): в 20:30–20:34 владелец уже пытался логиниться
через статус-страницу ma_client (`/auth`): один поллер `state=ca605da…` так и не
дождался пакета — `auth poll error: TimeoutError()` (repr-фикс работает) →
`auth poll: токен не получен за 3 мин`. Это была брошенная вкладка Chrome,
не ошибка. Сам ma_client-коннектор: `cloud CONNECTED` в 20:31:18, `RX GET
/user/devices` 20:31:26 (6 устройств, 200) — до 21:02 он был активной сессией.

## 2. Протокол линкования (эталон из sa_client, подтверждён живым прогоном)

1. UI клиента открывает `<serverHttpUrl>/authorize?state=<uuid>` (LocalAuthYandex).
2. sa_server 302 → oauth.yandex.ru → callback Яндекса → сервер выдаёт пакет
   `{token, instanceToken, uid, name}` на state.
3. Клиент поллит `GET <serverHttpUrl>/token?state=<uuid>` (sa_client: 3 c × 60 =
   3 мин; ma_client phrases.py: то же) до получения пакета.
4. Клиент сохраняет конфиг (у sa_client — config.json с yandexToken/instanceToken/
   uid/name; у ma_client — зашифрованный конфиг провайдера) и перезапускает
   cloud-коннектор (`cloudClient.restart()` → `yandexInit()`).
5. Комнаты: sa_client ходит ПРЯМО в `https://api.iot.yandex.net/v1.0/user/info`
   с yandexToken (21:02:07) — ma_client так же (phrases.py).
6. WS-регистрация: `CONNECTED TO wss://<serverHttpUrl>/ws` с заголовком
   `Authorization: Bearer <wsToken>`; никакого register-сообщения в протоколе НЕТ —
   сам handshake и есть регистрация (sa_server по токену резолвит uid и кладёт
   сессию в реестр).

`wsToken()` у sa_client (CloudClient.java): **instanceToken**, при отказе сервера —
откат на yandexToken: 401/403 на handshake → reconnect с Bearer yandexToken, либо
close 1008 «invalid token» → reconnect с yandexToken. Причина фолбэка — рестарт
sa_server: in-memory реестр instanceToken теряется (см. afterConnectionEstablished).

## 3. Server-side: что происходит при втором коннекторе (исходники sa_server)

`SqueezeBoxHandler.afterConnectionEstablished`:
- `extractBearer` (заголовок `Authorization: Bearer`, фолбэк `?token=`) →
  `tokens.uidByToken(token)`; если null → `userResolver.uidByAccessToken(token)`
  (принимает Яндекс access_token — uid тот же, переавторизация не нужна);
  если всё ещё null → `close(1008, "invalid token")`.
- Иначе: `sessions.put(uid, session)` → **переписывает слот uid, СТАРУЮ сессию НЕ
  ЗАКРЫВАЕТ** (ни close-frame, ни сообщения).

`SqueezeBoxHandler.afterConnectionClosed`: `sessions.remove(uid)` — удаляет по uid
**без проверки, какая именно сессия лежит в мапе**. Если умрёт старая (вытесненная)
сессия — она унесёт слот НОВОЙ → сервер решит, что uid оффлайн. Это отдельный баг
сервера (race), отдельный от zombie-наблюдения ниже.

## 4. ГЛАВНОЕ НАБЛЮДЕНИЕ: zombie-сессия ma_client

- 21:02:08 sa_client подключился с тем же uid=409821939 → `sessions.put`
  перезаписал слот: весь трафик УДЯ пошёл в sa_client (.131).
- ma_client (.112) при этом НЕ получил ни close, ни ошибки: в его docker-логе
  **ноль строк yandex_bridge/cloud после ~20:45** (проверено `docker logs --since 40m`
  в 21:05 и повторно в 21:26) — ни disconnect, ни reconnect. Соединение молча висит.
- Клиент-сторона не может это заметить сама: TCP жив, протокольные ping/pong
  ходят, данных нет. sa_client (java) ведёт себя так же — эталонной защиты нет.
- Следствие: кто подключился последним, тот и активен; ma_client «мёртв» для УДЯ
  до своего переподключения, без всяких уведомлений.

## 5. Живой трафик УДЯ 21:03:57–21:04:08 (полностью в amvera-server.log)

- `POST /v1.0/user/devices/action` ×5: volume 49 → 57 → параллельно 45 (Спальня,
  uuid 354bee69…) и 34 (Душ, uuid e8494f56…) → on_off=false. Все 200,
  `action_result DONE`, латентности 140–228 ms.
- `POST /v1.0/user/devices/query` ×2 (до и после действий): тело
  `{"devices":[{"id":"354bee69-…"}]}` (59 b), ответ 200 (1381–1382 b) с полными
  capability-параметрами (range volume 1..100, channel 1..200, on_off
  random_access false) и актуальными состояниями. Латентности 159–221 ms.
- Форматы значений: в ответе /action value СТРОКОЙ (`"49"`), в /query ЧИСЛОМ (`34`)
  — УДЯ принимает оба; ma_client отвечает так же (проверено продом 20:31).
- Параллельные запросы к двум устройствам разрулены одним WS-коннектом
  (pending-map сервера по correlationId).

## 6. Артефакты и где смотреть

- `logs/2026-12-10-linking/client-stdout-131.log` — полный лог плагина .131
  (RX/TX-конверты всех 7 циклов УДЯ дословно: строки RX 21:03:58 … 21:04:08).
- `logs/2026-12-10-linking/ma_client-112-docker.log` — docker-лог ma_client с 20:26
  (деплой /query-фикса): init провайдера, auth-поллеры 20:30–20:34, cloud CONNECTED
  20:31:18, /user/devices 20:31:26, и ТИШИНА после 21:02:08 (zombie).
- `logs/2026-12-10-linking/amvera-server.log` — серверная сторона 7 циклов УДЯ
  (REQUEST/BODY/ROUTE/latency; полные конверты — в client-stdout-131.log).
- `logs/2026-12-10-linking/config-json-131-after-linking.json` — конфиг sa_client
  после линкования (yandexToken, instanceToken=ins_3dddde0b…, uid=409821939,
  name=Константин Н.).
- `logs/2026-12-10-linking/devices-json-131.json` — реестр устройств sa_client
  (uuid ↔ комната; uuid детерминированы, совпадают с ma_client device_ids).

## 7. Выводы и следующие шаги (зафиксировано, НЕ реализовано)

1. **ma_client, cloud.py — idle-watchdog (самолечение zombie):** если по WS нет
   входящих сообщений дольше N минут (предложение: 15), закрыть соединение и
   переподключиться — переподключившийся снова занимает слот uid. Дёшево
   (handshake ~1 c), решает проблему без изменений протокола.
2. **sa_server (опционально):** в `SessionRegistry.put` закрывать вытесненную
   сессию close-frame'ом («replaced by new session») — тогда честный клиент увидит
   disconnect; и в `afterConnectionClosed` удалять слот только при
   `sessions.get(uid) == session` (убрать race смерти старой сессии).
3. **instanceToken:** ma_client хранит только yandexToken и ходит
   `Bearer yandexToken` — сервер принимает (живой коннект + код фолбэка).
   Для полной парности можно сохранять instanceToken из пакета /token и слать его.
4. **Возврат ma_client:** после sa_client-теста рестартнуть контейнер на .112 —
   коннектор переподключится и перехватит слот uid обратно; проверить
   `cloud CONNECTED` и роутинг УДЯ (громкость в УДЯ доходит до MA).

## 8. Команды восстановления/проверки (для следующей сессии)

```bash
# состояние ma_client на .112
ssh root@192.168.1.112 "docker logs --since 10m app_d5369777_music_assistant 2>&1 | grep -i yandex_bridge"
# вернуть ma_client активной сессией
ssh root@192.168.1.112 "docker restart app_d5369777_music_assistant"
# свежий лог sa_client (.131; таймстампы локальные МСК)
ssh root@192.168.1.131 "tail -100 /var/lib/squeezeboxserver/cache/LyrionYandexBridge/client-stdout.log"
```

## 9. 2026-12-10 21:47–21:51 — watchdog РЕАЛИЗОВАН (git f3af762), ma_client вернул слот УДЯ

- **cloud.py idle-watchdog (п.7.1 — сделано):** приём через
  `asyncio.wait_for(ws.recv(), timeout=IDLE_RECONNECT_S)` (15 мин). Протокольные
  ping/pong библиотека websockets обрабатывает сама (до recv не доходят), поэтому
  чистый таймаут ловит именно «прикладных данных нет» — признак вытесненной
  (zombie) сессии → warning «сессия вытеснена другим коннектором (zombie)» →
  close + переподключение через 1 c (IDLE_RECONNECT_DELAY_S; после обычной
  ошибки — прежние 10 c). Цена: в полностью тихие часы переподключение раз
  в ~15 мин, разрыв ~0.5 с — УДЯ-запрос, попавший в разрыв, получит client
  timeout (сервер ждёт 10 с); вероятность низкая, зато слот всегда наш.
- Тесты: `tests/test_cloud_watchdog.py` — 4 сценария (тишина → reconnect с тем
  же Bearer; живой трафик держит сессию без переподключений; send-путь цел;
  stop() чистый). Все 6 файлов тестов зелёные.
- Деплой (21:47): scp → docker cp cloud.py → py_compile (venv py3.14) OK →
  md5 контейнер = репо (3fe01d64e2caf9db2df11dcec6bac76f), маркер
  IDLE_RECONNECT_S ×4 → rm __pycache__ → docker restart → **21:49:21 CONNECTED**
  (токен из конфига провайдера жив, PhraseServer :8888 поднялся).
- Слот uid: владелец выключил LMS и плагин sa_client на .131 (юнит failed,
  java-процессов нет) → ma_client стал АКТИВНОЙ сессией без «кто первый встал».
- **Живая сквозная проверка (21:50–21:51; curl с yandexToken из config.json
  sa_client — токен того же uid):**
  - GET /user/devices → 200, 6 устройств (Гараж, Душ, Улица, Гостиная, Веранда,
    Спальня); в логах ma_client «cloud RX: GET /v1.0/user/devices» — amvera
    смарутила запрос в WS ma_client ✓
  - POST /query ГОЛЫМ телом (как шлёт Яндекс, без payload — п.7-фикс 26d0f1b)
    → 200 за 0.69 c: Душ on=false vol=29, Улица on=false vol=38 (живые значения
    MA API), request_id эхо ✓ — фикс подтверждён живым запросом
- НЕ ПРОВЕРЕНО ЖИВО (владелец): /action из приложения УДЯ (слайдер громкости,
  «Обновить устройства») и отвязка/привязка навыка (unlink → «UNLINK … 200
  немедленно», без 504 — фикс sa_server a2db954).
- п.7.2 (sa_server: kick-фрейм вытесненной сессии + race в
  afterConnectionClosed) — остаётся ОПЦИОНАЛЬНЫМ: с watchdog ma_client
  самолечится сам, а второй коннектор в проде больше не появляется (sa_client
  выключен навсегда).
