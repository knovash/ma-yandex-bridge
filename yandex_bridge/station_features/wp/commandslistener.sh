#!/bin/sh
# whatplays/commandslistener v7: триггер = ПЕРВОЕ слово фразы (после «Алиса»),
# целые слова. Целые фразы (что играет/дальше/назад/повтор/рандом/отдельно/
# вместе/переключи сюда) ловятся на P и T (кулдаун 4с от двойного срабатывания).
# Фразы с продолжением (найди X / найди файл X / файл X / диск X / спотифай|
# spotify [альбом|трек|плейлист] X / избранное X / радио X / переключи музыку
# в|на X / выбери|включи колонку Y) — только на финальном тексте T. Тумблеры
# повтор/рандом — /cmd repeat_toggle/shuffle_toggle (мост сам читает состояние
# очереди MA, LMS не нужен). «(установи) лимит/ограничение/громкость N» →
# /cmd volume=N; «какой лимит/громкость» → /cmd volume_get. «(найди | файл |
# диск) [вид] X» — единый поиск моста: диск → фолбэк глобально (find_artist/
# find_file в ma_api.find_media_play).
# Арбитраж звука: S 1/2 (Алиса слушает) → пауза музыки; S 0 → обратно.
LOG=/tmp/whatplays.log
SPEAK=/tmp/wp.speaking
COOLDOWN=4
SQP='b8:87:6e:2b:d4:b4'
LMS=192.168.1.123:9000
SAC=http://192.168.1.123:8888
ROOM='Гостиная'
ALICEID='0c1ae602-f240-4f0d-ab20-f0cb52cd05ec'
LASTF=/tmp/whatplays.last

