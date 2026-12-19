# Сабмит ma-yandex-bridge в community-catalog MA (чеклист владельца)

Дата подготовки: 2026-12-19. Реестр: github.com/music-assistant/community-catalog
(индекс серверов: catalog.music-assistant.io/v1/<channel>.json; на .112
подсистема community_catalog уже работает).

## Готово (в коде/репо)
- [x] Секреты из кода убраны: AUTHOR_COOKIES удалён (куки берутся со страницы
      Cookies; на .112 проверено живым прогоном — ссылка навыка генерируется).
- [x] Раскладка каталога: провайдер ЦЕЛИКОМ в `yandex_bridge/` (домен-папка),
      в корне репо — README.md, install.sh, img/, .gitignore.
- [x] install.sh layout-agnostic (работает и на старых клонах с файлами в корне).
- [x] manifest.json: все обязательные поля ProviderManifest (type/domain/name/
      description/codeowners) + requirements + documentation + support_url + icon;
      tier по умолчанию community ✓. Домен yandex_bridge не в reserved ✓.
- [x] Тег v1.0.0 запушен (коммит 7baec4f).

## Осталось владельцу (нужен твой GitHub-аккаунт)
1. **Отозвать утекшие куки** (ВАЖНО, до/сразу): старые куки аккаунта novashki
   остались в ПУБЛИЧНОЙ истории репо ma-yandex-bridge (коммиты до 7baec4f).
   passport.yandex.ru → «Выйти на всех устройствах» (или смена пароля) —
   сессия с этими куками умрёт. Потом заново «Войти по коду с телефона» на
   странице Cookies моста (и на .112 всё продолжит работать).
2. **Опубликовать Release** на github.com/knovash/ma-yandex-bridge:
   тег v1.0.0 (уже запушен), текст релиза — из раздела «Release notes» ниже
   (текст становится «What's new» в Marketplace, до 5000 символов).
3. [x] **Сабмит отправлен 2026-12-19 12:11**: issue #242
   (https://github.com/music-assistant/community-catalog/issues/242),
   label submission. Релиз v1.0.0 опубликован (19.12 12:08, latest).
   Дальше: автопроверки комментарием к issue → чтение релиза Claude →
   ревью мейнтейнера. Монитор: /tmp/catalog_watch.log (каждые 15 мин).
   Проверки #242 (12:11): всё ✅ кроме «A licence GitHub recognises: none».
   Фикс: MIT LICENSE в корень публичного репо (20a7f5f), GitHub распознал
   (license: MIT). publish_github.sh: fix — add до diff-проверки (untracked).
   След шаг владельца: Edit → Save у issue (или close+reopen) → реран проверок.
   Реран 12:35: лицензия ✅ mit, но ❌ deps: websockets>=12,<16 clash с сервером
   (пин ==17.4). Фикс: manifest websockets>=14 (cloud.py использует asyncio-API
   websockets.connect+additional_headers — это websockets >=14; в проде .112
   давно работает на 17.4 сервера). Опубликован main с новым манифестом,
   тег v1.0.1 переставлен на него. Релиз v1.0.1 опубликован 12:46, Edit issue
   → реран 12:46: ВСЕ 9 проверок ✅ (license mit, deps websockets>=14 на всех
   3 каналах). Claude reading ПРИДЕРЖАЛ релиз из-за 4 статических бинарников
   station_features (btrcv/squeezelite/alice_ipc_mon/tcpcat — не читаются).
   PR #243 «Admit yandex_bridge» открыт (mergeable: clean) — мерж мейнтейнера
   = принятие. Мониторы: /tmp/catalog_watch.log (issue), /tmp/pr243_watch.log
   (PR, ждёт merged=true). После мержа: убрать drop-in с .112 → ставить из
   Marketplace. Опционально: комментарий автора в #242 с объяснением бинарников.
   Новые версии после принятия: просто GitHub-release — реестр подхватит сам.
4. **После попадания в каталог**: удалить drop-in копию с .112
   (/app/venv/.../providers/yandex_bridge) и поставить провайдер из
   Marketplace (community_providers переживает апдейты MA + auto-update).

## Release notes (черновик для релиза v1.0.0)
MA Yandex Bridge — control Music Assistant players with Yandex Alice
(UДЯ smart home devices, voice search, BT remotes, root-station features).

- Creates a «музыка» device per room in Yandex Smart Home (УДЯ);
  native Alice commands: play/pause, volume, next/prev, channels 1–9,
  «переключи сюда» (move playback to this room), group dissolve/join.
- Voice search through MA providers (Spotify, library): artist/album/
  track/playlist/radio — via the private «раз два» Alice skill or
  local phrases on rooted Yandex stations.
- Multiroom aware: auto-sync groups, universal groups (MA 2.11
  group players), per-room volume limits and time-based volume.
- Status pages on :8888 (settings, dashboard, BT remote, stations manager).
- Requirements: websockets, asyncssh (installed by MA); an external
  cloud relay (author-hosted) connects the bridge to Yandex — no port
  forwarding needed; see README for the setup flow.
