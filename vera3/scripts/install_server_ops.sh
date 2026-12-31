#!/usr/bin/env bash
# Ставит или обновляет службу хоста vera3-ops (docs/server-hub.md). Запуск от root на сервере:
#   bash /var/www/muai-checkout/vera3/scripts/install_server_ops.sh
# Прежние файлы остаются рядом с отметкой времени.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

place() {
    if [ -e "$2" ] && ! cmp -s "$1" "$2"; then cp -p "$2" "$2.bak-$STAMP"; fi
    install -m 0644 "$1" "$2"
}

place "$HERE/scripts/server_ops.py" /usr/local/lib/vera3-server-ops.py
place "$HERE/infra/vera3-ops.service" /etc/systemd/system/vera3-ops.service
systemctl daemon-reload
systemctl enable vera3-ops.service
systemctl restart vera3-ops.service
systemctl is-active vera3-ops.service
