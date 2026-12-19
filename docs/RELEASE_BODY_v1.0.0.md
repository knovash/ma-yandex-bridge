# Заголовок релиза
MA Yandex Bridge v1.0.0

# Тело релиза (вставить в описание; станет «What's new» в Marketplace)
Control Music Assistant players with Yandex Alice: УДЯ smart-home devices,
voice search, BT remotes, root-station features.

- Creates a «музыка» device per room in Yandex Smart Home (УДЯ). Native Alice
  commands: play/pause, volume, next/prev, channels 1–9, «переключи сюда»
  (move playback to this room), «отдельно/вместе» (group dissolve/join).
- Voice search through MA providers (Spotify, local library): artist / album /
  track / playlist / radio — via the private «раз два» Alice skill or via
  local phrases on rooted Yandex stations.
- Multiroom aware: sync groups, MA 2.11 universal group players (group_members),
  per-room volume limits, time-of-day volume.
- Status pages on port 8888: settings, HA dashboard, BT remote layout,
  root-station manager, command table.
- Answer «what's playing» with the real Alice voice (cloud TTS scenario).

**Install**
- Music Assistant → Settings → Providers → Add provider → **Marketplace** tab
  (after the community-catalog submission is merged), or
- From this repo: `CONTAINER=<name> ./install.sh`

Provider folder: `yandex_bridge/` (community-catalog compatible layout).
Requires `websockets` and `asyncssh` (installed by MA). Uses the author-hosted
cloud relay to reach Yandex — no port forwarding needed; setup guide in README.
