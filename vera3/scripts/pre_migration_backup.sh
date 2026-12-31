#!/usr/bin/env bash
# pre_migration_backup.sh <файл.sql>… — проверенная копия рабочей базы перед накатом этих миграций.
#
# Зовёт apply_pending_migrations.sh до первой команды; перед ручным накатом запускают руками.
# Ненулевой код — копии нет, накатывать нельзя. Места не хватает — тоже: готовые
# копии и незавершённые следы прошлых запусков не удаляются. Восстановление: docs/deploy-ops.md, «Копия перед миграциями».
#
# Пишем непосредственно в уже подключённый защищённый NAS; локального fallback нет.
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

NAS_ROOT="${PRE_MIGRATION_NAS_ROOT:-/mnt/vera-nas-backup}"
COPIES="${PRE_MIGRATION_DIR:-$NAS_ROOT/contabo-direct/vera/predeploy}"
RESERVE_GB="${PRE_MIGRATION_RESERVE_GB:-2}"   # остаётся Postgres и подмене контейнеров
CONTAINER=vera3-postgres
work=""
log=""
step="папка $COPIES не создаётся"

nas_guard() {
    # Штатный guard проверяет точный SMB3.1.1 seal/source/rw mount.
    command -v vera-nas-backup-ready >/dev/null && vera-nas-backup-ready || return 1
    local root_path copies_path
    root_path=$(realpath -ms -- "$NAS_ROOT") || return 1
    copies_path=$(realpath -ms -- "$COPIES") || return 1
    [[ "$copies_path" == "$root_path/"* ]] || return 1
    [ "$(realpath -m -- "$NAS_ROOT")" = "$root_path" ] &&
        [ "$(realpath -m -- "$COPIES")" = "$copies_path" ] || return 1
    [ "$(findmnt -rn -M "$NAS_ROOT" -t cifs -o FSTYPE)" = cifs ]
}

guard_here() {
    nas_guard && [ "$(stat -c %d -- .)" = "$(stat -c %d -- "$NAS_ROOT")" ]
}

finish() {
    local rc=$?
    # Удаляем только свою уникальную незавершённую папку и только при живом
    # точном mount; ни одна старая копия и ни один чужой partial не удаляются.
    if [ -n "$work" ] && [[ "$work" =~ ^\.vera-pre-migration-[A-Za-z0-9]{6}$ ]] &&
        guard_here && [ -d "$work" ] && [ ! -L "$work" ]; then
        rm -rf -- "$work" || :
    fi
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
        step="мало места: свободно $(gigabytes "$free"), нужно $(gigabytes "$need"). Прошлые копии не удаляются"
        return 1
    fi
}

take_lock
trap finish EXIT
trap 'step="прервано по сроку или вручную"; exit 143' TERM INT
started=$SECONDS
step="NAS недоступен или путь копии вне защищённого mount"
nas_guard
# Один общий слот с уже работающим ежедневным direct runner. На диске — только
# lock, сама копия (и даже её partial) всегда на NAS.
step="занят слот прямого резервного копирования"
exec 8>"${PRE_MIGRATION_NAS_LOCK:-/run/vera-direct-nas-backup.lock}"
flock -w 60 8
nas_guard
mkdir -p -- "$COPIES"
# Имена SQL от ручного запуска могут быть относительными: определяем
# исключения до смены рабочего каталога на NAS.
excluded=$(unmentioned_tables "$@")
step="не создать закрытый журнал"
log=$(private_log pre-migration-backup)
cd -- "$COPIES"
guard_here
step="размер базы не прочитан"
enough_space_for_copy "$excluded"

step="не создать временную папку в $COPIES"
guard_here
work=$(mktemp -d .vera-pre-migration-XXXXXX)
step="pg_dump завершился с ошибкой"
# Сохраняем особый набор исключений именно для текущих миграций. Хешируем
# исходный поток одновременно с записью, 4 MiB на запись через CIFS.
running=$(docker ps --format '{{.Names}}')
grep -Fqx -- "$CONTAINER" <<< "$running"
guard_here
exec 7> >(sha256sum > "$work/source.sha")
hash_pid=$!
# shellcheck disable=SC2046
docker exec "$CONTAINER" pg_dump -U vera -d vera -Fc --lock-wait-timeout=60000 $(exclude_args "$excluded") 2>> "$log" \
    | tee /dev/fd/7 | dd bs=4M iflag=fullblock status=none > "$work/vera.dump"
exec 7>&-
wait "$hash_pid"
step="файл копии пуст или контейнер $CONTAINER не работает"
[ -s "$work/vera.dump" ]
sum=$(awk '{print $1}' "$work/source.sha")
[[ "$sum" =~ ^[0-9a-f]{64}$ ]]
guard_here
sync -f "$work/vera.dump"

name="vera-pre-migration-$(date -u +%Y%m%d-%H%M%S)-$$.dump"
guard_here
mv -- "$work/vera.dump" "$work/$name"
step="копия не читается (pg_restore -l)"
docker exec -i "$CONTAINER" pg_restore -l < "$work/$name" > "$work/list" 2>> "$log"
grep -qF ' TABLE DATA public schema_migrations ' "$work/list"
# Одна полная readback-проверка: pg_restore читает до конца, SHA256 считается
# по тем же байтам с NAS, а не повторным чтением всего файла.
step="копия оборвана или повреждена"
guard_here
exec 6> >(sha256sum > "$work/readback.sha")
read_pid=$!
dd if="$work/$name" bs=4M iflag=fullblock status=none \
    | tee /dev/fd/6 | docker exec -i "$CONTAINER" pg_restore -f /dev/null >> "$log" 2>&1
exec 6>&-
wait "$read_pid"
step="контрольная сумма не сошлась"
[ "$(awk '{print $1}' "$work/readback.sha")" = "$sum" ]
guard_here
printf '%s  %s\n' "$sum" "$name" > "$work/$name.sha256"
step="готовая копия не перенесена в $COPIES"
size=$(stat -c %s "$work/$name")
final="${name%.dump}-${work##*-}"
guard_here
printf 'project=vera\nsource=pre_migration\nsize_bytes=%s\nsha256=%s\nverification=source_hash_nas_readback_pg_restore_full\n' "$size" "$sum" > "$work/COMPLETE"
sync -f "$work/COMPLETE"
guard_here
[ ! -e "$final" ] && [ ! -L "$final" ]
mv -T -n -- "$work" "$final"
[ ! -e "$work" ] && [ -f "$final/COMPLETE" ]
work=""
guard_here

echo "копия базы перед миграциями проверена: $name, $(gigabytes "$size"), $((SECONDS - started))с; путь $COPIES/$final"
[ -z "$excluded" ] || echo "в копии НЕТ данных $excluded: миграции их не трогают, таблица пересчитывается из events"
