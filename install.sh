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
# провайдер в репо: папка yandex_bridge/ (раскладка каталога MA) — или,
# в старых клонах до перехода, файлы в корне
SRC=yandex_bridge
[ -d "$SRC" ] || SRC=.
echo "Источник: $SRC"
tar cf - --exclude='.git' --exclude='__pycache__' --exclude='*.pyc' \
    --exclude='tmp' --exclude='img' -C "$SRC" . |
  docker exec -i "$C" tar xf - -C "$DEST/yandex_bridge"

echo '--- requirements из манифеста (MA ставит их только при установке провайдера — при рестартах не доустанавливает)'
PYBIN=/app/venv/bin/python
REQS=$(docker exec "$C" $PYBIN -c "import json;print(' '.join(json.load(open('$DEST/yandex_bridge/manifest.json')).get('requirements',[]) or []))" 2>/dev/null || true)
if [ -n "$REQS" ]; then
  # ВАЖНО: `docker exec $C test -x ...` без sh -c ломается — в venv MA есть
  # СВОЙ console-скрипт `test`, который затеняет shell-овый test (2026-12-14).
  if docker exec "$C" sh -c "test -x /app/venv/bin/uv"; then
    echo "    ставлю через uv: $REQS"
    docker exec "$C" /app/venv/bin/uv pip install --python $PYBIN $REQS \
      || echo "    uv: ошибка (продолжаю)"
  else
    echo "    ставлю через pip: $REQS"
    docker exec "$C" $PYBIN -m pip --version >/dev/null 2>&1 \
      || docker exec "$C" $PYBIN -m ensurepip --upgrade >/dev/null 2>&1 \
      || true
    docker exec "$C" $PYBIN -m pip install --quiet --disable-pip-version-check $REQS \
      || echo '    pip: ошибка (продолжаю)'
  fi
fi

echo '--- py_compile'
docker exec "$C" /app/venv/bin/python -m py_compile "$DEST/yandex_bridge/__init__.py"

# Piper TTS (локальный синтез озвучки): если на хосте есть /opt/piper
# (бинарник + voices/*.onnx) — копируем в контейнер (/app/piper), чтобы мост
# видел их изнутри. Отсутствует — фолбэк Piper просто не активен.
if [ -x /opt/piper/piper/piper ] && [ -f /opt/piper/voices/ru_RU-irina-medium.onnx ]; then
  docker exec "$C" mkdir -p /app/piper/voices
  tar -C /opt/piper -cf - piper voices 2>/dev/null | \
    docker exec -i "$C" tar xf - -C /app/piper
  echo "Piper: /opt/piper → $C:/app/piper скопирован"
fi

if [ "${1:-}" != "--no-restart" ]; then
  echo '--- рестарт'
  docker restart "$C"
fi
echo "Готово: $C:$DEST/yandex_bridge"