for d in /proc/[0-9]*/cmdline; do
  case "$(tr '\0' ' ' < "$d" 2>/dev/null)" in
    *commandslistener.sh*|*whatplays.sh*|*maind\ --cli*|*alice_ipc_mon*)
      q=${d#/proc/}; q=${q%/cmdline}
      [ "$q" != "$$" ] && [ "$q" != "$PPID" ] && kill "$q" 2>/dev/null ;;
  esac
done
log(){ echo "$(date '+%m-%d %H:%M:%S') $*" >> "$LOG"; }

lms(){ busybox wget -q -O - --header='Content-Type: application/json' --post-data="$1" "http://$LMS/jsonrpc.js" 2>/dev/null; }
jstat(){ lms "{\"id\":1,\"method\":\"slim.request\",\"params\":[\"$1\",[\"status\",\"-\",\"1\",\"tags:aA\]]}" ; }
mode(){ printf '%s' "$1" | tr ',' '\n' | sed -n 's/.*"mode":"\([^"]*\)".*/\1/p' | head -1; }
field(){ printf '%s' "$1" | tr ',' '\n' | sed -n "s/.*\"$2\":\"\([^\"]*\)\".*/\1/p" | head -1; }
numfield(){ printf '%s' "$1" | tr ',' '\n' | sed -n "s/.*\"$2\":\([0-9][0-9]*\).*/\1/p" | head -1; }
sq_engaged(){ Q=$(pidof squeezelite); [ -n "$Q" ] && [ "$(ls -la /proc/$Q/fd 2>/dev/null | grep -c pcmC)" -gt 0 ]; }
pause_music(){ lms "{\"id\":1,\"method\":\"slim.request\",\"params\":[\"$SQP\",[\"pause\",\"1\]]}" >/dev/null; PAUSED=1; log 'пауза'; }
resume_music(){ lms "{\"id\":1,\"method\":\"slim.request\",\"params\":[\"$SQP\",[\"play\",\"\]]}" >/dev/null; PAUSED=0; log 'продолжение'; }
urlencode(){ printf '%s' "$1" | od -An -tx1 | tr -d ' \n' | sed 's/../%&/g'; }

# --- постоянная CLI-сессия maind для мгновенного cancel диалога ---
FIFO=/tmp/wp.cancel.fifo
cancel_start(){
  rm -f "$FIFO"; mkfifo "$FIFO"
  Q=/system/vendor/quasar/libs
  LD_LIBRARY_PATH=$Q /system/vendor/quasar/maind --cli < "$FIFO" > /dev/null 2>&1 &
  exec 3>"$FIFO"
  sleep 2
  log "CLI-сессия cancel: одиночная (без сторожа)"
}
cli_fallback(){ TXT="$1"
  ( sleep 1.2; printf '%s' "$TXT"; sleep 1 ) | \
    LD_LIBRARY_PATH=/system/vendor/quasar/libs /system/vendor/quasar/maind --cli >/dev/null 2>&1 &
}
cancel_say(){ printf 'c\n' >&3 2>/dev/null && log '→ cancel (мгновенный)' || { cli_fallback 'c\n'; log '→ cancel (фолбэк)'; } }
speak(){ ENC=$(urlencode "$1")
  busybox wget -q -O /dev/null "$SAC$ENC" 2>/dev/null
  log "speak: $1"
}

track_now(){
  J=$(jstat "$SQP"); M=$(mode "$J")
  if [ "$M" = play ] || [ "$M" = pause ]; then
    A=$(field "$J" artist); T=$(field "$J" title); [ -n "$T" ] || T=$(field "$J" current_title)
    if [ -n "$T" ]; then [ -n "$A" ] && T="$A — $T"; echo "$T"; return; fi
  fi
  PL=$(lms '{"id":1,"method\":\"slim.request\",\"params\":[\"\",[\"players\",\"0\",\"20\]]}')
  for P in $(printf '%s' "$PL" | tr ',' '\n' | grep -o '"playerid":"[^"]*"' | cut -d'"' -f4); do
    J=$(jstat "$P"); [ "$(mode "$J")" = play ] || continue
    A=$(field "$J" artist); T=$(field "$J" title)
    if [ -n "$T" ]; then [ -n "$A" ] && T="$A — $T"; echo "$T"; return; fi
  done
}

announce(){
  [ -n "$1" ] || return
  RP=$(room_player)
  [ "$RP" = "Yandex Lite 2 SL" ] && return
  VE=$(urlencode "$1")
  ANS=$(busybox wget -q -O - "$SAC/cmd?action=voice_say&alice=$ALICEID&value=$VE" 2>/dev/null | head -c 250)
  case "$ANS" in
    ALICE*) log "⇒ Алиса (облако): $1" ;;
    PIPER\ *)
      busybox wget -q -O /tmp/wp.voice.wav "${ANS#PIPER }" 2>/dev/null
      if [ -s /tmp/wp.voice.wav ]; then
        aplay -q /tmp/wp.voice.wav 2>/dev/null && log "⇒ Piper (локально): $1"
        rm -f /tmp/wp.voice.wav
      fi
      ;;
    *) log "⇒ озвучка не удалась: $ANS" ;;
  esac
}

room_player(){
  busybox wget -q -O - "$SAC/status.json" 2>/dev/null | sed 's/},/}\n/g' \
    | grep "\"room\":\"$ROOM\"" | sed -n 's/.*"name":"\([^"]*\)".*/\1/p' | head -1
}

hook_next(){ RE=$(urlencode "$ROOM")
  busybox wget -q -O /dev/null "$SAC/cmd?action=next&room=$RE" 2>/dev/null
  log "→ next (room=$ROOM)"; }
hook_channel(){ RE=$(urlencode "$ROOM"); ANS=$(busybox wget -q -O - "$SAC/cmd?action=channel&room=$RE&value=$1" 2>/dev/null | head -c 120); log "→ channel $1: $ANS"; }
hook_prev(){ RE=$(urlencode "$ROOM")
  busybox wget -q -O /dev/null "$SAC/cmd?action=prev&room=$RE" 2>/dev/null
  log "→ prev (room=$ROOM)"; }
hook_repeat(){ RE=$(urlencode "$ROOM")
  ANS=$(busybox wget -q -O - "$SAC/cmd?action=repeat_toggle&room=$RE" 2>/dev/null | head -c 120)
  log "→ repeat_toggle: $ANS"; case "$ANS" in повтор*) announce "$ANS" ;; esac; }
