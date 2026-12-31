#!/usr/bin/env bash
# Новый исполнитель-разработчик в хабе одной командой (docs/server-hub.md, «Новый исполнитель»):
#   bash /var/www/muai-checkout/vera3/scripts/hub_executor_add.sh codex-2
# Заводит агента с общей ролью @developer и кладёт его токен в /etc/vera-hub-agents/<имя>.token.
# Токен на экран не выводится. Файл читает только рабочий процесс Брокера (uid 10001).
set -euo pipefail

NAME="${1:-}"
DIR="${HUB_AGENTS_DIR:-/etc/vera-hub-agents}"
OWNER="${HUB_AGENTS_UID:-10001}"
if [[ ! "$NAME" =~ ^[a-z][a-z0-9_-]{1,31}$ ]]; then
    echo "usage: hub_executor_add.sh <имя: строчные латинские буквы, цифры, - и _>" >&2
    exit 2
fi
FILE="$DIR/$NAME.token"
if [ -s "$FILE" ]; then
    echo "уже есть: $FILE"
    exit 0
fi
umask 077
install -d -m 0711 "$DIR"
TMP="$(mktemp "$DIR/.new.XXXXXX")"
trap 'rm -f "$TMP"' EXIT
docker exec vera3-mcp-hub python -m vera_hub.cli agent-create "$NAME" @developer > "$TMP"
grep -q '^vhub_' "$TMP" || { echo "хаб не выдал токен" >&2; exit 1; }
chown "$OWNER:$OWNER" "$TMP"
chmod 0400 "$TMP"
mv "$TMP" "$FILE"
echo "готово: агент $NAME, токен в $FILE"
