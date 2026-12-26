#!/bin/sh
# bt-agent-supervisor.sh v1 — персистентный default-agent NoInputNoOutput для
# сопряжения BT-пультов (Just Works / SMP-подтверждение).
#
# Без зарегистрированного агента bluetoothd отклоняет MGMT User Confirmation
# («new_auth() No agent available») и pair падает с AuthenticationFailed /
# SMP «Passkey entry failed» — кейс Стрита .105 26.12: entware BlueZ 5.87,
# все pair-попытки (G20SPRO и BPR2S) падали до установки супервизора.
#
# Почему супервизор: демон entware bluetoothd рестартится (bt-listeners-start,
# bt-connect 0a при расхождении конфигов) — регистрации агентов при этом
# теряются. Супервизор следит за PID демона и перерегистрирует default-agent
# в течение ~3с после смены PID. bluetoothctl внутри цикла тоже перезапускается,
# если убит (bt-connect/bt-listeners-start делают killall bluetoothctl).
while :; do
  { echo agent NoInputNoOutput; echo agent on; echo default-agent; sleep 3600; } | \
    /opt/bin/bluetoothctl >/tmp/bt-agent.out 2>&1 &
  AG=$!
  DP=$(ps | awk '/opt[.]bin[.]bluetoot[h]d/{print $1}' | head -1)
  while :; do
    sleep 2
    kill -0 $AG 2>/dev/null || break
    NP=$(ps | awk '/opt[.]bin[.]bluetoot[h]d/{print $1}' | head -1)
    [ -n "$NP" ] && [ "$NP" != "$DP" ] && break
  done
  kill -9 $AG 2>/dev/null
  sleep 1
done