hook_random(){ RE=$(urlencode "$ROOM")
  ANS=$(busybox wget -q -O - "$SAC/cmd?action=shuffle_toggle&room=$RE" 2>/dev/null | head -c 120)
  log "→ shuffle_toggle: $ANS"; case "$ANS" in рандом*) announce "$ANS" ;; esac; }
hook_separate_on(){ RE=$(urlencode "$ROOM")
  busybox wget -q -O /dev/null "$SAC/cmd?action=separate_on&room=$RE" 2>/dev/null
  log "→ separate_on (room=$ROOM)"; }
hook_separate_off(){ RE=$(urlencode "$ROOM")
  busybox wget -q -O /dev/null "$SAC/cmd?action=separate_off&room=$RE" 2>/dev/null
  log "→ separate_off (room=$ROOM)"; }
hook_switch_here(){ RE=$(urlencode "$ROOM")
  busybox wget -q -O /dev/null "$SAC/cmd?action=switch_here&room=$RE" 2>/dev/null
  log "→ switch_here (room=$ROOM)"; }
hook_switch_room(){ TAIL=$1
  RE=$(urlencode "$ROOM"); TE=$(urlencode "$TAIL")
  ANS=$(busybox wget -q -O - "$SAC/cmd?action=switch_room&room=$RE&value=$TE" 2>/dev/null | head -c 120)
  log "→ switch_room ('$TAIL') ответ: $ANS"
  case "$ANS" in нет\ такой*|в\ комнате*) announce "$ANS" ;; esac; }
hook_whats_playing(){ RE=$(urlencode "$ROOM")
  ANS=$(busybox wget -q -O - "$SAC/cmd?action=whats_playing_text&room=$RE" 2>/dev/null | head -c 300)
  log "→ что играет: $ANS"; announce "$ANS"; }
hook_find_artist(){ TAIL=$1
  RE=$(urlencode "$ROOM"); AE=$(urlencode "$TAIL")
  ANS=$(busybox wget -q -O - "$SAC/cmd?action=find_artist&room=$RE&value=$AE" 2>/dev/null | head -c 120)
  log "→ find_artist ('$TAIL') ответ: $ANS"
  case "$ANS" in включаю*|Включаю*|не\ нашла*) announce "$ANS" ;; esac; }
hook_find_file(){ TAIL=$1
  RE=$(urlencode "$ROOM"); AE=$(urlencode "$TAIL")
  ANS=$(busybox wget -q -O - "$SAC/cmd?action=find_file&room=$RE&value=$AE" 2>/dev/null | head -c 120)
  log "→ find_file ('$TAIL') ответ: $ANS"
  case "$ANS" in не\ нашла*) announce "$ANS" ;; esac; }
hook_radio(){ TAIL=$1
  RE=$(urlencode "$ROOM"); AE=$(urlencode "$TAIL")
  ANS=$(busybox wget -q -O - "$SAC/cmd?action=radio_station&room=$RE&value=$AE" 2>/dev/null | head -c 120)
  log "→ radio_station ('$TAIL') ответ: $ANS"
  case "$ANS" in включаю*|Включаю*|не\ нашла*) announce "$ANS" ;; esac; }
hook_volume(){ TAIL=$1
  N=$(printf '%s' "$TAIL" | grep -o '[0-9][0-9]*' | head -1)
  [ -n "$N" ] || { log 'установи лимит: нет числа'; return; }
  RE=$(urlencode "$ROOM")
  busybox wget -q -O /dev/null "$SAC/cmd?action=volume&room=$RE&value=$N" 2>/dev/null
  log "→ volume $N (room=$ROOM)"; }
hook_volume_get(){ RE=$(urlencode "$ROOM")
  ANS=$(busybox wget -q -O - "$SAC/cmd?action=volume_get&room=$RE" 2>/dev/null | head -c 60)
  log "→ volume_get: $ANS"; }
