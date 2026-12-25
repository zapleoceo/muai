#!/usr/bin/env bash
# vera-restore-drill: учебное восстановление резервной копии БД во ВРЕМЕННУЮ базу
# и сверка числа строк главных таблиц. Итог — в Офис (координатору), не владельцу.
#
#   vera-restore-drill.sh --dump <файл pg_dump -Fc> [--sha256 <hex>] [--no-report]
#
# Что делает, по шагам:
#   1. если задан --sha256 (или DRILL_SHA256) — сверяет хэш файла копии;
#   2. создаёт временную базу vera_restore_drill_<epoch>_<pid> в контейнере
#      DRILL_CONTAINER (дефолт vera3-postgres) и восстанавливает в неё копию;
#   3. считает строки таблиц DRILL_TABLES во временной базе и — одной читающей
#      транзакцией READ ONLY — в рабочей базе DRILL_LIVE_DB (дефолт vera);
#   4. расхождение больше DRILL_TOLERANCE_PCT процентов (дефолт 5), пустая таблица
#      в копии при непустой рабочей или отсутствующая таблица — провал;
#   5. удаляет временную базу (trap, и при ошибке тоже);
#   6. итог одной строкой в stdout и в Офис через vera_shared.office.monitor_notice
#      (тот же путь, что у тревог монитора). --no-report / DRILL_REPORT=0 — только stdout.
#
# Рабочую базу скрипт не меняет: в неё уходят только SELECT count(*) в транзакции
# READ ONLY. Удаляет он только базу, которую сам создал в этом прогоне, и только с
# именем по шаблону ^vera_restore_drill_[0-9]+_[0-9]+$. Файл копии только читается.
# event_embeddings в ночной дамп не входит (VERA_EXCLUDE), её число строк печатается
# для сведения и не сверяется.
#
# Код возврата: 0 — копия восстановилась и сошлась, 1 — провал сверки или
# восстановления, 2 — ошибка запуска (нет файла, хэш не совпал, неверные параметры).
# Расписание (раз в месяц) и откуда брать файл копии — docs/deploy-ops.md, «Учебное восстановление».
set -uo pipefail

DRILL_CONTAINER=${DRILL_CONTAINER:-vera3-postgres}
DRILL_USER=${DRILL_USER:-vera}
DRILL_LIVE_DB=${DRILL_LIVE_DB:-vera}
DRILL_TABLES=${DRILL_TABLES:-events entities event_entities usage_log app_control gmail_accounts}
DRILL_INFO_TABLES=${DRILL_INFO_TABLES:-event_embeddings}
DRILL_TOLERANCE_PCT=${DRILL_TOLERANCE_PCT:-5}
DRILL_REPORT=${DRILL_REPORT:-1}
DRILL_NOTICE_CONTAINER=${DRILL_NOTICE_CONTAINER:-vera3-bot-telegram}
DRILL_SHA256=${DRILL_SHA256:-}
DUMP=""

is_int() { [[ "$1" =~ ^(0|[1-9][0-9]*)$ ]]; }
die() { echo "vera-restore-drill: $*" >&2; exit 2; }

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dump) DUMP=${2:-}; shift 2 ;;
        --sha256) DRILL_SHA256=${2:-}; shift 2 ;;
        --no-report) DRILL_REPORT=0; shift ;;
        *) die "неизвестный параметр «$1»" ;;
    esac
done

[ -n "$DUMP" ] || die "нужен --dump <файл>"
[ -f "$DUMP" ] && [ -r "$DUMP" ] || die "нет файла копии $DUMP"
is_int "$DRILL_TOLERANCE_PCT" || die "DRILL_TOLERANCE_PCT не целое («$DRILL_TOLERANCE_PCT»)"
for t in $DRILL_TABLES $DRILL_INFO_TABLES; do
    [[ "$t" =~ ^[a-z_][a-z0-9_]*$ ]] || die "имя таблицы «$t» не по форме"
done
[[ "$DRILL_LIVE_DB" =~ ^[a-z_][a-z0-9_]*$ ]] || die "имя рабочей базы не по форме"

TMPDB="vera_restore_drill_$(date +%s)_$$"
[[ "$TMPDB" =~ ^vera_restore_drill_[0-9]+_[0-9]+$ ]] || die "имя временной базы не по шаблону"
[ "$TMPDB" != "$DRILL_LIVE_DB" ] || die "временная база совпала с рабочей"
created=0

