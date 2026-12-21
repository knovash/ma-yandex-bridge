Scope fix for the idle-group scheduler (v1.0.2 reading follow-up).

The scheduler now dissolves ONLY universal groups that the bridge itself
created (tracked in the provider config). Groups the user made themselves
in Music Assistant are never touched, even when idle — addressing the
reading hold of v1.0.2. Paused groups are never dissolved.
