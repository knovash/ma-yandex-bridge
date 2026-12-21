#!/usr/bin/env bash
# Публикация ma_client в GitHub (knovash/ma-yandex-bridge).
#
# ma_client — ЕДИНСТВЕННАЯ рабочая копия проекта. Публичное содержимое
# собирается из этого каталога и коммитится во временном git-worktree поверх
# публичной истории (github/main), рабочее дерево ma_client НЕ трогается.
#
# Публичными являются ТОЛЬКО:
#   yandex_bridge/ (провайдер целиком папкой по домену — раскладка каталога MA) → yandex_bridge/
#   publish/README.md   → README.md   (публичный README с картинками)
#   publish/install.sh  → install.sh
#   publish/img/        → img/
# Внутреннее НЕ публикуется: README.md проекта, docs/, logs/, .env.token,
# tests/, scripts/, publish/ — остаются только в ma_client.
#
# Использование:
#   scripts/publish_github.sh                    # «sync from ma_client <sha>»
#   scripts/publish_github.sh "Сообщение"        # своё сообщение коммита
set -euo pipefail
cd "$(dirname "$0")/.."
REMOTE=github
MSG="${1:-sync from ma_client $(git rev-parse --short master)}"

git fetch "$REMOTE" main
WORKTREE="$(mktemp -d /tmp/ma-bridge-publish.XXXXXX)"
cleanup() { git worktree remove --force "$WORKTREE" 2>/dev/null || rm -rf "$WORKTREE"; }
trap cleanup EXIT
git worktree add --detach "$WORKTREE" "$REMOTE/main" >/dev/null

# свежие публичные файлы (старые .py/manifest/img сносим — состав может меняться)
rm -f "$WORKTREE"/*.py "$WORKTREE"/manifest.json "$WORKTREE"/icon.png
rm -rf "$WORKTREE"/img "$WORKTREE"/yandex_bridge "$WORKTREE"/tests
# каталог-совместимая раскладка (community-catalog): провайдер ЦЕЛИКОМ папкой
# по домену <domain>/ в корне репо (station_features и icon.png внутри;
# без data/ и __pycache__)
mkdir -p "$WORKTREE"/yandex_bridge
# рут-бинарники/фичи в релиз каталога НЕ тянем (решение владельца 21.12:
# чтение Claude их не читает → hold; рут — локальное хозяйство, .112
# получает их локальным деплоем_112)
tar cf - --exclude='__pycache__' --exclude='data' --exclude='station_features' yandex_bridge |
  tar xf - -C "$WORKTREE"/yandex_bridge --strip-components=1
cp publish/README.md "$WORKTREE"/README.md
cp publish/install.sh "$WORKTREE"/install.sh
cp publish/LICENSE "$WORKTREE"/LICENSE
mkdir -p "$WORKTREE"/img && cp publish/img/* "$WORKTREE"/img/

# add до проверки: НОВЫЕ файлы (untracked) git diff без add не видит
# (кейс 19.12: LICENSE добавлен, а скрипт решил «публикация не нужна»)
git -C "$WORKTREE" add -A
if git -C "$WORKTREE" diff --cached --quiet; then
  echo "Публикация не нужна: публичное дерево совпадает с $REMOTE/main"
  exit 0
fi
git -C "$WORKTREE" commit -q -m "$MSG (ma_client $(git rev-parse --short master))"
git -C "$WORKTREE" push "$REMOTE" HEAD:main
echo "Опубликовано: $REMOTE main ← ma_client $(git rev-parse --short master)"
