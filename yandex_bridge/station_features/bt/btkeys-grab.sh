#!/bin/sh
# btkeys-grab.sh v5 — обвязка btrcv: строки "code value" -> /cmd sa_client + бип.
# Использование: btkeys-grab.sh <uniq-mac> <room>
#   <room> — КОМНАТА колонки из УДЯ. Плеер НЕ указываем: sa_client сам резолвит
#   LMS-плеер комнаты (привязка комнат к плеерам — страница /players сервера).
#   Комната хранится в /data/opt/bt.conf («uniq room»), обновляется при
#   «Проверить» на /stations (серийник -> УДЯ -> комната) или bt-remote.
# Сервер bridge: строка "server <ip[:port]>" в /data/opt/bt.conf, дефолт — ниже.
# v5: Search — «что играет» С ОЗВУЧКОЙ как у локальной фразы (docs/
#     lite-local-phrases.md; голос с Лайта НИКОГДА не через LMS — правило
#     владельца): текст с сервера (whats_playing_text), говорит голосом Алисы
#     ЭТОЙ колонки (voice_say; quasar-id берём из commandslistener.sh станции,
#     строка ALICEID= с комментарием — поэтому грепаем UUID), фолбэк —
#     Пайпер: tts_file → wav → локальный aplay (dmix, поверх музыки).
#     Серверный /cmd?action=whats_playing — пустышка (LMS-озвучка выключена
#     if(false) с v1.5 — несовместима с правилом «голос не через LMS») — НЕ юзаем.
# v5.1: ▲/▼ = избранное ∓1 (середина экрана настроек BT обещала это всегда):
#     KEY_UP=103/PageUp=280 → prev_channel, KEY_DOWN=108/PageDown=281 →
#     next_channel (серверные экшены уже были — их юзает Tasker).
# v5.2: MUTE (KEY_MUTE=113) = «выключи музыку везде» (stop_all: гасит ВСЕ плееры,
#     как голосовая фраза — не только комнату пульта); OK-вариант 272 (жмякался
#     и падал в «не маплено» — видно в логах станций) добавлен к play_pause.
# v4: ROOM-ONLY архитектура (правило владельца): станция не знает плееров —
#     только комнату; плеер комнаты выбирает sa_client. Старый формат
#     «uniq <player> <room>» понимается (последнее слово = комната).
# v3: адрес из bt.conf; ошибки /cmd в логе + двойной бип после 3 подряд;
#     бип не плодит aplay; трим лога; heartbeat /tmp/bt.status.<uniq>.
CONF=/data/opt/bt.conf
SAC=http://192.168.1.131:8888
SRV=$(grep -E '^server ' "$CONF" 2>/dev/null | head -1 | awk '{print $2}')
case "$SRV" in
  http://*) SAC="$SRV" ;;
  ?*)       SAC="http://$SRV" ;;
esac
UNIQ="${1:?uniq}"
ROOM="${2:?room}"
LOG=/tmp/btkeys.log
BEEP=/data/opt/sounds/beep.wav
FAILS=/tmp/btkeys.fails
ST="/tmp/bt.status.$(echo "$UNIQ" | tr ':' '.')"
# quasar-id Алисы ЭТОЙ колонки — из локальных фраз (оба имени: свежие станции
# commandslistener.sh, легаси whatplays.sh). В строке бывает хвост-комментарий
# после id — поэтому вытаскиваем сам UUID. Нет файла — озвучка уйдёт в Пайпер.
ALICEID=$(grep -h '^ALICEID=' /data/opt/bin/commandslistener.sh /data/opt/bin/whatplays.sh 2>/dev/null \
  | head -1 | grep -oE '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
urlencode(){ printf '%s' "$1" | od -An -tx1 | tr -d ' \n' | sed 's/../%&/g'; }
log(){ echo "$(date '+%m-%d %H:%M:%S') $*" >> "$LOG"; }
# бип: не чаще одного aplay (серия нажатий не плодит процессы на слабой станции)
beep(){ [ -s "$BEEP" ] && { pidof aplay >/dev/null 2>&1 || aplay -q "$BEEP" >/dev/null 2>&1 & }; }
# heartbeat: <ts> <uniq> <pid btrcv> — для диагностики/страницы /stations
hb(){ echo "$(date +%s) $UNIQ $(pidof btrcv 2>/dev/null | cut -d' ' -f1)" > "$ST"; }
# трим лога при старте
[ -f "$LOG" ] && [ "$(wc -c < "$LOG")" -gt 65536 ] && \
  { tail -c 32768 "$LOG" > "$LOG.t" 2>/dev/null && mv "$LOG.t" "$LOG"; }
rm -f "$FAILS"

cmd(){
  # $1 = action; $2 = доп. параметры URL (например "&value=7")
  if busybox wget -q -O /dev/null -T 4 "$SAC/cmd?action=$1&room=$(urlencode "$ROOM")$2" 2>/dev/null; then
    rm -f "$FAILS"
    log "⇒ $1 (комната $ROOM)"
  else
    n=0; [ -f "$FAILS" ] && n=$(cat "$FAILS" 2>/dev/null)
    case "$n" in ''|*[!0-9]*) n=0 ;; esac
    n=$((n+1)); echo "$n" > "$FAILS"
    log "✗ $1 (комната $ROOM) — bridge недоступен ($SAC), подряд: $n"
    [ "$n" = 3 ] && { beep; sleep 0.3; beep; }   # сигнал: сервер молчит
  fi
}

