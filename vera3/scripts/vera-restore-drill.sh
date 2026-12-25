#!/usr/bin/env bash
# vera-restore-drill: учебное восстановление резервной копии БД в отдельном временном
# контейнере Postgres и сверка числа строк главных таблиц. Итог — в Офис, не владельцу.
#
#   vera-restore-drill.sh --dump <файл pg_dump -Fc> [--sha256 <hex>] [--no-report]
#
# Рабочий контейнер только читается: образ, размер таблиц и count(*) в режиме read only.
# Копия восстанавливается рядом: тот же образ, без сети, со своим пределом памяти и
# процессора; при нехватке памяти на сервере ядро снимает его первым. Данные лежат в
# анонимном томе, он удаляется вместе с контейнером. Контейнер сам завершается по сроку,
# даже если скрипт убит через kill -9.
#
# Места или памяти с запасом нет — учение не начинается. За местом следим и по ходу.
# Блокировка не даёт запустить второе учение; остатки прошлого находим по метке $LABEL.
# Ошибка pg_restore выводится кодом и видом: в её тексте бывают значения полей.
#
# Код возврата: 0 — сошлось, 1 — копия плохая, 2 — ошибка запуска или хэш не совпал,
# 3 — не проверено (ресурсы, срок, занято). Подробности: docs/deploy-ops.md, «Свежесть копий».
set -uo pipefail
export LC_ALL=C.UTF-8

LIVE_CONTAINER=${DRILL_LIVE_CONTAINER:-vera3-postgres}
LIVE_DB=${DRILL_LIVE_DB:-vera}
DB_USER=${DRILL_USER:-vera}
TABLES=${DRILL_TABLES:-events entities event_entities usage_log app_control gmail_accounts}
# Данных этих таблиц в ночной копии нет (VERA_EXCLUDE): число строк только печатаем.
INFO_TABLES=${DRILL_INFO_TABLES:-event_embeddings}
TOLERANCE_PCT=${DRILL_TOLERANCE_PCT:-5}
TOLERANCE_ROWS=${DRILL_TOLERANCE_ROWS:-20}
MEMORY_MB=${DRILL_MEMORY_MB:-768}
MEMORY_RESERVE_MB=${DRILL_MEMORY_RESERVE_MB:-1024}
DISK_RESERVE_MB=${DRILL_DISK_RESERVE_MB:-5120}
MAX_S=${DRILL_MAX_S:-3600}
LOCK=${DRILL_LOCK:-/var/lock/vera-restore-drill.lock}
MEMINFO=${DRILL_MEMINFO:-/proc/meminfo}
NOTICE_CONTAINER=${DRILL_NOTICE_CONTAINER:-vera3-bot-telegram}
LABEL=vera.restore-drill=1
RUN="$(date +%s)-$$"
NAME="vera-restore-drill-$RUN"
DUMP="" SHA256="" REPORT=1

is_int() { [[ "$1" =~ ^(0|[1-9][0-9]{0,17})$ ]]; }
die() { echo "vera-restore-drill: $*" >&2; exit 2; }

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dump|--sha256)
            [ "$#" -ge 2 ] && [ -n "$2" ] || die "у $1 нет значения"
            if [ "$1" = --dump ]; then DUMP=$2; else SHA256=${2,,}; fi
            shift 2 ;;
        --no-report) REPORT=0; shift ;;
        *) die "неизвестный параметр «$1»" ;;
    esac
done

[ -n "$DUMP" ] || die "нужен --dump <файл>"
[ -f "$DUMP" ] && [ -r "$DUMP" ] || die "нет файла копии $DUMP"
[ -z "$SHA256" ] || [[ "$SHA256" =~ ^[0-9a-f]{64}$ ]] || die "--sha256 не похож на sha256"
for v in TOLERANCE_PCT TOLERANCE_ROWS MEMORY_MB MEMORY_RESERVE_MB DISK_RESERVE_MB MAX_S; do
    is_int "${!v}" || die "DRILL_$v не целое («${!v}»)"
done
for t in $TABLES $INFO_TABLES; do
    [[ "$t" =~ ^[a-z_][a-z0-9_]*$ ]] || die "имя таблицы «$t» не по форме"
done

command -v flock >/dev/null 2>&1 || die "нет flock"
{ exec 9>"$LOCK"; } 2>/dev/null || die "не открыть блокировку $LOCK"
if ! flock -n 9; then
    echo "Учебное восстановление: НЕ ПРОВЕРЕНО — уже идёт другое учение."
    exit 3
fi

