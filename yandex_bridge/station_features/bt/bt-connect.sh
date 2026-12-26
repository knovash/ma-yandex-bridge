#!/bin/sh
# bt-connect.sh (v9) — подключение BT-пульта к Лайту.
# v9.4.20: 0c — супервизор default-agent (bt-agent-supervisor.sh): без агента
#          MGMT User Confirmation отклоняется → pair AuthenticationFailed
#          («Passkey entry failed», кейс Стрита .105 26.12, entware 5.87);
#          вендорский raise вынесен из entware-ветки (был мёртвым кодом).
# Использование:
#   bt-connect.sh                — АВТООПРЕДЕЛЕНИЕ: подключит пульт, который сейчас
#                                  в режиме паринга (мигает LED); BT_WAIT=120 $0 — дольше
#   bt-connect.sh <MAC> [player] [room] — подключить конкретный пульт
# v5: шаг 0a — САМ доводит конфиги BlueZ до эталона .115 (input.conf: UserspaceHID/
#     LEAutoSecurity/ClassicBondedOnly/IdleTimeout; main.conf: ControllerMode=dual,
#     TemporaryTimeout=0, Experimental, [GATT] Cache=off) + рестарт стека — БЕЗ них
#     BLE HID-пары падают, а временное устройство выпадает из кэша («not available»);
#     PAIR — до 3 попыток с видимым выводом (лог /tmp/bt-pair.log), между попытками
#     чистка кэша/бонда (лечит AlreadyExists/старый LTK) и повторный скан.
# v6: DISCOVERY видит ВСЕ типы рекламы: scan on (LE + классика BR/EDR — новая
#     ревизия G20SPRO рекламируется ТОЛЬКО именем по классике, v5 со scan le её
#     не видел вообще); авто-матчинг: 1) UUID HID 0x1812 в LE-рекламе (BLE HID),
#     2) ИМЯ пульта («Device MAC Имя» — G20*/Remote*/BPR*; имя с пробелом тоже
#     матчится), 3) KNOWN MAC. Дефолт окна 60с. ВАЖНО: G20SPRO меняет MAC после
#     полного сброса (68:1F:B4:2F:BA:D4 → DD:47:C4:A4:60:78) — MAC в KNOWN
#     протухает, имя — нет. Xiaomi RC в имя-матчинг НЕ включён: не парится на
#     ядре 4.9 Лайта (SMP/SC, см. lite-bt.md 24.11).
# v7: ПРАВИЛО «один пульт на Лайт» (04.12): после успеха (бип) гасим ДРУГИЕ
#     пульты ЭТОЙ станции — бонды (3 хранилища), их слушатели, btmgmt, uniq-строки
#     bt.conf. Маркер /tmp/btc-page.done («ok»/«fail»): по нему страница /stations
#     (GET ?btpoll=ip) ловит момент бипа и обновляется сама; стирается в начале
#     каждого запуска.
# v9: ЗВУК ding (23.12): при старте КАЖДОЙ попытки поиска (каждый 5-сек скан —
#     слышно, что окно паринга активно) и при успехе (вместо длинного бипа).
#     mp3 станция не играет (только aplay/wav) → ding.wav кладётся в
#     /data/btremote/ding.wav ПУШЕМ станции (stations.py, установка BT-фичи);
#     файла нет — старые бипы (beep_long/beep.wav) как раньше.
#     v9.3.3: все aplay — со сторожем (timeout на станции нет; зависший aplay
#     держал ALSA: пропадал success-звук, DONE не писался, поиск «вечный»).
#     v9.4 (владелец 24.12: «ограничить время поиска 1 минутой»): стена поиска
#     WAIT — по ЧАСАМ, не по квантам n+=5 (итерация скана тянёт и 8-10с, квантовый
#     счётчик растягивал «60с» до ~2 мин); плюс ГЛОБАЛЬНЫЙ СТОРОЖ прогона
#     RUN_MAX=180с — по истечении пишет fail в маркер и снимает прогон, страница
#     /stations гарантированно дожидается конца. Сторож не трогает маркер НОВОГО
#     прогона (kill -0 $$) и обезвреживается, как только найден узел (success).
# v4: НЕ убивает чужие tail; whitelist ядра после trust; дедуп супервизоров.
# Пульты владельца (MAC):
#   G20S PRO   69:98:98:23:A7:1D   паринг: OK+Return 3-5с
#   ATV3       54:03:84:E2:39:1F   паринг: OK+Vol- 3-5с (сброс: OK+Vol- 15с)
#   Xiaomi RC  44:28:A3:9B:EA:B2   паринг: Home+Menu 3-5с (сброс: 10-15с)
#                                  ⚠ исторически НЕ BLE-парился на этом стеке
#                                  (см. lite-bt.md): рабочие пульты — G20S/ATV3
#   BPR2S      C4:2E:C3:E1:F9:C4   паринг: OK+Vol- (или OK+Return)
#   G20SPRO    DD:47:C4:A4:60:78   НОВАЯ ревизия (до полного сброса была
#                                  68:1F:B4:2F:BA:D4 — MAC МЕНЯЕТСЯ при сбросе!);
#                                  рекламируется классикой только именем;
#                                  паринг: OK+Return 3-5с
BCTL=/opt/bin/bluetoothctl
CONF=/data/opt/bt.conf
CFGDIR=/opt/etc/bluetooth
MAC="${1:-}"
ROOM="${2:-}"   # v4: плеер не указываем — только комната (sa_client резолвит)
# v9.1: защита от «комнаты в слоте MAC» (страница раньше звала
# bt-connect.sh 'Гараж'): первый аргумент без вида MAC — это комната
case "$MAC" in
  *[!0-9A-Fa-f:]*) ROOM="${ROOM:-$MAC}"; MAC="" ;;
