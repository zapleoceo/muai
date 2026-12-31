#!/usr/bin/env bash
# vera-backup-mark: отметка о каждой сделанной резервной копии и проверка её свежести.
#
# Отметка — маленький файл <project>.<kind>.mark в BACKUP_MARK_DIR: когда копия
# закончилась, сколько в ней байт и её sha256. Саму копию утилита не хранит, не
# меняет и не удаляет. Монитор (vera3-monitor.sh, проверка 3a3) читает отметки и
# сообщает в Офис, если отметке больше BACKUP_MARK_MAX_AGE_H часов (дефолт 26).
#
#   vera-backup-mark.sh run  <project> <kind> -- <команда…>
#       Запускает команду, её stdout без изменений идёт дальше в наш stdout, по пути
#       считаются размер и sha256. Так оборачивается pg_dump в NAS-потоке. Код возврата —
#       код команды; сбой самой отметки (нет каталога, места, прав) копию не трогает.
#       Отметка пишется только за полную непустую копию.
#   vera-backup-mark.sh file <project> <kind> <путь>
#       Отметка для уже записанного файла (secrets.tar.gz из vera-backup.sh).
#   vera-backup-mark.sh check
#       По строке на каждую несвежую, отсутствующую или битую отметку из списка
#       $BACKUP_MARK_DIR/expect. Код 0 — все свежие, 1 — есть проблемы.
#
# Ничего не включается само: каталог отметок и список expect создают руками
# (docs/deploy-ops.md, «Свежесть копий»). Нет каталога — отметки не пишутся,
# нет списка — check молчит с кодом 0.
#
# Формат отметки (UTF-8, LF, key=value):
#   # vera-backup-mark v1
#   project=vera
#   kind=db
#   finished_at=2026-12-25T19:00:05Z
#   finished_epoch=1798225205
#   size_bytes=135266304
#   sha256=<64 hex>
set -uo pipefail

BACKUP_MARK_DIR=${BACKUP_MARK_DIR:-/var/lib/vera-backup/marks}
BACKUP_MARK_MAX_AGE_H=${BACKUP_MARK_MAX_AGE_H:-26}
BACKUP_MARK_EXPECT_FILE=$BACKUP_MARK_DIR/expect   # vera.db aibroker.db vera.secrets …

is_int() { [[ "$1" =~ ^(0|[1-9][0-9]*)$ ]]; }
valid_name() { [[ "$1" =~ ^[a-z0-9][a-z0-9_-]{0,31}$ ]]; }
now_epoch() { echo "${BACKUP_MARK_NOW:-$(date +%s)}"; }

die() { echo "vera-backup-mark: $*" >&2; exit 2; }

write_mark() {  # project kind size sha
    local project=$1 kind=$2 size=$3 sha=$4 now tmp
    if [ ! -d "$BACKUP_MARK_DIR" ]; then
        echo "vera-backup-mark: WARN нет каталога $BACKUP_MARK_DIR — отметка $project.$kind не записана" >&2
        return 0
    fi
    if ! is_int "$size" || [ "$size" -eq 0 ]; then
        echo "vera-backup-mark: ERROR копия $project.$kind пустая или размер не читается («$size») — отметка не записана" >&2
        return 1
    fi
    if [[ ! "$sha" =~ ^[0-9a-f]{64}$ ]]; then
        echo "vera-backup-mark: ERROR sha256 копии $project.$kind не посчитан — отметка не записана" >&2
        return 1
    fi
    now=$(now_epoch)
    tmp=$(mktemp "$BACKUP_MARK_DIR/.$project.$kind.XXXXXX") || return 1
    {
        echo "# vera-backup-mark v1"
        echo "project=$project"
        echo "kind=$kind"
        echo "finished_at=$(date -u -d "@$now" +%Y-%m-%dT%H:%M:%SZ)"
        echo "finished_epoch=$now"
        echo "size_bytes=$size"
        echo "sha256=$sha"
    } > "$tmp" && chmod 0644 "$tmp" && mv -f "$tmp" "$BACKUP_MARK_DIR/$project.$kind.mark" || {
        rm -f "$tmp"; echo "vera-backup-mark: ERROR не записана отметка $project.$kind" >&2; return 1
    }
}

# Считает от stdin и дочитывает его до конца, даже если счётчик упал: иначе tee
# оборвал бы саму копию.
tap() {  # имя команда…
    local name=$1 value; shift
    { value=$("$@" 2>/dev/null); cat >/dev/null; echo "$name ${value%% *}"; }
}

