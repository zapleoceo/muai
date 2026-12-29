#!/usr/bin/env bash
# pre_migration_backup.sh <файл.sql>… — проверенная копия рабочей базы перед накатом этих миграций.
#
# Зовёт apply_pending_migrations.sh до первой команды; перед ручным накатом запускают руками.
# Ненулевой код — копии нет, накатывать нельзя. Места не хватает — тоже: готовые
# копии этот скрипт не удаляет, лишние убирает pre_migration_prune.sh после удачного наката. Восстановление: docs/deploy-ops.md, «Копия перед миграциями».
#
# Папка не /var/backups/vera: её файлы открыты группе NAS. И не /var/www/vera3: её чистит rsync --delete.
set -euo pipefail
export LC_ALL=C
umask 077

[ $# -gt 0 ] || { echo "использование: pre_migration_backup.sh файл.sql…" >&2; exit 2; }
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=private_log.sh
source "$HERE/private_log.sh"
# shellcheck source=../infra/deploy_lock.sh
source "$HERE/../infra/deploy_lock.sh"
# Отсюда dump, exclude_args и список воспроизводимых таблиц VERA_EXCLUDE.
# shellcheck source=vera-backup.sh
source "$HERE/vera-backup.sh"

COPIES="${PRE_MIGRATION_DIR:-/var/backups/vera-adhoc}"
RESERVE_GB="${PRE_MIGRATION_RESERVE_GB:-2}"   # остаётся Postgres и подмене контейнеров
CONTAINER=vera3-postgres
work=""
log=""
step="папка $COPIES не создаётся"

finish() {
    local rc=$?
    # Недописанный файл — не копия. Готовые копии уже переименованы из этой папки.
    [ -z "$work" ] || rm -rf -- "$work"
    [ "$rc" -eq 0 ] || echo "ПЛОХО: копия базы не снята: $step.${log:+ Подробно на сервере: $log}"
}

gigabytes() { awk -v b="$1" 'BEGIN { printf "%.2f ГБ", b / 1073741824 }'; }

# Список таблиц, данные которых не нужны: их не упоминает ни одна из миграций.
unmentioned_tables() {
    local table csv=""
    for table in ${VERA_EXCLUDE//,/ }; do
        if grep -qiF -- "$table" "$@"; then
            continue
        elif [ $? -eq 1 ]; then
            csv+="${csv:+,}$table"
        fi
    done
    echo "$csv"
}

# Верхняя оценка: таблицы без индексов, в копии они сжаты.
enough_space_for_copy() {
    local excluded="$1" size free need
    size=$(docker exec "$CONTAINER" psql -U vera -d vera -v ON_ERROR_STOP=1 -tAc \
        "SELECT coalesce(sum(pg_table_size(c.oid)), 0)::bigint FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE c.relkind IN ('r', 'm') AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
           AND c.relname <> ALL (string_to_array('$excluded', ','))" 2>> "$log" | tr -d '[:space:]')
    free=$(df -B1 --output=avail "$COPIES" | tail -n 1 | tr -d '[:space:]')
    if ! [[ "$size" =~ ^[0-9]+$ && "$free" =~ ^[0-9]+$ ]]; then
        step="не измерены размер базы или свободное место"
        return 1
    fi
    need=$((size + RESERVE_GB * 1073741824))
    if ((free < need)); then
        step="мало места: свободно $(gigabytes "$free"), нужно $(gigabytes "$need"). Прошлые копии в $COPIES занимают"
        step+=" $(gigabytes "$(du -sb "$COPIES" | cut -f1)"), старше двух свежих уберёт удачный накат"
        return 1
    fi
}

take_lock
trap finish EXIT
trap 'step="прервано по сроку или вручную"; exit 143' TERM INT
started=$SECONDS
mkdir -p "$COPIES"
chmod 700 "$COPIES"
step="не создать закрытый журнал"
log=$(private_log pre-migration-backup)
step="недописанная прошлая копия в $COPIES не удалилась"
rm -rf -- "$COPIES"/.vera-pre-migration-??????   # недописанное после kill -9; готовых копий тут не бывает
step="размер базы не прочитан"
excluded=$(unmentioned_tables "$@")
enough_space_for_copy "$excluded"

step="не создать временную папку в $COPIES"
work=$(mktemp -d "$COPIES/.vera-pre-migration-XXXXXX")
step="pg_dump завершился с ошибкой"
# Подоболочка: dump обрывает скрипт на первой ошибке, а сказать о ней должен finish.
# shellcheck disable=SC2046
(dump "$CONTAINER" vera vera "$work" --lock-wait-timeout=60000 $(exclude_args "$excluded"); exit "$dump_failed") >> "$log" 2>&1
step="файл копии пуст или контейнер $CONTAINER не работает"
[ -s "$work/vera.dump" ]

name="vera-pre-migration-$(date -u +%Y%m%d-%H%M%S)-$$.dump"
mv -- "$work/vera.dump" "$work/$name"
step="контрольная сумма не посчитана"
sum=$(sha256sum < "$work/$name" | cut -d' ' -f1)
echo "$sum  $name" > "$work/$name.sha256"
step="копия не читается (pg_restore -l)"
docker exec -i "$CONTAINER" pg_restore -l < "$work/$name" > "$work/list" 2>> "$log"
grep -qF ' TABLE DATA public schema_migrations ' "$work/list"
# Оглавление лежит в начале файла: обрыв посередине виден, только если прочитать всё.
step="копия оборвана или повреждена"
docker exec -i "$CONTAINER" pg_restore -f /dev/null < "$work/$name" >> "$log" 2>&1
step="контрольная сумма не сошлась"
(cd "$work" && sha256sum --status -c "$name.sha256")
step="готовая копия не перенесена в $COPIES"
chmod 600 "$work/$name" "$work/$name.sha256"
mv -- "$work/$name.sha256" "$COPIES/"
mv -- "$work/$name" "$COPIES/"

echo "копия базы перед миграциями проверена: $name, $(gigabytes "$(stat -c %s "$COPIES/$name")"), $((SECONDS - started))с"
[ -z "$excluded" ] || echo "в копии НЕТ данных $excluded: миграции их не трогают, таблица пересчитывается из events"