esac
# дефолты плеера/комнаты — из bt.conf (строка "default <player> <room>")
if [ -f "$CONF" ]; then
  # ROOM-ONLY: default-строка = «default <room>»; понимаем и старый формат
  # «default <player> <room>» — последнее слово = комната
  DEF=$(grep -E '^default ' "$CONF" | head -1 | sed 's/^default //')
  [ -z "$ROOM" ] && ROOM=$(printf '%s\n' "$DEF" | awk '{print $NF}')
fi
WAIT="${BT_WAIT:-60}"
SCAN=/tmp/bt-scan.out
DONE=/tmp/btc-page.done
rm -f "$DONE"
# v9.4: ГЛОБАЛЬНЫЙ СТОРОЖ ПРОГОНА. Все bluetoothctl-вызовы уже под сторожами,
# но подвиснуть может и не-сеть (hciconfig на клине UART-чипа и т.п.) — тогда
# маркер не пишется вовсе и страница поллит до своего капа. Через RUN_MAX секунд:
# 1) прогон ещё жив (kill -0 $$)? — если его уже убил новый клик «подключить
#    пульт», молча выходим: СВОЙ fail в чужой (новый) маркер не пишем;
# 2) пишем fail и снимаем прогон ( leftover-скан добьёт killall следующего прогона).
RUN_MAX="${BT_RUN_MAX:-180}"
( sleep "$RUN_MAX"; kill -0 $$ 2>/dev/null || exit 0; \
  echo fail > "$DONE" 2>/dev/null; rm -f /tmp/btc-phase 2>/dev/null; kill -9 $$ 2>/dev/null ) >/dev/null 2>&1 &
WDOG=$!
# v9.3.3: застрявший aplay от прошлого прогона (ALSA-устройство занято —
# timeout(1) на станции нет, висит вечно, State S/D) держал pcm: success
# отыгрывался МОЛЧА, а следующий прогон снова натыкался на него. Снимаем
# всех aplay (kill -9; killall-TERM ненадёжен), музыка станции не через aplay.
for P in $(pidof aplay 2>/dev/null); do kill -9 $P 2>/dev/null; done
# v9.3.4: висящий bluetoothctl от прошлого прогона (connect БЕЗ timeout может
# висеть вечно — 19:22 и 19:46 .113) — новый прогон обязан его снять
killall -9 bluetoothctl 2>/dev/null
# v9: звук ding — ТОЛЬКО локальный /data/btremote/ding.wav, доставленный
# пуш-механизмом станции (stations.py пушит его вместе с файлами BT-фичи из
# репо). Никакого скачивания с моста здесь нет и не нужно.
SND=/data/btremote/ding.wav
KNOWN="69:98:98:23:A7:1D 54:03:84:E2:39:1F 44:28:A3:9B:EA:B2 C4:2E:C3:E1:F9:C4 DD:47:C4:A4:60:78"
log(){ echo "[$(date +%H:%M:%S)] $*"; }
clean(){ sed 's/\x1b\[[0-9;]*m//g' "$SCAN" 2>/dev/null; }
findnode(){
  awk -v u="Uniq=$UNIQ" 'BEGIN{RS=""} $0 ~ u {n=split($0,L,"\n"); for(i=1;i<=n;i++) if(L[i] ~ /Handlers=/){m=split(L[i],H," "); for(j=1;j<=m;j++) if(H[j] ~ /^event/){print H[j]; exit}}}' /proc/bus/input/devices
}
killpat(){ for p in $(ps | grep -E "$1" | awk '{print $1}'); do kill -9 $p 2>/dev/null; done; }
# v9: ding — локальный /data/btremote/ding.wav (доставлен пушем BT-фичи),
# aplay в фоне; играющий aplay не плодим (как beep() в btkeys-grab).
# 0 = звук есть/сыграет, 1 = фоллбек на бип.
# v9.3.3: aplay в фоне со СТОРОЖЕМ 3с. На станции нет timeout(1), и aplay,
# наткнувшись на занятое ALSA-устройство, висит ВЕЧНО: застрявший фоновый
# ding становился зомби (держал pcm — все дальнейшие звуки молчали; PCB
# ding.wav переживал kill прогона — кейс 23.12, Спальня .113).
# v9.4.12: snd_play — играем звук через default (dmix, сосуществует с Алисой);
# при зависании (ALSA-клинч: dmix-«владелец» hw убит kill -9 → клики висят в
# PREPARED, hw_ptr=0 — кейс Гараж 24.12 23:19: все звуки молчали, лечилось
# рестартом maind --mediad) — fallback на plughw:0,0 напрямую. aplay всегда
# со сторожем (timeout на станции нет). $1=file $2=сек сторожа (дефолт 5)
snd_play(){
  F="$1"; T="${2:-5}"
  [ -s "$F" ] || return 1
  for P in $(pidof aplay 2>/dev/null); do kill -9 $P 2>/dev/null; done
  aplay -q "$F" >/dev/null 2>&1 &
  AP=$!
  ( sleep "$T"; kill -9 $AP 2>/dev/null ) >/dev/null 2>&1 &
  wait $AP 2>/dev/null; W=$?
  if [ "$W" = 0 ]; then
    log "snd_play: $F default exit=0"
    return 0
  fi
  log "snd_play: default hang (exit=$W) — fallback plughw:0,0"
  aplay -D plughw:0,0 -q "$F" >/dev/null 2>&1 &
  AP=$!
  ( sleep "$T"; kill -9 $AP 2>/dev/null ) >/dev/null 2>&1 &
  wait $AP 2>/dev/null; W=$?
  log "snd_play: plughw exit=$W"
  return $W
}

