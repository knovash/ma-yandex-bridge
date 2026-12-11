#!/usr/bin/env bash
# Деплой провайдера из ma_client в контейнер Music Assistant на .112.
#
# Использование:
#   scripts/deploy_112.sh              # бэкап в контейнере → файлы → py_compile
#                                      # → md5-сверка → rm __pycache__ → рестарт
#   scripts/deploy_112.sh --no-restart # без рестарта
#
# ВАЖНО (правила владельца): запускать только по явному «да».
# После рестарта проверять в docker logs маркеры: CONNECTED, PhraseServer :8888.
set -euo pipefail
cd "$(dirname "$0")/.."

HOST="${HOST:-192.168.1.112}"
CONTAINER="${CONTAINER:-app_d5369777_music_assistant}"
# пароль — из cline/ssh_pass.txt (как в прошлых деплоях; см. docs)
PASS="${PASS:-12345}"
DEST="/app/venv/lib/python3.14/site-packages/music_assistant/providers/yandex_bridge"
TS="$(date +%Y%m%d-%H%M%S)"
SSH="sshpass -p $PASS ssh -o StrictHostKeyChecking=no root@$HOST"
SCP="sshpass -p $PASS scp -q -o StrictHostKeyChecking=no"

echo "=== бэкап в контейнере: $DEST.bak_$TS"
$SSH "docker exec $C cp -a $DEST $DEST.bak_$TS"

echo "=== копирование файлов"
FILES=(yandex_bridge/*.py yandex_bridge/manifest.json)
TMP="/tmp/ma-bridge-deploy-$TS"
$SSH "mkdir -p $TMP"
for f in "${FILES[@]}"; do
  base="$(basename "$f")"
  $SCP "$f" "root@$HOST:$TMP/$base"
  $SSH "docker exec -i $C sh -c 'cat > $DEST/$base'" < <($SSH "cat $TMP/$base")
done

echo "=== py_compile (venv py3.14)"
$SSH "docker exec $C /app/venv/bin/python -m py_compile $DEST/__init__.py"

echo "=== md5-сверка контейнер ↔ ma_client"
for f in "${FILES[@]}"; do
  base="$(basename "$f")"
  local_md="$(md5sum "$f" | awk '{print $1}')"
  remote_md="$($SSH "docker exec $C md5sum $DEST/$base" | awk '{print $1}')"
  [ "$local_md" = "$remote_md" ] || { echo "MD5 MISMATCH: $base"; exit 1; }
  echo "ok: $base"
done

$SSH "docker exec $C sh -c 'rm -rf $DEST/__pycache__'"
$SSH "rm -rf $TMP"

if [ "${1:-}" != "--no-restart" ]; then
  echo "=== рестарт контейнера"
  $SSH "docker restart $C"
  echo "Готово. Проверь лог: ssh root@$HOST \"docker logs --since 2m $C 2>&1 | grep -iE 'CONNECTED|PhraseServer|yandex_bridge'\""
else
  echo "Готово (без рестарта): $C:$DEST"
fi