# скачать wav по URL и сыграть локально (dmix — поверх музыки); 0 = успех
playwav(){
  busybox wget -q -O /tmp/bt.voice.wav -T 15 "$1" 2>/dev/null
  if [ -s /tmp/bt.voice.wav ]; then
    aplay -q /tmp/bt.voice.wav 2>/dev/null
    rc=$?
  else
    rc=1
  fi
  rm -f /tmp/bt.voice.wav
  return $rc
}

# «что играет» с озвучкой — та же схема, что у фразы «что играет» в
# commandslistener.sh: текст с сервера, голос Алисы этой колонки (облако),
# фолбэк — Пайпер wav + aplay. Голос НЕ через LMS/плееры (правило владельца).
whats_say(){
  RE=$(urlencode "$ROOM")
  ANS=$(busybox wget -q -O - -T 6 "$SAC/cmd?action=whats_playing_text&room=$RE" 2>/dev/null | head -c 300)
  log "→ что играет: $ANS"
  [ -n "$ANS" ] || { log "✗ whats_playing_text — bridge недоступен ($SAC)"; return; }
  VE=$(urlencode "$ANS")
  if [ -n "$ALICEID" ]; then
    V=$(busybox wget -q -O - -T 12 "$SAC/cmd?action=voice_say&alice=$ALICEID&value=$VE" 2>/dev/null | head -c 250)
    case "$V" in
      ALICE*) log "⇒ Алиса (облако): $ANS"; return ;;
      PIPER\ *)
        if playwav "${V#PIPER }"; then log "⇒ Алиса→Piper (фолбэк): $ANS"; return; fi ;;
    esac
    [ -n "$V" ] && log "озвучка voice_say не удалась: $V — пробую tts_file"
  fi
  U=$(busybox wget -q -O - -T 20 "$SAC/cmd?action=tts_file&room=$RE&value=$VE" 2>/dev/null | head -c 250)
  if playwav "$U"; then log "⇒ Piper (локально): $ANS"
  else log "✗ озвучка не удалась (tts_file: '$U')"; fi
}

log "=== btkeys-grab v5 старт: room=$ROOM sac=$SAC (плеер резолвит sa_client) ==="
hb
# v9.4.15: звук успешного (пере)подключения пульта — фоновый наблюдатель
# появления узла: пульт уснул (узел исчез, супервизор перезапустил нас) →
# пользователь жмёт кнопку → directed adv → реконнект → узел появился →
# ДВОЙНОЙ success «пульт снова с нами». Если узел уже есть при старте
# (сразу после bt-connect) — тихо: двойной success сыграет сам bt-connect.
# Наблюдатель умирает вместе с родителем (kill -0 $PPID) — не плодим сирот.
(
  N=0
  while [ $N -lt 900 ]; do
    ND=$(grep -A1 "Uniq=$UNIQ" /proc/bus/input/devices 2>/dev/null | grep -oE 'event[0-9]+' | head -1)
    [ -n "$ND" ] && [ -e "/dev/input/$ND" ] && break
    kill -0 $PPID 2>/dev/null || exit 0
    sleep 2; N=$((N+1))
  done
  if [ -n "$ND" ] && [ -e "/dev/input/$ND" ]; then
    sleep 1
    SNDW=/data/btremote/success.wav
    [ -s "$SNDW" ] || SNDW=/data/opt/sounds/beep.wav
    for K in 1 2; do
      aplay -q "$SNDW" >/dev/null 2>&1 &
      AP=$!
      ( sleep 4; kill -9 $AP 2>/dev/null ) >/dev/null 2>&1 &
      wait $AP 2>/dev/null
      [ "$K" = 1 ] && sleep 0.3
    done
    log "→ (пере)подключён: success ×2"
  fi
) >/dev/null 2>&1 &
/data/opt/bin/btrcv "$UNIQ" 2>>/tmp/btrcv.err | while read -r code value; do
  [ "$value" = "1" ] || continue   # только нажатия
  beep; hb
  case "$code" in
    105|165) cmd prev ;;                    # ◀ / KEY_PREVIOUS
    106|163) cmd next ;;                    # ▶ / KEY_NEXT
    353|164|272) cmd play_pause ;;          # OK (KEY_OK=353, вариант 272) / playpause=164
    115)     cmd volume_up ;;
    114)     cmd volume_dn ;;
    113)     cmd stop_all ;;                # Mute — «выключи музыку везде» (все плееры)
    172)     cmd switch_here ;;             # Home — «переключи сюда» (в комнату)
    103|280) cmd prev_channel ;;            # ▲ / PageUp — избранное назад
    108|281) cmd next_channel ;;            # ▼ / PageDown — избранное вперёд
    408|418|217|582) whats_say ;;           # Search — «что играет» (озвучка как у локальной фразы)
    2|3|4|5|6|7|8|9|10|11)                 # цифры 1-9,0 = избранное
      N=$((code - 1))
      cmd channel "&value=$N" ;;
    *) log "код $code (не маплено)" ;;
  esac
done
log "=== btkeys-grab: поток btrcv завершён, супервизор перезапустит ==="