# v9.4.10: мелодия ошибки «пульт не найден» (Terran Error → /data/btremote/
# fail.wav, пушится с BT-фичей; нет файла — тихий fail, маркер всё равно
# обновит страницу). Звучит на ВСЕХ fail-выходах: пульт не найден (exit 1),
# пара не прошла за 3 попытки (exit 2), узел не появился (exit 3).
fail_snd(){
  snd_play /data/btremote/fail.wav 6
  return 0
}

# ding поиска — начало каждой попытки скана. v9.4.14: ФОНОВЫЙ режим —
# snd_play (v9.4.12) ждёт окончания файла (2.37с) и растягивал интервал
# ding'ов с ~6-7с до ~9с (владелец заметил 25.12: «интервал стал дольше»);
# здесь важен темп, а не гарантия доставки — играем в фон и сразу сканим
ding(){
  [ -s "$SND" ] || return 1
  for P in $(pidof aplay 2>/dev/null); do kill -9 $P 2>/dev/null; done
  aplay -q "$SND" >/dev/null 2>&1 &
  return 0
}

# v9.4.18: детект стека — Entware (/opt/bin, Лайты: bluez 5.87, HOG через entware-демон) или ВЕНДОРСКИЙ BlueZ >=5.8x с нативным HOG (Стрит .105 armv7: /usr/libexec/bluetooth/bluetoothd 5.83 + S40bluetoothd + /usr/bin/bluetoothctl). На вендорском стеке 0a/0/entware-демон не трогаем (конфиги и демон — родные, квазару org.bluez отдаём вендорскому демону — конфликт с Алисой исключён), поиск/pair/connect через вендорский bluetoothctl.
if [ -x /opt/bin/bluetoothctl ]; then STACK=entware; BCTL=/opt/bin/bluetoothctl; BTMGMT=/opt/bin/btmgmt; else STACK=vendor; BCTL=/usr/bin/bluetoothctl; BTMGMT=/usr/bin/btmgmt; fi
log "стек: $STACK"
if [ "$STACK" = entware ]; then
# --- 0a: конфиги BlueZ до эталона (БЕЗ них BLE HID-пары падают) ---
CFGFIX=0
grep -q '^UserspaceHID = true' $CFGDIR/input.conf 2>/dev/null || CFGFIX=1
grep -q '^LEAutoSecurity = true' $CFGDIR/input.conf 2>/dev/null || CFGFIX=1
grep -q '^ControllerMode = dual' $CFGDIR/main.conf 2>/dev/null || CFGFIX=1
grep -q '^TemporaryTimeout = 0' $CFGDIR/main.conf 2>/dev/null || CFGFIX=1
if [ "$CFGFIX" = 1 ]; then
  log "0a. довожу конфиги BlueZ до эталона .115 (BLE HID-пары) + рестарт стека"
  mkdir -p $CFGDIR
  printf '[General]\nUserspaceHID = true\nLEAutoSecurity = true\nClassicBondedOnly = false\nIdleTimeout = 0\n' > $CFGDIR/input.conf
  printf '[General]\nControllerMode = dual\nTemporaryTimeout = 0\nExperimental = true\nKernelExperimental = true\nPrivacy = device\n\n[GATT]\nCache = off\n' > $CFGDIR/main.conf
  sh /data/opt/bin/bt-listeners-start.sh
  sleep 3
else
  log "0a. конфиги BlueZ уже эталонные ✓"
fi

