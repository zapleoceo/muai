#!/usr/bin/env bash
# pre_migration_prune.sh — оставить две самые свежие копии базы, снятые перед миграциями.
#
# Зовёт apply_pending_migrations.sh после того, как все миграции накатаны: при сбое остаются все копии.
# Возраст берётся из имени, а не из времени файла: его меняет любое копирование.
# Трогает только vera-pre-migration-<дата>-<время>-<pid>.dump и .sha256. Остальное в папке чужое.
set -euo pipefail
export LC_ALL=C

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../infra/deploy_lock.sh
source "$HERE/../infra/deploy_lock.sh"
COPIES="${PRE_MIGRATION_DIR:-/var/backups/vera-adhoc}"
KEEP=2   # решение владельца от 29.12.2026

take_lock
copies=()
for path in "$COPIES"/vera-pre-migration-*.dump; do   # раскрывается по порядку имён, старые первыми
    [[ "${path##*/}" =~ ^vera-pre-migration-[0-9]{8}-[0-9]{6}-[0-9]+\.dump$ ]] || continue
    # Без .sha256 копия не проверена: место исправной не занимает и здесь не удаляется.
    [ -f "$path" ] && [ ! -L "$path" ] && [ -f "$path.sha256" ] && copies+=("$path")
done
for ((i = 0; i < ${#copies[@]} - KEEP; i++)); do
    rm -f -- "${copies[i]}" "${copies[i]}.sha256"   # сначала копия: без суммы её больше никто не уберёт
    echo "старая копия базы удалена: ${copies[i]##*/}"
done