hook_bind(){ TAIL=$1
  RE=$(urlencode "$ROOM"); TE=$(urlencode "$TAIL")
  ANS=$(busybox wget -q -O - "$SAC/cmd?action=bind_player&room=$RE&value=$TE" 2>/dev/null | head -c 120)
  log "→ bind_player ('$TAIL') ответ: $ANS"
  case "$ANS" in в\ комнате*|нет\ такой*) announce "$ANS" ;; esac; }
hook_favorite(){ TAIL=$1
  RE=$(urlencode "$ROOM"); AE=$(urlencode "$TAIL")
  ANS=$(busybox wget -q -O - "$SAC/cmd?action=favorite_name&room=$RE&value=$AE" 2>/dev/null | head -c 120)
  log "→ favorite_name ответ: $ANS"; }
hook_spotify(){ TAIL=$1
  log "СПОтифай: '$TAIL'"
  RE=$(urlencode "$ROOM"); Q="$TAIL"
  ACT=spotify_artist
  case "$Q" in
    *альбом*) ACT=spotify_album; Q=$(printf '%s' "$Q" | sed 's/[а-я]*альбом//; s/^ *//; s/ *$//') ;;
    *трек*) ACT=spotify_track; Q=$(printf '%s' "$Q" | sed 's/[а-я]*трек//; s/^ *//; s/ *$//') ;;
    *плейлист*) ACT=spotify_playlist; Q=$(printf '%s' "$Q" | sed 's/[а-я]*плейлист//; s/^ *//; s/ *$//') ;;
  esac
  [ -n "$Q" ] || { log 'пустой запрос — пропуск'; return; }
  AE=$(urlencode "$Q")
  ANS=$(busybox wget -q -O - "$SAC/cmd?action=$ACT&room=$RE&value=$AE" 2>/dev/null | head -c 120)
  log "→ $ACT ('$Q') ответ: $ANS"
  case "$ANS" in включаю*|Включаю*|не\ нашла*) announce "$ANS" ;; esac
}