log "0. проверяю стек (Entware bluetoothd)"
if ! ps | grep -v grep | grep -q "opt/bin/bluetooth[d].*input,hog"; then
  log "   поднимаю: гашу старый демон+его супервизор, power-cycle, новый под супервизором"
  killpat "bluetooth[d] "
  killall -9 bluetoothd bluetoothctl 2>/dev/null
  sleep 1; hciconfig hci0 down 2>/dev/null; sleep 1; hciconfig hci0 up 2>/dev/null; sleep 1
  setsid sh -c "while :; do /opt/bin/bluetoothd -n -E -p input,hog </dev/null >>/tmp/bt-connect.log 2>&1; sleep 5; done" </dev/null >/dev/null 2>&1 &
  sleep 4
fi
# v9.4.20: персистентный default-agent NoInputNoOutput — MGMT User Confirmation
# без агента отклоняется → pair = AuthenticationFailed («Passkey entry failed»,
# кейс Стрита .105 26.12). Идемпотентно; супервизор переживает рестарт демона
# (0a выше): перерегистрирует default-agent за ~3с — до начала pair-цикла.
if ! ps | grep -v grep | grep -q 'bt-agent-superviso[r]'; then
  log "0c. запускаю супервизор default-agent (SMP-подтверждение Just Works)"
  setsid sh -c 'setsid sh /data/opt/bin/bt-agent-supervisor.sh </dev/null >/dev/null 2>&1 &' >/dev/null 2>&1
  sleep 3
fi
fi

# v9.4.20: вендорский raise — был ВНУТРИ entware-ветки (мёртвый код: на
# вендорном стеке не выполнялся никогда). Вынесен наружу: S40bluetoothd start.
if [ "$STACK" = vendor ]; then
  log "вендорский стек — проверяю/поднимаю bluetoothd (S40)"
  ps | grep -v grep | grep -q "/usr/libexec/bluetoot[h]d" || { /etc/init.d/S40bluetoothd start >/dev/null 2>&1 || true; sleep 2; }
fi

