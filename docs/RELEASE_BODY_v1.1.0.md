# Release body v1.1.0 (вставить в GitHub Release; тег v1.1.0 на HEAD exp/fixes-ugp / main)

v1.1.0 — Tasker widget overhaul (refresh JSON v2, Tasker pause/stop semantics,
jump_track), music_off autoplay fix, Tasker IP auto-learning, README install guide.

## Tasker widgets — refresh JSON v2
- PLAYERS_PLAY/STOP entries are now "Room - Player - Volume - What's playing"
  (radio/artist/track via the player queue). Lines are cropped to
  `tasker_playlist_crop` (default 50 chars).
- MA groups (auto-named `groupNNNN`) are excluded from the refresh JSON.
- SYNCS is `true` for players playing inside a universal group (not only sync
  slaves) — via `universal_group_playing_for`.
- PLAYLIST is a symmetric window around the playing track: `tasker_playlist_lines`
  up + playing + down (default 3; port of sa_client Utils.linesFromList; the
  window shifts at the playlist edges staying full), long titles cropped.
- New /tasker settings: tasker_delay (1.5s — collect the refresh JSON AFTER MA
  applied the command), tasker_playlist_lines (3), tasker_playlist_crop (50),
  tasker_getplaylist_lines (10 — separate ±N window for explicit get_playlist).

## Tasker integration
- Every widget action (play/pause/toggle_music/next/prev/volume/grouping/
  favorites/spotify/say...) pings Tasker on :1821 with the FULL refresh JSON —
  widgets update straight from the ping body; /cmd responses are not delayed
  (background task), the ping carries its own delay.
- Grouping (set_members/create_group, including voice-initiated) sends the ping.
- pause is added to the Tasker notify list (was missing — widgets never
  learned about pauses).
- Tasker IP is learned from every get_refresh_json request (request.remote):
  :1821 pings follow DHCP address changes, the configured tasker_ip is the
  fallback, and the learned IP is recognized as the "tasker" source in the
  actions journal (no more ⚪ unknown-source rows for widget commands).

## Tasker pause/stop semantics (owner request 28.12)
- play/pause/stop coming FROM Tasker follow the УДЯ on=true/on=false logic:
  play → music_on v3 (time-volume, join playing group, playlist/favorites),
  pause/stop → music_off (leave the universal group + stop).
- Commands from stations and BT remotes keep the plain pause/stop semantics.
- /cmd?action=stop now works (was "ERROR unknown action").

## Added
- jump_track action: `/cmd?action=jump_track&player=…&index=N` jumps to the
  Nth queue position (1-based, matching get_playlist rows) and fires the
  Tasker refresh.
- README: Tasker widgets installation guide — TaskerNet project link
  (music_assistant) + the project file tasker/music_assistant.prj.xml.

## Fixed
- music_off with one remaining universal-group member: the group queue is
  transferred to the remaining player WITH auto-play — it kept the queue
  loaded but paused and went silent after the group dissolve (case 28.12
  06:54, HomePod1/Гостиная).
- /tasker page: PLAYLIST symmetric window + crop settings added; MA groups
  (groupNNNN) excluded from PLAYERS_PLAY/STOP (case 28.12: "group5052").

## Tasker project variables renamed (no logic changes)
SERVER2→SERVER_BRIDGE, SERVER→SERVER_LMS, SERVER_IP→SERVER_LMS_IP,
SERVER2_IP→SERVER_BRIDGE_IP, TOKENMA→TOKEN_MA (%SERVERS untouched).
After importing the project: run "Settings default" / "Set IP" once —
the renamed globals start empty. Legacy %TASKERIP/%PLAYLISTLINES and the
`taskerip=`/`value=` request parameters are ignored by the bridge now.
