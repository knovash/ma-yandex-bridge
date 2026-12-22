# Release body v1.0.4 (вставить в GitHub Release; тег v1.0.4 на main HEAD)

v1.0.4 — scheduler rework, multiroom channel UX, /requests command journal,
"что играет" fixes and Settings page rework.

## Fixed
- Idle-group scheduler never dissolved anything (v1.0.3 regression): the loop
  called `dissolve_idle_groups` without the provider instance, so every tick
  returned early (`provider=None`).
- "Включи музыку" could fail with an empty queue after a group was dissolved:
  before removing an idle group its queue is now returned to the first member,
  so the music source survives the dissolve.
- Scheduler no longer kills freshly created groups: a group is dissolved only
  after 2 consecutive idle ticks (~2 min) — protects slow AirPlay session
  starts and short pauses (case 22.12 18:03: a group was killed on the 57th
  second while AirPlay was re-establishing the session after a PTP failure).

## Changed (owner decisions 22.12)
- Scheduler scope: dissolves ANY idle universal group — not only groups the
  bridge created, but also ones assembled manually in the MA UI. Paused counts
  as not playing (the v1.0.3 pause protection is intentionally dropped).
- Channel switching on a NON-playing player: if anything else is playing, the
  channel command is applied to the first found playing player (or its
  universal group) instead of the idle room — MA cannot run the same radio
  stream twice, so the old path failed with "already playing".
- Universal groups created by the bridge are named `group` + 4 random digits
  instead of "Player A + Player B".

## "Что играет" report
- Universal group names are no longer announced — only real players (group
  members individually / solo players).
- Co-members of the group the asked player plays in are always announced in
  "еще играет" (their label/state is taken from the group queue — a member has
  no own queue), and the "same track" dedup no longer suppresses them.

## /requests journal
- Every plugin → MA command is logged (➡️ MA) with its execution result, plus
  a second line with the REST API request: `POST /api/<endpoint> -d {payload}`.

## Settings page
- Toggles moved out of the "Плееры MA" block: Время-Громкость toggle sits in
  the "окно, мин" row, Piper got its own row under "Чистить очередь",
  Universal Group Player status moved under Cookies.

## Docs
- README: Marketplace install first; features restructured (Возможности /
  Для root Ястанций / TODO).