# 0b. v9.3.2: bonded пульт станции (правило «один пульт на Лайт»). Connected-
# пульт не advertising, а спящий (G20S рвёт линк через пару минут неактивности)
# не виден и в скане: без этого шага скрипт пикал весь WAIT и падал в fail
# БЕЗ success-звука (кейс 23.12, Спальня .113). Directed-connect глубокий сон
# не будит — будит НАЖАТИЕ ЛЮБОЙ КНОПКИ: пульт сам реконнектится по whitelist
# ядра. Поэтому: bonded есть → фоновая connect-попытка + в цикле скана ловим
# появление линка bonded-пульта → success без pair и без комбо.
ADAPTER0=$(hciconfig hci0 2>/dev/null | grep -oE '[0-9A-F:]{17}' | head -1)
# v9.4.1: бонды ищем во ВСЕХ трёх хранилищах (как bt-listeners-start v5) —
# кейс 24.12 Гараж .132: бонд G20SPRO лежал в /opt/var/lib/bluetooth, шаг 0b
# читал только /data/opt/bluetooth → быстрый путь «пульт уже ваш» не срабатывал,
# каждый клик гонял полный поиск и ловил ЧУЖОЙ рекламный пульт в скане
BONDS=$(for D in /opt/var/lib/bluetooth/*/ /data/opt/bluetooth/*/ /data/bluez_data/lib/bluetooth/*/; do ls "$D" 2>/dev/null; done | grep -E '^[0-9A-F:]{17}$' | sort -u)
if [ -z "$MAC" ] && [ -n "$BONDS" ]; then
  # v9.4.3 (владелец 24.12: «останавливать если пульт подключен»): bonded пульт
  # УЖЕ подключён и слушатель жив → ТИХИЙ мгновенный выход: маркер ok для
  # страницы, БЕЗ поисков, pair-попыток, success-бипов и рестарта слушателя
  # (кейс Гараж .132: клики каждые ~20с перезапускали слушателя и звучали
  # success-звуком — владелец принимал его за «пик поиска»)
  for B in $BONDS; do
    INFOB=$($BCTL info "$B" 2>/dev/null | sed 's/\x1b\[[0-9;]*m//g')
    printf '%s\n' "$INFOB" | grep -q 'Connected: yes' || continue
    printf '%s\n' "$INFOB" | grep -q 'Paired: yes' || continue
    UNIQB=$(echo "$B" | tr 'A-Z' 'a-z')
    if ps | grep -v grep | grep -q "btrc[v] $UNIQB"; then
      log "0b. bonded пульт $B уже подключён, слушатель работает — выхожу, поиск не нужен"
      # v9.4.5: короткий success-бип как подтверждение «пульт на месте» —
      # полностью тихий выход сбивал с толку («нажал — а звука нет», кейс
      # Гараж 24.12); ОДИН звук, это не цикл поиска
      for SNDF in /data/btremote/success.wav /data/btremote/ding.wav \
                  /data/opt/sounds/beep.wav; do
        [ -s "$SNDF" ] || continue
        for P in $(pidof aplay 2>/dev/null); do kill -9 $P 2>/dev/null; done
        aplay -q "$SNDF" >/dev/null 2>&1 &
        AP=$!
        ( sleep 4; kill -9 $AP 2>/dev/null ) >/dev/null 2>&1 &
        wait $AP 2>/dev/null
        break
      done
      echo ok > "$DONE"
      exit 0
    fi
  done
  log "0b. на станции bonded пульт $BONDS: если он ваш — ПОЩЁЛКАЙТЕ КНОПКАМИ (success без комбо); если подключаете НОВЫЙ — комбо паринга"
  # v9.3.5: сторож 6с (--timeout у bluetoothctl только для scan — connect
  # игнорирует и висит вечно; фоновый висящий снимет killall следующего прогона)
  $BCTL --agent NoInputNoOutput connect "$BONDS" >/dev/null 2>&1 &
  CB=$!
  ( sleep 6; kill -9 $CB 2>/dev/null ) >/dev/null 2>&1 &
fi
# v9.3.6: быстрый путь только при РЕАЛЬНОМ runtime-состоянии (Connected+Paired):
# после kill -9 висящих прогонов случался рассинхрон «файл бонда жив — runtime
# Paired: no»: линк без ключей HOG не поднимает, узла нет → нужен PAIR заново
INFO0=$($BCTL info "$MAC" 2>/dev/null | sed 's/\x1b\[[0-9;]*m//g')
if [ -n "$MAC" ] && printf '%s\n' "$INFO0" | grep -q 'Connected: yes' && printf '%s\n' "$INFO0" | grep -q 'Paired: yes'; then
  ADAPTER="$ADAPTER0"
  NAME=$(grep '^Name=' "/data/opt/bluetooth/$ADAPTER/$MAC/info" 2>/dev/null | cut -d= -f2)
  log "0b. пульт уже подключён к станции: ${NAME:-пульт} ($MAC) — pair/поиск пропускаю, сразу success"
  BONDED=1
  PAIRED=1
  UNIQ=$(echo "$MAC" | tr 'A-Z' 'a-z')
else
  MAC=""   # bonded не проснулся/не единственный — ищем пульт сканом заново
log "1. ищу пульт (${WAIT}с, серия пятисекундных сканов LE+классика) — ЖМИТЕ КОМБО ПАРИНГА!"
rm -f $SCAN
FOUND=""
n=0
T0=$(date +%s)   # v9.4: стена поиска по часам (wall clock), не по квантам
# v9.3.3: пре-чек ДО первого пика: bonded пульт уже подключён (линк жив) →
# success сразу, поиск/пики не стартуют вовсе (запрос владельца: «определять,
# что пульт уже подключился, и останавливать поиск»)
if [ -z "$MAC" ] && [ -n "$BONDS" ]; then
  for B in $BONDS; do
    $BCTL info "$B" 2>/dev/null | sed 's/\x1b\[[0-9;]*m//g' | grep -q 'Connected: yes' && { FOUND="$B"; break; }
  done
fi
if [ -z "$FOUND" ]; then
while [ $n -lt "$WAIT" ]; do
  ding   # v9: звук начала КАЖДОЙ попытки поиска (слышно, что окно активно)
  $BCTL --timeout 5 scan on > $SCAN 2>&1
  # v9.3.2: bonded пульт проснулся от нажатия кнопки (whitelist-реконнект) —
  # в скане его нет, но линк появляется: это тоже success
  if [ -z "$MAC" ] && [ -n "$BONDS" ]; then
    for B in $BONDS; do
      $BCTL info "$B" 2>/dev/null | sed 's/\x1b\[[0-9;]*m//g' | grep -q 'Connected: yes' && { FOUND="$B"; break; }
    done
  fi
  [ -n "$FOUND" ] && break
  if [ -n "$MAC" ]; then
    clean | grep -q "$MAC" && { FOUND="$MAC"; break; }
  else
    # 1) UUID HID в LE-рекламе (BLE HID: G20S PRO, ATV3, BPR2S…)
    F1=$(clean | grep "00001812-0000-1000-8000-00805f9b34fb" | grep -oE "[0-9A-F:]{17}" | head -1)
    [ -n "$F1" ] && { FOUND="$F1"; break; }
    # 2) ИМЯ пульта в рекламе (G20*/Remote*/BPR*; «Device MAC Имя», имя может
    #    быть с пробелом — новая ревизия G20SPRO рекламируется так по классике)
    F2=$(clean | grep -E 'Device [0-9A-F:]{17} (G20|Remote|BPR)' | head -1 | grep -oE '[0-9A-F:]{17}')
    [ -n "$F2" ] && { FOUND="$F2"; break; }
    # 3) MAC известных пультов (может протухнуть: G20SPRO меняет MAC при сбросе)
    for k in $KNOWN; do
      clean | grep -q "$k" && { FOUND="$k"; break; }
    done
    [ -n "$FOUND" ] && break
  fi
  n=$((n+5))
  # v9.4: честная стена WAIT по часам — итерация (старт bluetoothctl, info)
  # может занимать заметно больше 5с, квантовый счётчик врёт
  EL=$(( $(date +%s) - T0 ))
  [ "$EL" -ge "$WAIT" ] && break
  [ $n -lt "$WAIT" ] && log "   ищу... ещё $((WAIT - EL))с"
done
fi   # конец «поиск не пропущен» (пре-чек bonded-линка v9.3.3)
if [ -z "$FOUND" ]; then
  if [ -n "$MAC" ]; then log "ПУЛЬТ $MAC за ${WAIT}с не найден (комбо/батарейка/расстояние 1-2м)"
  else log "за ${WAIT}с пульт не замечен. Комбо: G20S=OK+Return, ATV3=OK+Vol-, Xiaomi=Home+Menu, BPR2S=OK+Vol-. Удлинить: BT_WAIT=120 $0"; fi
  fail_snd   # v9.4.10: мелодия ошибки «пульт не найден»
  rm -f /tmp/btc-phase 2>/dev/null
  echo fail > "$DONE"
  exit 1
fi
[ -n "$MAC" ] || MAC="$FOUND"
UNIQ=$(echo "$MAC" | tr 'A-Z' 'a-z')
ADAPTER=$(hciconfig hci0 2>/dev/null | grep -oE '[0-9A-F:]{17}' | head -1)
[ -n "$ADAPTER" ] || ADAPTER=$(ls /data/opt/bluetooth | grep -E '^[0-9A-F:]{17}$' | head -1)
# имя: из бонда (надёжно; v9.4.3 — любое хранилище), иначе из скана
NAME=$(for D in /opt/var/lib/bluetooth/*/ /data/opt/bluetooth/*/ /data/bluez_data/lib/bluetooth/*/; do grep '^Name=' "${D}$MAC/info" 2>/dev/null; done | head -1 | cut -d= -f2)
[ -n "$NAME" ] || NAME=$(clean | grep "Device $MAC" | grep -vE "UUIDs|RSSI|Connected|Paired|AdvertisingFlags|TxPower|Pairable|Trusted|Blocked|Alias|Modalias|ManufacturerData|ServiceData|ServicesResolved|Battery" | tail -1 | sed "s/.*Device $MAC //" | grep -E '[А-Яа-яA-Za-z0-9]' | head -1)
log "   НАЙДЕН: ${NAME:-новый пульт} ($MAC)"

BONDED=0
# v9.4.3: бонд ищем во ВСЕХ трёх хранилищах (только /data/opt — бонд G20SPRO
# Гаража лежал в /opt/var/lib → «новый пульт» → лишняя PAIR-попытка AlreadyExists)
for D in /opt/var/lib/bluetooth/*/ /data/opt/bluetooth/*/ /data/bluez_data/lib/bluetooth/*/; do
  [ -d "${D}$MAC" ] && BONDED=1
done
# v9.3.6: верим RUNTIME bluez, а не только файлу /data/opt: kill -9 висящих
# прогонов оставлял рассинхрон «файл жив — Paired: no»: pair-пропуск давал
# линк без ключей — HOG не поднимался, узла нет (19:57-58 .113). Ведём через
# PAIR: для bonded-пульта мгновенно, фоллбек remove+pair лечит рассинхрон.
RT_INFO=$($BCTL info "$MAC" 2>/dev/null | sed 's/\x1b\[[0-9;]*m//g')
if [ "$BONDED" = "1" ] && ! printf '%s\n' "$RT_INFO" | grep -q 'Paired: yes'; then
  log "   runtime-бонд потерян (Paired: no при живом файле бонда) — веду через PAIR"
  BONDED=0
fi
if [ "$BONDED" = "1" ]; then
  log "2. уже спарен — pair пропускаю"
  PAIRED=1
else
  log "2. PAIR (до 3 попыток) — окно паринга держать открытым..."
  log "   ВАЖНО: ЩЁЛКАЙТЕ кнопками пульта во время попытки (окна рекламы 1-2с);"
  log "   если пульт был спарен с другой станцией — сначала ПОЛНЫЙ СБРОС ПАМЯТИ"
  log "   (ATV3: OK+Vol- 15с до ДЛИННОЙ вспышки; Xiaomi: Home+Menu 10-15с)"
  PAIRED=0
  try=0
  while [ $try -lt 3 ]; do
    try=$((try+1))
    # v9.3.5: pair тоже через сторож: --timeout у bluetoothctl действует ТОЛЬКО
    # на scan (main.c), connect/pair его игнорируют и могут висеть вечно
    $BCTL --agent NoInputNoOutput pair "$MAC" > /tmp/btc-pair.out 2>&1 &
    PP=$!
    ( sleep 10; kill -9 $PP 2>/dev/null ) >/dev/null 2>&1 &
    wait $PP 2>/dev/null
    OUT=$(sed 's/\x1b\[[0-9;]*m//g' /tmp/btc-pair.out 2>/dev/null | grep -vE '^[[:space:]]*$')
    [ -n "$OUT" ] && echo "[$(date +%H:%M:%S)] try$try $(echo "$OUT" | tail -2 | tr '\n' ' ')" >> /tmp/bt-pair.log
    k=0
    while [ $k -lt 12 ]; do
      $BCTL info "$MAC" 2>/dev/null | sed 's/\x1b\[[0-9;]*m//g' | grep -q "Paired: yes" && { PAIRED=1; break; }
      sleep 1; k=$((k+1))
    done
    [ "$PAIRED" = 1 ] && break
    log "   попытка $try не прошла: $(echo "$OUT" | tail -1 | cut -c1-80)"
    log "   чищу кэш/бонд и ретрай — ПУЛЬТ ДЕРЖИТЕ В РЕЖИМЕ ПАРИНГА (LED мигает)!"
    $BCTL remove "$MAC" >/dev/null 2>&1
    rm -rf "/data/opt/bluetooth/$ADAPTER/$MAC" 2>/dev/null
    sleep 1
    ding   # v9: ретрай-скан — тоже попытка поиска
    $BCTL --timeout 5 scan on > $SCAN 2>&1
    clean | grep -q "$MAC" || log "   (пульт пропал из скана — зажмите комбо заново)"
    sleep 1
  done
  [ "$PAIRED" = 1 ] || {
    log "ПАРА НЕ ПРОШЛА за 3 попытки (детали: /tmp/bt-pair.log)"
    log "Если пульт раньше был спарен с ДРУГОЙ станцией — сбросьте его память:"
    log "  ATV3: OK+Vol- 15с (LED длинная вспышка); G20S: OK+Return 15с;"
    log "  затем обычное комбо паринга (3-5с) и перезапустите $0"
    fail_snd   # v9.4.10: мелодия ошибки
    rm -f /tmp/btc-phase 2>/dev/null
    echo fail > "$DONE"
    exit 2
  }
  log "   Paired: yes"
fi
fi   # конец ветки «поиск + pair» (путь 0b «уже подключён» идёт напрямую в trust)
$BCTL trust "$MAC" >/dev/null 2>&1

# whitelist ядра: directed advertising пульта ловится мгновенно (без слепых connect-серий)
if [ -x /opt/bin/btmgmt ]; then
  log "3. whitelist ядра (мгновенный автоконнект по нажатию)"
  printf 'add-device -a 2 -t 1 %s\n' "$MAC" | /opt/bin/btmgmt >/dev/null 2>&1 &
  BP=$!
  i=0; while [ $i -lt 8 ] && kill -0 $BP 2>/dev/null; do sleep 1; i=$((i+1)); done
  kill -9 $BP 2>/dev/null
fi

log "4. CONNECT-цикл до event-узла (жать кнопки!)"
# v9.4.4: фаза для моста — клик «подключить пульт» в этой фазе НЕ перезапускает
# прогон (клики каждые ~80с убивали connect-цикл до успеха; кейс Гараж 24.12
# BPR2S: НАЙДЕН → connect-цикл → клик → kill → снова поиск, по кругу)
echo "connect $(date +%s)" > /tmp/btc-phase
i=0; NODE=""
while [ $i -lt 12 ]; do
  # v9.3.5: СТОРОЖ на connect (не флаг bluetoothctl!): --timeout у него только
  # для scan; connect к уснувшему пульту висит ВЕЧНО (19:22, 19:46 и 19:51
  # .113 — висел даже с --timeout 3). Максимум 6с — потом findnode решает.
  $BCTL --agent NoInputNoOutput connect "$MAC" >/dev/null 2>&1 &
  CP=$!
  ( sleep 6; kill -9 $CP 2>/dev/null ) >/dev/null 2>&1 &
  wait $CP 2>/dev/null
  sleep 3
  NODE=$(findnode)
  [ -n "$NODE" ] && break
  i=$((i+1))
done
[ -n "$NODE" ] || { log "узел не появился (лог демона: /tmp/bt-connect.log, /tmp/bt-boot.log)"; fail_snd; rm -f /tmp/btc-phase 2>/dev/null; echo fail > "$DONE"; exit 3; }
log "   УЗЕЛ: /dev/input/$NODE"
# v9.4: узел есть — сопряжение состоялось; глобальный сторож прогона не нужен
# (остаток пути — bounded-вызовы; сторож мог бы убить success посреди озвучки)
kill -9 "$WDOG" 2>/dev/null

# один ding — пульт подключён (и новый, и уже спаренный); v9.2: отдельный
# success-звук /data/btremote/success.wav (из ding.mp3 владельца, пушится
# вместе с ding.wav). v9.3.3: играем через play_s — чистка застрявших aplay
# (kill -9: TERM против D-стейта ненадёжен) + СТОРОЖ 4с + wait. Синхронный
# aplay на занятом pcm (зомби-аплей от ding(), BT-audio) висел НАВЕЧНО:
# ни звука, ни «ГОТОВО»/DONE — юзер перезапускал поиск (кейс 23.12 .113
# 19:35: лог обрывался на «УЗЕЛ»). Теперь в любом случае идём к «ГОТОВО».
play_s() {
  [ -s "$1" ] || return 9
  snd_play "$1" "${2:-4}"
}
SUC=/data/btremote/success.wav
ding_ok=no
play_s "$SUC" 6 && ding_ok=ok
[ "$ding_ok" = ok ] || { sleep 0.3; play_s "$SUC" 6 && ding_ok=ok; }
if [ "$ding_ok" = no ]; then
  if play_s "$SND"; then ding_ok=ok
  elif play_s /data/opt/sounds/beep_long.wav || play_s /data/opt/sounds/beep.wav; then ding_ok=ok
  fi
fi
# v9.4.13: ДВОЙНОЙ success — success.wav был байт-в-байт копией ding.wav
# (md5 219399a7 у обоих), и успех сливался с поисковыми ding'ами (кейс Гараж
# 24.12: «не было звука успешного подключения» — играл тот же звук)
if [ "$ding_ok" = ok ]; then
  sleep 0.4
  play_s "$SUC" 6 || true
fi
log "   success-ding: $ding_ok двойной (success.wav ×2)"

log "5. бонд -> вендор-хранилище"
[ "$BONDED" = "1" ] || cp -r "/data/opt/bluetooth/$ADAPTER/$MAC" "/data/bluez_data/lib/bluetooth/$ADAPTER/" 2>/dev/null

# 5a. ПРАВИЛО «один пульт на Лайт» (04.12): гасим ДРУГИЕ пульты этой станции
#     (бонды во всех хранилищах + их слушатели + btmgmt-whitelist; uniq-строки
#     bt.conf уйдут в шаге 6 — там остаётся только текущий пульт)
OTHERS=$(for D in /opt/var/lib/bluetooth/*/ /data/opt/bluetooth/*/ /data/bluez_data/lib/bluetooth/*/; do ls "$D" 2>/dev/null; done | grep -E '^[0-9A-F:]{17}$' | grep -v "^$MAC$" | sort -u)
for O in $OTHERS; do
  log "   убираю старый пульт $O (правило: один пульт на Лайт)"
  # v9.3.5: disconnect к спящему пульту тоже может висеть — сторож 4с
  $BCTL disconnect "$O" >/dev/null 2>&1 &
  DP=$!
  ( sleep 4; kill -9 $DP 2>/dev/null ) >/dev/null 2>&1 &
  $BCTL remove "$O" >/dev/null 2>&1
  for D in /opt/var/lib/bluetooth/*/ /data/opt/bluetooth/*/ /data/bluez_data/lib/bluetooth/*/; do rm -rf "${D}${O}" 2>/dev/null; done
  OU=$(echo "$O" | tr 'A-Z' 'a-z')
  killpat "btke[y]s-(grab|listener)[.]sh $OU|btrc[v] $OU"
  if [ -x /opt/bin/btmgmt ]; then
    printf 'del-device %s\n' "$O" | /opt/bin/btmgmt >/dev/null 2>&1 &
    BP=$!; i=0; while [ $i -lt 5 ] && kill -0 $BP 2>/dev/null; do sleep 1; i=$((i+1)); done; kill -9 $BP 2>/dev/null
  fi
done

log "6. слушатель btkeys-grab v4 (бип + /cmd, room=$ROOM — плеер резолвит sa_client)"
# погасить СТАРУЮ копию слушателя этого uniq (обе эпохи имён) — нет драки за EVIOCGRAB
killpat "btke[y]s-(grab|listener)[.]sh $UNIQ|btrc[v] $UNIQ"
# записать пульт в bt.conf (ROOM-ONLY: «uniq room»; server/default не трогаем);
# v7: выкидываем ВСЕ uniq-строки (другие пульты погашены в 5a) — один пульт на Лайт
grep -vE '^[0-9A-Fa-f:]{17} ' "$CONF" 2>/dev/null > /tmp/bt.conf.new
echo "$UNIQ $ROOM" >> /tmp/bt.conf.new
cp /tmp/bt.conf.new "$CONF"
setsid sh -c "while :; do /data/opt/bin/btkeys-grab.sh $UNIQ '$ROOM' >> /tmp/btkeys.err 2>&1; sleep 3; done" </dev/null >/dev/null 2>&1 &
sleep 2

log "ГОТОВО! Пульт $MAC подключён, узел $NODE, слушатель работает."
log "Кнопки: ◀▶=треки, OK=пауза, VOL±, Home=switch_here, Search=что играет, цифры=избранное."
log "Ребут станции поднимет всё сам (S99btkeys); вручную: bt-listeners-start.sh"
rm -f /tmp/btc-phase 2>/dev/null
echo ok > "$DONE"