cmd_run() {
    local project=$1 kind=$2 facts rc sent size="" sha="" key a b
    shift 2
    [ "${1:-}" != "--" ] || shift
    [ "$#" -gt 0 ] || die "run: не задана команда"
    if [ ! -d "$BACKUP_MARK_DIR" ] || ! valid_name "$project" || ! valid_name "$kind"; then
        echo "vera-backup-mark: WARN нет каталога $BACKUP_MARK_DIR или имя «$project.$kind» не по форме — копия без отметки" >&2
        exec "$@"
    fi
    # Копия идёт мимо подстановки по fd 3, итоги счётчиков — в неё по fd 4. Временных файлов нет.
    exec 3>&1
    facts=$({
        "$@" 3>&- 4>&- | tee >(tap sha sha256sum >&4) >(tap size wc -c >&4) >&3
        echo "exit ${PIPESTATUS[*]}" >&4
    } 4>&1)
    exec 3>&-
    rc=1 sent=1
    while read -r key a b; do
        case "$key" in exit) rc=$a sent=$b ;; sha) sha=$a ;; size) size=$a ;; esac
    done <<< "$facts"
    if [ "$rc" -ne 0 ]; then
        echo "vera-backup-mark: ERROR команда копии $project.$kind завершилась с кодом $rc — отметка не записана" >&2
        return "$rc"
    fi
    if [ "$sent" -ne 0 ]; then
        echo "vera-backup-mark: ERROR передача копии $project.$kind оборвалась — отметка не записана" >&2
        return 1
    fi
    write_mark "$project" "$kind" "$size" "$sha" || true
}

cmd_file() {
    local project=$1 kind=$2 path=$3 sha size
    [ -f "$path" ] || { echo "vera-backup-mark: ERROR нет файла $path — отметка $project.$kind не записана" >&2; return 1; }
    size=$(stat -c %s -- "$path") || return 1
    read -r sha _ < <(sha256sum < "$path") || return 1
    write_mark "$project" "$kind" "$size" "$sha"
}

# Значение ключа из файла отметки.
mark_value() { sed -n "s/^$2=//p" "$1" | head -n1; }

# Local files are evidence of a separate dump, never of successful NAS delivery.
sniffer_local_status() {
    local dir=${SNIFFER_LOCAL_DUMP_DIR:-/var/backups/vera/sniffer} path stamp newest=0
    for path in "$dir"/sniffer-????????-????.dump; do
        [[ -f "$path" && ! -L "$path" && -s "$path" ]] || continue
        stamp=$(stat -c %Y -- "$path" 2>/dev/null) || continue
        if (( stamp > newest && stamp <= $1 )); then newest=$stamp; fi
    done
    if (( newest > 0 )); then
        printf 'Локальный файл PostgreSQL от %s, целостность не проверена.' "$(date -u -d "@$newest" +%FT%TZ)"
    else
        printf 'Локальный файл PostgreSQL не найден.'
    fi
}

mark_problem() {
    if [[ "$1" == sniffer.db ]]; then
        echo "sniffer.db (поток NAS): $2. $(sniffer_local_status "$3")"
    else
        echo "$1: $2"
    fi
}

cmd_check() {
    local item project kind f epoch size sha now age_h limit expect problems=0
    [ -e "$BACKUP_MARK_EXPECT_FILE" ] || return 0
    expect=$(cat "$BACKUP_MARK_EXPECT_FILE" 2>/dev/null)
    if [ -z "${expect//[[:space:]]/}" ]; then
        echo "список ожидаемых отметок $BACKUP_MARK_EXPECT_FILE пуст или не читается"
        return 1
    fi
    is_int "$BACKUP_MARK_MAX_AGE_H" || BACKUP_MARK_MAX_AGE_H=26
    now=$(now_epoch)
    limit=$(( BACKUP_MARK_MAX_AGE_H * 3600 ))
    for item in $expect; do
        project=${item%%.*} kind=${item#*.}
        if ! valid_name "$project" || ! valid_name "$kind" || [ "$item" = "$project" ]; then
            echo "$item: имя в списке ожидаемых отметок не по форме <project>.<kind>"
            problems=$(( problems + 1 )); continue
        fi
        f="$BACKUP_MARK_DIR/$project.$kind.mark"
        if [ ! -f "$f" ] || [ -L "$f" ]; then
            mark_problem "$item" "отметки нет — копия ни разу не отмечена" "$now"
            problems=$(( problems + 1 )); continue
        fi
        epoch=$(mark_value "$f" finished_epoch)
        size=$(mark_value "$f" size_bytes)
        sha=$(mark_value "$f" sha256)
        if ! is_int "$epoch" || ! is_int "$size" || [ "$size" -eq 0 ] || [[ ! "$sha" =~ ^[0-9a-f]{64}$ ]]; then
            mark_problem "$item" "отметка не читается" "$now"
            problems=$(( problems + 1 )); continue
        fi
        if (( epoch > now + 300 )); then
            mark_problem "$item" "время отметки в будущем ($(date -u -d "@$epoch" +%FT%TZ))" "$now"
            problems=$(( problems + 1 )); continue
        fi
        if (( now - epoch > limit )); then
            age_h=$(( (now - epoch) / 3600 ))
            mark_problem "$item" "последней копии ${age_h} ч (порог ${BACKUP_MARK_MAX_AGE_H} ч), от $(date -u -d "@$epoch" +%FT%TZ)" "$now"
            problems=$(( problems + 1 ))
        fi
    done
    [ "$problems" -eq 0 ]
}

case "${1:-}" in
    run)
        [ "$#" -ge 4 ] || die "usage: run <project> <kind> -- <команда…>"
        shift; cmd_run "$@" ;;
    file)
        [ "$#" -eq 4 ] || die "usage: file <project> <kind> <путь>"
        valid_name "$2" && valid_name "$3" || die "имя проекта/вида не по форме [a-z0-9_-]"
        cmd_file "$2" "$3" "$4" ;;
    check)
        cmd_check ;;
    *)
        die "usage: run|file|check (см. заголовок файла)" ;;
esac
