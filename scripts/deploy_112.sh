#!/usr/bin/env bash
# Деплой провайдера из ma_client в контейнер Music Assistant на .112.
#
# Использование:
#   scripts/deploy_112.sh              # бэкап в контейнере → tar → py_compile
#                                      # → md5-сверка → rm __pycache__ → рестарт
#   scripts/deploy_112.sh --no-restart # без рестарта
#
# Одна ssh-сессия: tar.gz стримится на хост, распаковка docker exec tar xzf.
# ПРАВИЛО ВЛАДЕЛЬЦА (17.12.2026): запускать ВСЕГДА после правок кода — явное
# «да» больше не требуется. После рестарта проверять в docker logs маркеры:
# CONNECTED, PhraseServer :8888.
set -euo pipefail
cd "$(dirname "$0")/.."

HOST="${HOST:-192.168.1.112}"
# 17.12.2026: аддон обновился — контейнер теперь «music-assistant-server»
# (прежнее имя app_d5369777_music_assistant); путь провайдера прежний.
C="${CONTAINER:-music-assistant-server}"
PASS="${PASS:-12345}"
DEST="/app/venv/lib/python3.14/site-packages/music_assistant/providers/yandex_bridge"
TS="$(date +%Y%m%d-%H%M%S)"
TAR=/tmp/ma-deploy-$TS.tgz
SSH="sshpass -p $PASS ssh -o StrictHostKeyChecking=no -o ConnectTimeout=10 root@$HOST"

echo "=== упаковка yandex_bridge → tar.gz (без __pycache__)"
tar czf "$TAR" --exclude='__pycache__' --exclude='yandex_bridge/data' yandex_bridge

echo "=== одна ssh-сессия: бэкап $DEST.bak_$TS → распаковка → py_compile"
CTAR=/tmp/ma-deploy-$TS.tgz
$SSH "docker exec -i $C sh -c 'cat > $CTAR && (cp -a $DEST $DEST.bak_$TS 2>/dev/null || echo нет-прошлого-плагина — первая-установка) && mkdir -p $DEST && tar xzf $CTAR --strip-components=1 -C $DEST && rm -rf $DEST/__pycache__ $CTAR && /app/venv/bin/python -m py_compile $DEST/__init__.py && echo PYCOMPILE_OK'" < "$TAR" | tail -1

echo "=== md5-сверка контейнер ↔ ma_client"
LOCAL_MD="$(md5sum yandex_bridge/*.py yandex_bridge/manifest.json | sed 's#  yandex_bridge/#  #' | sort -k2)"
REMOTE_MD="$($SSH "docker exec $C sh -c 'md5sum $DEST/*.py $DEST/manifest.json'" | sed "s#$DEST/##" | sort -k2)"
if [ "$LOCAL_MD" != "$REMOTE_MD" ]; then
  echo "MD5 MISMATCH:"; diff <(echo "$LOCAL_MD") <(echo "$REMOTE_MD") || true; exit 1
fi
echo "$REMOTE_MD"

# архив custom integration ma_music — для кнопки «Распаковать дашборд»
# на странице /music (data/ не деплоится, поэтому архив отдельно)
if [ -f yandex_bridge/ma_music.tar.gz.bak ]; then
  cat yandex_bridge/ma_music.tar.gz.bak | $SSH "docker exec -i $C sh -c 'cat > $DEST/ma_music.tar.gz.bak'"
  echo 'ma_music.tar.gz.bak → контейнер'
fi

if [ "${1:-}" != "--no-restart" ]; then
  echo "=== рестарт контейнера"
  $SSH "docker restart $C"
  echo "Готово. Проверь лог: ssh root@$HOST \"docker logs --since 2m $C 2>&1 | grep -iE 'CONNECTED|PhraseServer|yandex_bridge'\""
else
  echo "Готово (без рестарта): $C:$DEST"
fi
