Universal group and reliability fixes.

- Joining players to a universal group now uses the controller API
  (`cmd_set_members`) — fixes the silent «Player has no attribute
  set_members» fallback that prevented Душ/Улица from joining a playing
  group.
- «Переключи сюда» on a player inside a universal group: other members
  are excluded via the group player API (the group session is no longer
  killed), the group queue transfers to the target player, and the
  emptied group is dissolved. Leaving members are stopped (they used to
  resume their own old queues and keep playing).
- Volume-limited groups: an idle universal group is dissolved by a
  scheduler check every minute (paused groups are never touched).
- Tolerates an empty «stations» config without log spam.
