#!/usr/bin/env bash
# Установка провайдера ma-yandex-bridge в контейнер Music Assistant
# (HA-аддон или standalone docker).
#
#   CONTAINER=<имя> ./install.sh              # установить + рестарт
#   CONTAINER=<имя> ./install.sh --no-restart # только скопировать файлы
#
# Если CONTAINER не указан — берётся первый контейнер, в имени/образе
# которого встречается "music".
set -e
cd "$(dirname "$0")"

C="${CONTAINER:-}"
if [ -z "$C" ]; then
  C=$(docker ps --format '{{.Names}} {{.Image}}' | grep -i music | head -1 | awk '{print $1}')
fi
if [ -z "$C" ]; then
  echo "Контейнер MA не найден. Укажи: CONTAINER=<имя> ./install.sh" >&2
  exit 1
fi
echo "Контейнер: $C"

DEST=$(docker exec "$C" sh -c \
  'ls -d /app/venv/lib/python3.*/site-packages/music_assistant/providers' | head -1)
if [ -z "$DEST" ]; then
  echo "Не нашёл music_assistant/providers внутри контейнера" >&2
  exit 1
fi
echo "Путь: $DEST/yandex_bridge"

docker exec "$C" mkdir -p "$DEST/yandex_bridge"
tar cf - --exclude='.git' --exclude='__pycache__' --exclude='*.pyc' \
    --exclude='tmp' --exclude='img' . |
  docker exec -i "$C" tar xf - -C "$DEST/yandex_bridge"

echo '--- requirements из манифеста (MA ставит их только при установке провайдера — при рестартах не доустанавливает)'
docker exec "$C" /app/venv/bin/python -c "import json;print(' '.join(json.load(open('$DEST/yandex_bridge/manifest.json')).get('requirements',[]) or []))" \
  | while read -r REQ; do
      [ -n "$REQ" ] || continue
      echo "    pip install $REQ"
      docker exec "$C" /app/venv/bin/python -m pip install --quiet --disable-pip-version-check $REQ \
        || echo "    pip install $REQ — ошибка (продолжаю)"
    done

echo '--- py_compile'
docker exec "$C" /app/venv/bin/python -m py_compile "$DEST/yandex_bridge/__init__.py"

if [ "${1:-}" != "--no-restart" ]; then
  echo '--- рестарт'
  docker restart "$C"
fi
echo "Готово: $C:$DEST/yandex_bridge"