# Под блокировкой любой контейнер с нашей меткой — свой или оставшийся от прерванного запуска.
drill_containers() { timeout -k 5 60 docker ps -aq --filter "label=$LABEL"; }
remove_containers() {
    local ids
    ids=$(drill_containers 2>/dev/null) || return 1
    [ -n "$ids" ] || return 0
    # shellcheck disable=SC2086
    timeout -k 5 120 docker rm -f -v $ids >/dev/null 2>&1
    ids=$(drill_containers 2>/dev/null) && [ -z "$ids" ]
}
trap 'remove_containers' EXIT
trap 'echo "Учебное восстановление: НЕ ПРОВЕРЕНО — прервано."; exit 143' TERM INT HUP

finish() {  # код текст
    local code=$1 text=$2 word
    if ! remove_containers; then
        text+=" Временный контейнер не удалён, удалить вручную по метке $LABEL."
        [ "$code" -ne 0 ] || code=1
    fi
    case "$code" in 0) word=ОК ;; 3) word="НЕ ПРОВЕРЕНО" ;; *) word=ПРОВАЛ ;; esac
    text="Учебное восстановление: $word — $text"
    echo "$text"
    if [ "$REPORT" = 1 ]; then
        timeout -k 5 60 docker exec "$NOTICE_CONTAINER" python -m vera_shared.office.monitor_notice \
            "monitor:restore_drill:$code:$RUN" "$text" >/dev/null 2>&1 \
            || echo "WARN: итог учебного восстановления не принят Офисом" >&2
    fi
    exit "$code"
}

live_sql() {  # читающий запрос к рабочей базе; срок действует и на стороне сервера
    timeout -k 5 90 docker exec \
        -e PGOPTIONS='-c default_transaction_read_only=on -c statement_timeout=60s -c lock_timeout=5s -c max_parallel_workers_per_gather=0' \
        "$LIVE_CONTAINER" psql -U "$DB_USER" -d "$LIVE_DB" -v ON_ERROR_STOP=1 -qtAXc "$1" 2>/dev/null \
        | tr -d '[:space:]'
}
copy_sql() {
    timeout -k 5 300 docker exec "$NAME" psql -U "$DB_USER" -d "$LIVE_DB" -v ON_ERROR_STOP=1 -qtAXc "$1" 2>/dev/null \
        | tr -d '[:space:]'
}
copy_ready() {
    # По TCP: на время initdb образ поднимает сервер только на сокете.
    timeout -k 5 10 docker exec "$NAME" pg_isready -q -h 127.0.0.1 -U "$DB_USER" -d "$LIVE_DB" >/dev/null 2>&1
}
free_disk_mb() { df -Pm -- "$docker_root" 2>/dev/null | awk 'NR == 2 { print $4 }'; }
free_memory_mb() { awk '$1 == "MemAvailable:" { print int($2 / 1024) }' "$MEMINFO" 2>/dev/null; }

# Печатает «<код> <вид>». Вид берётся из первой строки ошибки без текста в кавычках.
restore_copy() {
    {
        docker exec -i "$NAME" pg_restore -U "$DB_USER" -d "$LIVE_DB" \
            --no-owner --no-privileges --exit-on-error < "$DUMP" 2>&1 >/dev/null
        echo "drill-exit $?"
    } | LC_ALL=C awk '
        /^drill-exit [0-9]+$/ { code = $2; next }
        kind == "" && /^pg_restore: error: / {
            s = $0; gsub(/"[^"]*"/, "", s); sub(/".*/, "", s); kind = "other"
            if (s ~ /No space left|could not extend/) kind = "space"
            else if (s ~ /server closed|terminating connection|connection to server|lost synchronization|out of memory/) kind = "server"
            else if (s ~ /input file|end of file|magic string|decompress|uncompress|unsupported version|valid archive/) kind = "archive"
            else if (s ~ /extension/) kind = "extension"
            else if (s ~ /violates|unique index/) kind = "constraint"
            else if (s ~ /invalid|out of range|missing data|extra data|COPY failed/) kind = "data"
            else if (s ~ /does not exist|already exists/) kind = "schema"
        }
        END { if (code == "") code = 255; print code, (kind == "" ? "server" : kind) }'
}

remove_containers || finish 3 "не убран контейнер прошлого запуска или не отвечает Docker."

name=$(basename -- "$DUMP")
size=$(stat -c %s -- "$DUMP")
if [ -n "$SHA256" ] && [ "$(sha256sum < "$DUMP" | cut -d' ' -f1)" != "$SHA256" ]; then
    finish 2 "sha256 копии $name не совпал с отметкой, восстановление не начато."
fi

image=$(timeout -k 5 30 docker inspect -f '{{.Image}}' "$LIVE_CONTAINER" 2>/dev/null) && [ -n "$image" ] \
    || finish 3 "не прочитан образ $LIVE_CONTAINER."
docker_root=$(timeout -k 5 30 docker info -f '{{.DockerRootDir}}' 2>/dev/null) && [ -n "$docker_root" ] \
    || finish 3 "не прочитан каталог Docker."