# --- диспетчер: триггер = ПЕРВОЕ слово фразы (после «Алиса»), целые слова ---
dispatch(){ KIND=$1; PH=$2
  case "$PH" in
    "что играет"*|"Что играет"*) cancel_say; hook_whats_playing; return 0 ;;
    "дальше"|"Дальше") cancel_say; hook_next; return 0 ;;
    "назад"|"Назад") cancel_say; hook_prev; return 0 ;;
    "повтор"|"Повтор") cancel_say; hook_repeat; return 0 ;;
    "рандом"|"Рандом") cancel_say; hook_random; return 0 ;;
    "переключи сюда"|"Переключи сюда") cancel_say; hook_switch_here; return 0 ;;
  esac
  [ "$KIND" = "T" ] || return 1
  case "$PH" in
    "переключи музыку в "*|"Переключи музыку в "*) cancel_say; hook_switch_room "${PH#переключи музыку в }"; return 0 ;;
    "переключи музыку на "*|"Переключи музыку на "*) cancel_say; hook_switch_room "${PH#переключи музыку на }"; return 0 ;;
    "переключи музыку"|"Переключи музыку") log 'переключи музыку: ждём хвост'; return 1 ;;
    "выбери колонку "*|"Выбери колонку "*) cancel_say; hook_bind "${PH#выбери колонку }"; return 0 ;;
    "Включи колонку "*|"включи колонку "*) cancel_say; hook_bind "${PH#включи колонку }"; return 0 ;;
    "выбери колонку"|"Выбери колонку"|"включи колонку"|"Включи колонку") log 'выбери колонку: ждём название'; return 1 ;;
    "найди файл "*|"Найди файл "*) cancel_say; hook_find_file "${PH#найди файл }"; return 0 ;;
    "найди файл"|"Найди файл") log 'найди файл: ждём название'; return 1 ;;
    "файл "*|"Файл "*) cancel_say; hook_find_file "${PH#файл }"; return 0 ;;
    "файл"|"Файл") log 'файл: ждём название'; return 1 ;;
    "диск "*|"Диск "*) cancel_say; hook_find_file "${PH#диск }"; return 0 ;;
    "диск"|"Диск") log 'диск: ждём название'; return 1 ;;
    "найди "*|"Найди "*) cancel_say; hook_find_artist "${PH#найди }"; return 0 ;;
    "найди"|"Найди") log 'найди: ждём название'; return 1 ;;
    "спотифай "*|"Спотифай "*) cancel_say; hook_spotify "${PH#спотифай }"; return 0 ;;
    "спотифай"|"Спотифай") log 'спотифай: ждём хвост'; return 1 ;;
    "spotify "*|"Spotify "*) cancel_say; hook_spotify "${PH#spotify }"; return 0 ;;
    "spotify"|"Spotify") log 'spotify: ждём хвост'; return 1 ;;
    "избранное "*|"Избранное "*) cancel_say; case "$PH" in "Избранное "*) hook_favorite "${PH#Избранное }";; *) hook_favorite "${PH#избранное }";; esac; return 0 ;;
    "избранное"|"Избранное") log 'избранное: ждём название'; return 1 ;;
    "радио "*|"Радио "*) cancel_say; hook_radio "${PH#радио }"; return 0 ;;
    "радио"|"Радио") log 'радио: ждём название'; return 1 ;;
    "канал "*|"Канал "*)
      cancel_say
      W=${PH#* }
      case "$W" in *[!0-9]*) hook_favorite "$W";; *) hook_channel "$W";; esac
      return 0 ;;
    "канал"|"Канал") log 'канал: ждём название'; return 1 ;;
    "установи лимит "*|"Установи лимит "*|"установи ограничение "*|"Установи ограничение "*|"установи громкость "*|"Установи громкость "*)
      cancel_say; hook_volume "$PH"; return 0 ;;
    "установи лимит"|"Установи лимит"|"установи ограничение"|"Установи ограничение"|"установи громкость"|"Установи громкость")
      log 'установи лимит: ждём число'; return 1 ;;
    "лимит "*|"Лимит "*|"ограничение "*|"Ограничение "*|"громкость "*|"Громкость "*)
      cancel_say; hook_volume "$PH"; return 0 ;;
    "лимит"|"Лимит"|"ограничение"|"Ограничение"|"громкость"|"Громкость")
      log 'лимит: ждём число'; return 1 ;;
    "какой лимит"*|"Какой лимит"*|"какое ограничение"*|"Какое ограничение"*|"какая громкость"*|"Какая громкость"*)
      cancel_say; hook_volume_get; return 0 ;;
    "какой лимит"|"Какой лимит"|"какое ограничение"|"Какое ограничение"|"какая громкость"|"Какая громкость")
      log 'какой лимит: ждём…'; return 1 ;;
  esac
  return 1
}

PAUSED=0
mkdir -p /tmp
case "${1:-}" in
  test) sq_engaged && echo ЗАНЯТО || echo СВОБОДНО; exit 0 ;;
  say)  shift; speak "$1"; exit 0 ;;
  what) track_now; exit 0 ;;
esac
log '=== старт v7: триггер = первое слово фразы (целые слова) ==='
cancel_start
while :; do
  /data/opt/bin/alice_ipc_mon | while read -r L; do
    set -- $L
    if [ "$1" = "S" ]; then
      case "$2" in
        1|2) sq_engaged && pause_music ;;
        0)   if [ "$PAUSED" = 1 ] && [ ! -f "$SPEAK" ]; then sleep 1; resume_music; fi ;;
      esac
    elif [ "$1" = "T" ] || [ "$1" = "P" ]; then
      KIND=$1; shift; PHRASE="$*"
      NOW=$(date +%s); LAST=0
      [ -f "$LASTF" ] && LAST=$(cut -d'|' -f1 "$LASTF" 2>/dev/null)
      case "$LAST" in ''|*[!0-9]*) LAST=0 ;; esac
      [ $(( NOW - LAST )) -ge "$COOLDOWN" ] || continue
      if dispatch "$KIND" "$PHRASE"; then
        echo "$NOW|cmd" > "$LASTF"
        log "→ обработано: $PHRASE"
      fi
    fi
  done
  log 'IPC потерян, переподключение'
  sleep 2
done
