# Release body v1.2.0 (вставить в GitHub Release; тег v1.2.0 на exp/fixes-ugp)

v1.2.0 — unified pause/play semantics (turn on/off music only), group
transfer fixes, BT remote key beep.

## Fixed
- **⏯ on a group member paused the whole multiroom** (case 30.12 07:18).
  While Улица + Гостиная played as a universal group, pressing the BT
  remote play/pause sent a plain player pause — MA pauses the ENTIRE
  group, both rooms went silent. Now the member exits properly: group
  queue is transferred to the remaining players with autoplay, the group
  is removed, the exited player stops — the rest keep playing.
- **MA refused queue transfer while the source was still playing**
  (provider single-stream limit; case 28.12 22:37 container logs:
  "Digitally Imported Streaming Network is already playing on group…").
  music_off now stops the group BEFORE transfer_queue — the transfer
  succeeds and the remaining player resumes instead of losing audio.

## Changed
- **Unified pause/play semantics (owner's rule, 30.12): direct player
  pause/play/stop actions are no longer used.** Every button goes through
  the turn on / turn off music logic:
  - playing → music_off (group-aware exit, queue transfer, stop);
  - idle → «Время-Громкость» preset + music_on v3 (join a playing group /
    own queue / first favorite).
  Covered paths: `toggle_music` / `play_pause` (BT remote, Tasker, HTTP),
  `action=pause`, `action=stop`, `ma_play_pause` (station ma-commands),
  and `do_command instance=pause` (Yandex Alisa toggle buttons).

## Added
- **BT remote key beep from the owner's beep.mp3**: packaged as
  `sounds/beep.wav` and provisioned to `/data/opt/sounds/beep.wav` via
  SERVICE_FILES. Fresh stations had no beep file at all, so key presses
  were silent (Стрит case 29.12); existing stations get it on the next
  BT-feature install.