mem=$(free_memory_mb)
is_int "$mem" || finish 3 "не измерена свободная память."
need_mem=$(( MEMORY_MB + MEMORY_RESERVE_MB ))
(( mem >= need_mem )) || finish 3 "мало памяти: свободно $mem МБ, нужно $need_mem МБ. Восстановление не начато."

live_bytes=$(live_sql "SELECT coalesce(sum(pg_total_relation_size(c.oid)), 0)::bigint FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'm') AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
      AND c.relname <> ALL (string_to_array('$INFO_TABLES', ' '))")
disk=$(free_disk_mb)
is_int "$live_bytes" && is_int "$disk" || finish 3 "не измерены размер базы или свободное место."
# Пятая часть сверху и 1 ГБ на журнал и служебные файлы самого Postgres.
need_disk=$(( live_bytes / 1048576 * 12 / 10 + 1024 + DISK_RESERVE_MB ))
(( disk >= need_disk )) || finish 3 "мало места: свободно $disk МБ, нужно $need_disk МБ. Восстановление не начато."

started=$SECONDS
# Журнал контейнера выключен: Postgres пишет туда строки с ошибками вместе с данными.
timeout -k 5 120 docker run -d --rm --pull never --name "$NAME" --label "$LABEL" \
    --network none --memory "${MEMORY_MB}m" --memory-swap "${MEMORY_MB}m" --cpus 1 \
    --pids-limit 128 --oom-score-adj 1000 --log-driver none -v /var/lib/postgresql/data \
    -e POSTGRES_USER="$DB_USER" -e POSTGRES_DB="$LIVE_DB" -e POSTGRES_HOST_AUTH_METHOD=trust \
    --entrypoint timeout "$image" -s INT -k 30 "$(( MAX_S + 60 ))" docker-entrypoint.sh postgres \
    -c listen_addresses=127.0.0.1 -c shared_buffers=128MB -c max_wal_size=512MB -c fsync=off \
    -c full_page_writes=off -c autovacuum=off -c max_parallel_workers_per_gather=0 \
    -c max_parallel_maintenance_workers=0 >/dev/null 2>&1 \
    || finish 3 "временный контейнер не запустился."
until copy_ready; do
    (( SECONDS - started < 120 )) || finish 3 "временный Postgres не поднялся за 2 минуты."
    sleep 1
done

exec 8< <(restore_copy)
result=""
while :; do
    IFS= read -r -t 2 -u 8 result
    rc=$?
    (( rc > 128 )) || break
    (( SECONDS - started < MAX_S )) || finish 3 "восстановление $name не уложилось в $MAX_S с."
    disk=$(free_disk_mb)
    is_int "$disk" && (( disk >= DISK_RESERVE_MB )) \
        || finish 3 "остановлено по ходу: свободного места осталось ${disk:-?} МБ при запасе $DISK_RESERVE_MB МБ."
done
exec 8<&-
code=${result%% *} kind=${result#* }
if [ "$code" != 0 ]; then
    where="$name не восстановилась, pg_restore: код ${code:-?}, вид ${kind:-server}"
    case "${kind:-server}" in
        server) finish 3 "$where (временный Postgres остановился или отключился)." ;;
        space) finish 3 "$where (кончилось место)." ;;
        archive) finish 1 "$where (файл повреждён или не того формата)." ;;
        *) finish 1 "$where." ;;
    esac
fi

problems="" unread="" lines=""
for t in $TABLES; do
    restored=$(copy_sql "SELECT count(*) FROM $t")
    if ! is_int "$restored"; then
        copy_ready || finish 3 "временный Postgres остановился во время сверки $name."
        problems+="$t: в копии не читается; "; continue
    fi
    live=$(live_sql "SELECT count(*) FROM $t")
    if ! is_int "$live"; then unread+="$t "; continue; fi
    lines+="$t $restored/$live; "
    big=$(( live > restored ? live : restored ))
    diff=$(( live > restored ? live - restored : restored - live ))
    allowed=$(( big * TOLERANCE_PCT / 100 ))
    (( allowed >= TOLERANCE_ROWS )) || allowed=$TOLERANCE_ROWS
    if (( live > 0 && restored == 0 )); then
        problems+="$t: в копии пусто при $live в рабочей; "
    elif (( diff > allowed )); then
        problems+="$t: копия $restored, рабочая $live, допуск $allowed; "
    fi
done
for t in $INFO_TABLES; do
    restored=$(copy_sql "SELECT count(*) FROM $t")
    lines+="$t ${restored:-?} (не сверяется); "
done
lines=${lines%; }

[ -z "$problems" ] || finish 1 "$name: ${problems%; }. Строки копия/рабочая: $lines."
[ -z "$unread" ] || finish 3 "$name: в рабочей базе не прочитаны ${unread% }. Строки копия/рабочая: $lines."
finish 0 "$name ($size байт) восстановлена за $(( SECONDS - started )) с. Строки копия/рабочая: $lines."
