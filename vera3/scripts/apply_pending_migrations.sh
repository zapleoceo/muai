#!/usr/bin/env bash
# apply_pending_migrations.sh — накатить всё, чего нет в учёте, по порядку имён.
#
# Зовётся выкладкой после сборки образов и до подмены контейнеров (infra/deploy.sh).
# Сначала просматривает ВСЕ ненакатанные файлы и только потом катит: опасная миграция
# без метки останавливает накат до первой команды, а не посередине. Затем снимает и проверяет копию
# базы (pre_migration_backup.sh): без неё не катит. Нечего накатывать — копию не делает.
# После удачного наката остаются две свежие копии (pre_migration_prune.sh).
#
# Коды: 0 — накатано или нечего; 1 — ошибка наката; 3 — опасная без метки;
# 4 — база не готова: учёт не читается или нет копии, миграции ни при чём; 15 — идёт выкладка; 17 — замок не открывается.
set -euo pipefail
export LC_ALL=C   # порядок файлов не зависит от локали сервера

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MIGRATIONS_DIR="${MIGRATIONS_DIR:-$HERE/../infra/migrations}"
# shellcheck source=migration_lib.sh
source "$HERE/migration_lib.sh"
# shellcheck source=../infra/deploy_lock.sh
source "$HERE/../infra/deploy_lock.sh"

applied_versions() {
    docker exec vera3-postgres psql -U vera -d vera -v ON_ERROR_STOP=1 -tAc \
        "SELECT version FROM schema_migrations"
}

main() {
    local applied file version found
    local -a pending=()
    local blocked=0
    if ! applied=$(applied_versions); then
        echo "ПЛОХО: учёт миграций не читается (postgres недоступен или нет schema_migrations)"
        return 4
    fi
    # Пустой учёт на живой базе — потеря таблицы, а не «ничего не накатано»: не катить всё заново.
    if [ -z "${applied//[[:space:]]/}" ]; then
        echo "ПЛОХО: учёт миграций пуст, накат с нуля выкладка не делает"
        return 4
    fi
    for file in "$MIGRATIONS_DIR"/*.sql; do
        [ -f "$file" ] || continue
        version=$(basename "$file" .sql)
        grep -qxF -- "$version" <<< "$applied" && continue
        if deferred_until "$file"; then
            echo "отложена, пропускаю: $version ($(grep -m1 -oE '^-- deferred-until: [0-9-]+' "$file"))"
            continue
        fi
        if ! found=$(unmarked_statements "$file"); then
            echo "ПЛОХО: $version не удалось проверить (migration_scan.py), накат не начинаю"
            return 1
        fi
        if [ -n "$found" ]; then
            echo "ПЛОХО $version: нет метки для команд"
            sed 's/^/      /' <<< "$found"
            blocked=1
            continue
        fi
        pending+=("$file")
    done
    if [ "$blocked" -ne 0 ]; then
        echo "Ни одна миграция не накатана. destructive-ok — удаление данных, breaks-previous-ok — изменение,"
        echo "которое ломает прошлую версию кода, а на неё вернёт откат. Если это учтено, добавьте в файл"
        echo "строку «-- <метка>: причина» (docs/deploy-ops.md, «Миграции»)."
        return 3
    fi
    if [ "${#pending[@]}" -eq 0 ]; then
        echo "ненакатанных миграций нет"
        return 0
    fi
    # Свой срок: копия не должна съесть 25 минут job в CI вместе с временем на подмену и возврат.
    if ! timeout -k 10 "${PRE_MIGRATION_TIMEOUT_S:-600}" bash "$HERE/pre_migration_backup.sh" "${pending[@]}" < /dev/null; then
        echo "ПЛОХО: проверенной копии базы нет, ни одна миграция не запущена (срок копии ${PRE_MIGRATION_TIMEOUT_S:-600}с)"
        return 4
    fi
    for file in "${pending[@]}"; do
        if ! bash "$HERE/apply_migration.sh" "$file" < /dev/null; then
            echo "ПЛОХО: миграция $(basename "$file" .sql) не накатилась, следующие не запускались"
            return 1
        fi
    done
    # Миграции уже в базе: сбой уборки не повод останавливать выкладку.
    bash "$HERE/pre_migration_prune.sh" < /dev/null || echo "ВНИМАНИЕ: старые копии базы не убраны"
}

take_lock
main
