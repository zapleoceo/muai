#!/usr/bin/env bash
# apply_pending_migrations.sh — накатить всё, чего нет в учёте, по порядку имён.
#
# Зовётся выкладкой после сборки образов и до подмены контейнеров (infra/deploy.sh).
# Сначала просматривает ВСЕ ненакатанные файлы и только потом катит: разрушающая миграция
# без метки останавливает накат до первой команды, а не посередине.
#
# Коды: 0 — накатано или нечего; 1 — ошибка наката или нечитаемый учёт; 3 — разрушающая без метки.
set -euo pipefail
export LC_ALL=C   # порядок файлов не зависит от локали сервера

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MIGRATIONS_DIR="${MIGRATIONS_DIR:-$HERE/../infra/migrations}"
# shellcheck source=migration_lib.sh
source "$HERE/migration_lib.sh"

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
        return 1
    fi
    # Пустой учёт на живой базе — потеря таблицы, а не «ничего не накатано»: не катить всё заново.
    if [ -z "${applied//[[:space:]]/}" ]; then
        echo "ПЛОХО: учёт миграций пуст, накат с нуля выкладка не делает"
        return 1
    fi
    for file in "$MIGRATIONS_DIR"/*.sql; do
        [ -f "$file" ] || continue
        version=$(basename "$file" .sql)
        grep -qxF -- "$version" <<< "$applied" && continue
        if deferred_until "$file"; then
            echo "отложена, пропускаю: $version ($(grep -m1 -oE '^-- deferred-until: [0-9-]+' "$file"))"
            continue
        fi
        found=$(destructive_statements "$file")
        if [ -n "$found" ] && ! destructive_allowed "$file"; then
            echo "ПЛОХО $version удаляет данные и не помечена:"
            sed 's/^/      /' <<< "$found"
            blocked=1
            continue
        fi
        pending+=("$file")
    done
    if [ "$blocked" -ne 0 ]; then
        echo "Ни одна миграция не накатана. Если удаление намеренное и прошлая версия кода без этих"
        echo "данных работает, добавьте в файл строку «-- destructive-ok: причина»."
        return 3
    fi
    if [ "${#pending[@]}" -eq 0 ]; then
        echo "ненакатанных миграций нет"
        return 0
    fi
    for file in "${pending[@]}"; do
        if ! bash "$HERE/apply_migration.sh" "$file" < /dev/null; then
            echo "ПЛОХО: миграция $(basename "$file" .sql) не накатилась, следующие не запускались"
            return 1
        fi
    done
}

main
