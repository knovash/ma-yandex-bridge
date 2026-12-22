# Release body v1.0.4 (вставить в GitHub Release; тег v1.0.4 на main @ 490615d)

Scheduler rework: dissolve ALL idle universal groups — safely.

- Fix: the idle-group scheduler never dissolved anything (v1.0.3 regression) —
  the loop called `dissolve_idle_groups` without the provider instance, so every
  tick returned early (`provider=None`). The provider instance is now passed through.
- Scope change (owner decision 22.12): the scheduler now dissolves ANY universal
  group that is not playing — including groups the user assembled manually in the
  MA UI. v1.0.3 only touched groups tracked in the bridge registry.
- Grace period: a group is dissolved only after 2 consecutive idle ticks
  (~2 min), protecting slow AirPlay session starts and short pauses
  (case 22.12 18:03 — a freshly created group was killed on the 57th second
  while AirPlay was re-establishing the session after a PTP failure).
- Queue rescue: before removing the group, its queue is transferred back to
  the first member, so the music source is not lost with the group
  (case 22.12: the source queue moved into the group and vanished with it →
  the next "включи музыку" had nothing to resume).
- "Not playing" means neither the group nor any of its members is currently
  playing. Paused counts as not playing: a paused group is dissolved too
  (the v1.0.3 pause protection is intentionally dropped).
- Tick interval is unchanged (60 s). The tick is skipped while a bridge command
  is running, so the scheduler never tears a group down mid-switch.

No other changes.
