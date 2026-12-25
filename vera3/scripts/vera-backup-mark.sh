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
#       считаются размер и sha256. Отметка пишется, только если команда, передача и
#       подсчёт завершились успешно и копия не пустая. Код возврата — код команды
#       (или 1, если подвела передача). Так оборачивается pg_dump в NAS-потоке.
#   vera-backup-mark.sh file <project> <kind> <путь>
#       Отметка для уже записанного файла (secrets.tar.gz из vera-backup.sh).
#   vera-backup-mark.sh check
#       По строке на каждую несвежую, отсутствующую или битую отметку из
#       BACKUP_MARK_EXPECT. Код 0 — все свежие, 1 — есть проблемы.
#
# Каталог отметок утилита НЕ создаёт: его создаёт установка (docs/deploy-ops.md,
# «Свежесть копий»). Нет каталога — run/file пишут предупреждение в stderr и
# не мешают копии, check молчит с кодом 0 (проверка ещё не включена).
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
BACKUP_MARK_EXPECT=${BACKUP_MARK_EXPECT-vera.db aibroker.db stepan2.db sniffer.db vera.secrets aibroker.secrets stepan2.secrets}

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

cmd_run() {
    local project=$1 kind=$2 work rc=0 tee_rc sha size p_sha p_size
    shift 2
    [ "${1:-}" = "--" ] && shift
    [ "$#" -gt 0 ] || die "run: не задана команда"
    work=$(mktemp -d) || die "run: нет временного каталога"
    mkfifo "$work/sha.in" "$work/size.in" || { rm -rf "$work"; die "run: mkfifo не удался"; }
    sha256sum < "$work/sha.in" > "$work/sha" & p_sha=$!
    wc -c < "$work/size.in" > "$work/size" & p_size=$!
    "$@" | tee "$work/sha.in" "$work/size.in"
    local -a st=("${PIPESTATUS[@]}")
    rc=${st[0]} tee_rc=${st[1]}
    wait "$p_sha" || tee_rc=1
    wait "$p_size" || tee_rc=1
    sha="" size=""
    [ -f "$work/sha" ] && read -r sha _ < "$work/sha"
    [ -f "$work/size" ] && read -r size < "$work/size"
    rm -rf "$work"
    if [ "$rc" -ne 0 ]; then
        echo "vera-backup-mark: ERROR команда копии $project.$kind завершилась с кодом $rc — отметка не записана" >&2
        return "$rc"
    fi
    if [ "$tee_rc" -ne 0 ]; then
        echo "vera-backup-mark: ERROR передача копии $project.$kind оборвалась — отметка не записана" >&2
        return 1
    fi
    write_mark "$project" "$kind" "$size" "$sha"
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

cmd_check() {
    local item project kind f epoch size sha now age_h limit problems=0
    [ -d "$BACKUP_MARK_DIR" ] || return 0
    is_int "$BACKUP_MARK_MAX_AGE_H" || BACKUP_MARK_MAX_AGE_H=26
    now=$(now_epoch)
    limit=$(( BACKUP_MARK_MAX_AGE_H * 3600 ))
    for item in $BACKUP_MARK_EXPECT; do
        project=${item%%.*} kind=${item#*.}
        if ! valid_name "$project" || ! valid_name "$kind" || [ "$item" = "$project" ]; then
            echo "$item: имя в BACKUP_MARK_EXPECT не по форме <project>.<kind>"
            problems=$(( problems + 1 )); continue
        fi
        f="$BACKUP_MARK_DIR/$project.$kind.mark"
        if [ ! -f "$f" ] || [ -L "$f" ]; then
            echo "$project.$kind: отметки нет — копия ни разу не отмечена"
            problems=$(( problems + 1 )); continue
        fi
        epoch=$(mark_value "$f" finished_epoch)
        size=$(mark_value "$f" size_bytes)
        sha=$(mark_value "$f" sha256)
        if ! is_int "$epoch" || ! is_int "$size" || [ "$size" -eq 0 ] || [[ ! "$sha" =~ ^[0-9a-f]{64}$ ]]; then
            echo "$project.$kind: отметка не читается"
            problems=$(( problems + 1 )); continue
        fi
        if (( epoch > now + 300 )); then
            echo "$project.$kind: время отметки в будущем ($(date -u -d "@$epoch" +%FT%TZ))"
            problems=$(( problems + 1 )); continue
        fi
        if (( now - epoch > limit )); then
            age_h=$(( (now - epoch) / 3600 ))
            echo "$project.$kind: последней копии ${age_h} ч (порог ${BACKUP_MARK_MAX_AGE_H} ч), от $(date -u -d "@$epoch" +%FT%TZ)"
            problems=$(( problems + 1 ))
        fi
    done
    [ "$problems" -eq 0 ]
}

case "${1:-}" in
    run)
        [ "$#" -ge 3 ] || die "usage: run <project> <kind> -- <команда…>"
        valid_name "$2" && valid_name "$3" || die "имя проекта/вида не по форме [a-z0-9_-]"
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
