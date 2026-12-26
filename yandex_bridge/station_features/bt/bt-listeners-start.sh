#!/bin/sh
# bt-listeners-start.sh v7 — поднять BT-стек и слушателей пультов (идемпотентно).
# ВАЖНО: НЕ трогает вендорский D-Bus, bluealsa, maind — Алиса продолжает работать.
# Читает /data/opt/bt.conf (ROOM-ONLY, v4):
#   server <ip[:port]>   — bridge sa_client (дефолт зашит в btkeys-grab.sh)
#   default <room>       — комната по умолчанию (для новых пультов bt-connect)
#   <uniq-mac> <room>    — по слушателю на пульт; ПЛЕЕР НЕ ХРАНИМ: sa_client
#                          сам резолвит LMS-плеер комнаты (/players на сервере).
#                          Старый формат «uniq <player> <room>» тоже читается
#                          (последнее слово строки = комната).
# v7: персистентный default-agent NoInputNoOutput (bt-agent-supervisor.sh):
# SMP User Confirmation без агента отклоняется → pair = AuthenticationFailed
# («Passkey entry failed», кейс Стрита .105 26.12). Супервизор переживает
# рестарты демона (bt-connect 0a): смена PID → перерегистрация за ~3с.
# v6: честный финал при нуле спаренных пультов — стек поднят (dbus+bluetoothd),
#     слушателей нет: «старт» фичи без единого пульта теперь легитимный сценарий
#     (статус моста считает его «работает» по живому bluetoothd -n -E).
# v5: СИНХРОНИЗАЦИЯ bt.conf с реальными бондами — бонд есть в хранилище BT,
#     а строка в bt.conf потерялась (кейс Гостиной 18.12: переустановка фичи
#     затёрла строку) → дописываем «MAC <default room>», иначе слушателя
#     пульту не будет.
# v3: kill-паттерны матчат ОБЕ эпохи имён (btkeys-grab и btkeys-listener) + супервизоры
#     (иначе дубли супервизоров/драка за EVIOCGRAB); демон под супервизором (упал —
#     поднимется через 5с) и БЕЗ -d (лог не растёт); D-Bus не поднялся — честный отказ.
CONF=/data/opt/bt.conf

# гасим старые слушатели + супервизоры + демон (обе эпохи имён)
for p in $(ps | grep -E "btke[y]s-(grab|listener)[.]sh|btke[y]s[.]sh|btrc[v]|bluetooth[d] " | awk '{print $1}'); do
  kill -9 $p 2>/dev/null
done
killall -9 bluetoothd bluetoothctl 2>/dev/null
sleep 1

# трим лога демона (старый -d-режим оставлял сотни КБ)
[ -f /tmp/bt-boot.log ] && [ "$(wc -c < /tmp/bt-boot.log)" -gt 262144 ] && \
  { tail -c 131072 /tmp/bt-boot.log > /tmp/bt-boot.log.t 2>/dev/null && mv /tmp/bt-boot.log.t /tmp/bt-boot.log; }

# Entware D-Bus (свой сокет /opt/var/run/dbus; вендорский /var/run/dbus НЕ трогаем!)
if ! ps | grep -v grep | grep -q "opt/bin/dbus-daemo[n]"; then
  rm -f /opt/var/run/dbus/dbus.pid /opt/var/run/dbus/system_bus_socket
  setsid sh -c "setsid /opt/bin/dbus-daemon --system </dev/null >/dev/null 2>&1 &" >/dev/null 2>&1
  sleep 2
fi
if ! ls /opt/var/run/dbus/system_bus_socket >/dev/null 2>&1; then
  echo "ОШИБКА: Entware D-Bus не поднялся (/opt/var/run/dbus) — стек не стартует"
  exit 1
fi

# адаптер + демон под супервизором (упал — поднимется через 5с)
hciconfig hci0 down 2>/dev/null; sleep 1; hciconfig hci0 up 2>/dev/null; sleep 1
setsid sh -c "while :; do /opt/bin/bluetoothd -n -E -p input,hog </dev/null >>/tmp/bt-boot.log 2>&1; sleep 5; done" </dev/null >/dev/null 2>&1 &
sleep 4

# v5: бонды хранилища → строки bt.conf (если строки нет — дописываем)
# каталоги те же, что читает BT_BONDS в статусе моста
DEFAULT_ROOM=$(sed -n 's/^default //p' "$CONF" 2>/dev/null | head -1)
for D in /opt/var/lib/bluetooth/*/ /data/opt/bluetooth/*/ /data/bluez_data/lib/bluetooth/*/; do
  [ -d "$D" ] || continue
  for M in $(ls "$D" 2>/dev/null | grep -E '^[0-9A-F:]{17}$'); do
    U=$(echo "$M" | tr '[:upper:]' '[:lower:]')
    grep -qi "^$U" "$CONF" 2>/dev/null || \
      { printf '%s %s\n' "$U" "${DEFAULT_ROOM:-Гостиная}" >> "$CONF"; \
        echo "  восстановлена строка $U → ${DEFAULT_ROOM:-Гостиная}"; }
  done
done

# слушатели по конфигу (по одному на uniq)
echo "стек поднят, слушатели:"
# dedup по uniq (мусор/дубли не плодят слушателей) + мульти-word плеер:
# последнее слово строки — комната, середина — плеер (как bt-connect v6)
grep -v '^#' "$CONF" 2>/dev/null | awk 'NF>=2 && $1!="server" && $1!="default" && !s[$1]++' \
| while read -r u rest; do
  # ROOM-ONLY: последняя лексема строки = комната (плеер не храним, старый формат
  # «uniq <player> <room>» — тоже ок: берём последнее слово)
  r=$(printf '%s\n' "$rest" | awk '{print $NF}')
  case "$u" in server|default|'') continue ;; esac
  setsid sh -c "while :; do /data/opt/bin/btkeys-grab.sh $u '$r' >> /tmp/btkeys.err 2>&1; sleep 3; done" </dev/null >/dev/null 2>&1 &
  echo "  $u → комната $r (плеер резолвит sa_client)"
done
sleep 2
N=$(grep -v '^#' "$CONF" 2>/dev/null | awk 'NF>=2 && $1!="server" && $1!="default" && !s[$1]++' | wc -l)
if [ "${N:-0}" -gt 0 ]; then
  echo "готово: слушателей $N. Новый пульт: /data/opt/bin/bt-connect.sh. Проверка: ps | grep btrcv"
else
  echo "готово: стек работает, спаренных пультов 0 — подключите пульт (/data/opt/bin/bt-connect.sh), слушатель появится после сопряжения"
fi

# v7: default-agent для pair (идемпотентно; killall bluetoothctl выше агента
# снимает — супервизор перезапустит его сам в течение ~2с)
if ! ps | grep -v grep | grep -q 'bt-agent-superviso[r]'; then
  setsid sh -c 'setsid sh /data/opt/bin/bt-agent-supervisor.sh </dev/null >/dev/null 2>&1 &' >/dev/null 2>&1
  echo "агент: супервизор default-agent запущен"
fi

