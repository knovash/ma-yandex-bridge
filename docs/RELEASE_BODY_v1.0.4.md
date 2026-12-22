# Release body v1.0.4 (вставить в GitHub Release; тег v1.0.4 на main @ 471e08c)

Fix: the idle-group scheduler never dissolved anything (v1.0.3 regression).

The scheduler loop called `dissolve_idle_groups` without the provider
instance, so every tick returned early (`provider=None`) and idle
universal groups created by the bridge were never dissolved. The provider
instance is now passed through; the scope is unchanged (v1.0.3): only
groups the bridge itself created, only when neither the group nor any of
its members is playing or paused.

No other changes.