cleanup() {
    [ "$created" = 1 ] || return 0
    [[ "$TMPDB" =~ ^vera_restore_drill_[0-9]+_[0-9]+$ ]] || return 0
    if docker exec "$DRILL_CONTAINER" dropdb -U "$DRILL_USER" --if-exists "$TMPDB" >/dev/null 2>&1; then
        echo "временная база $TMPDB удалена"
    else
        echo "ERROR: временная база $TMPDB НЕ удалена — удалить вручную: dropdb -U $DRILL_USER $TMPDB" >&2
    fi
    created=0
}
trap cleanup EXIT

report() {  # итог текст
    local result=$1 text=$2
    echo "$text"
    [ "$DRILL_REPORT" = 1 ] || return 0
    docker exec "$DRILL_NOTICE_CONTAINER" python -m vera_shared.office.monitor_notice \
        "monitor:restore_drill:$result:$TMPDB" "$text" >/dev/null 2>&1 \
        || echo "WARN: итог учебного восстановления не принят Офисом" >&2
}

count_rows() {  # db table → stdout число; read-only транзакция
    docker exec "$DRILL_CONTAINER" psql -U "$DRILL_USER" -d "$1" -v ON_ERROR_STOP=1 -qtA \
        -c "BEGIN TRANSACTION READ ONLY" -c "SELECT count(*) FROM $2" -c "COMMIT" 2>/dev/null \
        | grep -E '^[0-9]+$' | head -n1
}

name=$(basename -- "$DUMP")
size=$(stat -c %s -- "$DUMP")
if [ -n "$DRILL_SHA256" ]; then
    got=$(sha256sum < "$DUMP" | cut -d' ' -f1)
    if [ "${got,,}" != "${DRILL_SHA256,,}" ]; then
        report fail "Учебное восстановление: ПРОВАЛ — sha256 копии $name не совпал с отметкой, восстановление не начато."
        exit 2
    fi
fi

if ! docker exec "$DRILL_CONTAINER" createdb -U "$DRILL_USER" "$TMPDB" 2>/dev/null; then
    report fail "Учебное восстановление: ПРОВАЛ — не создана временная база в $DRILL_CONTAINER."
    exit 1
fi
created=1
started=$(date +%s)
if ! docker exec -i "$DRILL_CONTAINER" pg_restore -U "$DRILL_USER" -d "$TMPDB" \
        --no-owner --no-privileges --exit-on-error < "$DUMP" 2>"${TMPDIR:-/tmp}/$TMPDB.err"; then
    err=$(head -c 300 "${TMPDIR:-/tmp}/$TMPDB.err" | tr '\n' ' ')
    rm -f "${TMPDIR:-/tmp}/$TMPDB.err"
    report fail "Учебное восстановление: ПРОВАЛ — копия $name не восстановилась: ${err}"
    exit 1
fi
rm -f "${TMPDIR:-/tmp}/$TMPDB.err"
took=$(( $(date +%s) - started ))

problems=() lines=()
for t in $DRILL_TABLES; do
    restored=$(count_rows "$TMPDB" "$t")
    live=$(count_rows "$DRILL_LIVE_DB" "$t")
    if ! is_int "$restored"; then problems+=("$t: в копии нет таблицы или она не читается"); continue; fi
    if ! is_int "$live"; then problems+=("$t: в рабочей базе не читается"); continue; fi
    lines+=("$t $restored/$live")
    if (( live > 0 && restored == 0 )); then
        problems+=("$t: в копии пусто при $live в рабочей"); continue
    fi
    big=$(( live > restored ? live : restored ))
    diff=$(( live > restored ? live - restored : restored - live ))
    if (( diff * 100 > big * DRILL_TOLERANCE_PCT )); then
        problems+=("$t: копия $restored, рабочая $live (больше ${DRILL_TOLERANCE_PCT}%)")
    fi
done
for t in $DRILL_INFO_TABLES; do
    restored=$(count_rows "$TMPDB" "$t")
    lines+=("$t ${restored:-?} (не сверяется)")
done

summary=$(printf '%s; ' "${lines[@]}"); summary=${summary%; }
# Удаляем до отчёта, чтобы неудалённая временная база попала в итог.
cleanup
if docker exec "$DRILL_CONTAINER" psql -U "$DRILL_USER" -d "$DRILL_LIVE_DB" -qtAc \
        "SELECT 1 FROM pg_database WHERE datname = '$TMPDB'" 2>/dev/null | grep -qx 1; then
    problems+=("временная база $TMPDB не удалена — удалить вручную")
fi
if [ "${#problems[@]}" -eq 0 ]; then
    report ok "Учебное восстановление: ОК — $name ($size байт) восстановлена за ${took} с во временную базу; строки копия/рабочая: ${summary}."
    exit 0
fi
detail=$(printf '%s; ' "${problems[@]}"); detail=${detail%; }
report fail "Учебное восстановление: ПРОВАЛ сверки — $name: ${detail}. Все строки: ${summary}."
exit 1
