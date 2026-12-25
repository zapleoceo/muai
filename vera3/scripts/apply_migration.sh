#!/usr/bin/env bash
# apply_migration.sh <файл.sql> — накатить миграцию и записать её в учёт.
#
# Зовётся выкладкой (apply_pending_migrations.sh) или руками. Зачем: до 2026-08-20
# нигде не фиксировалось, что уже накатано. Этот скрипт отказывается применять дважды и сам пишет
# строку в schema_migrations, так что состояние всегда видно запросом.
# Коды: 0 — накатано или уже было; 1 — ошибка; 15 — идёт выкладка; 17 — замок не открывается.
set -euo pipefail

FILE="${1:?использование: apply_migration.sh vera3/infra/migrations/0XX_name.sql}"
[ -f "$FILE" ] || { echo "нет файла: $FILE" >&2; exit 1; }
VERSION="$(basename "$FILE" .sql)"
# Версия в учёте — это имя файла. Копия под временным именем (034.sql вместо
# 034_events_media_unrecognized_index.sql) записала бы в учёт версию, которой
# нет в репозитории, и монитор дважды в сутки поднимал бы тревогу о расхождении
# (26.09.2026). Поэтому имя обязано совпадать с файлом из infra/migrations.
REPO_MIGRATIONS="$(cd "$(dirname "$0")/../infra/migrations" && pwd)"
if [ ! -f "$REPO_MIGRATIONS/$VERSION.sql" ]; then
    echo "нет такой миграции в репозитории: $VERSION.sql — накатывай файл под его настоящим именем" >&2
    exit 1
fi
PSQL=(docker exec -i vera3-postgres psql -U vera -d vera)
SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=private_log.sh
source "$SCRIPTS/private_log.sh"
# shellcheck source=../infra/deploy_lock.sh
source "$SCRIPTS/../infra/deploy_lock.sh"
take_lock   # ручной накат не должен столкнуться с выкладкой, а выкладка — с ним

if [ "$("${PSQL[@]}" -tAc "SELECT to_regclass('public.schema_migrations') IS NOT NULL")" != "t" ]; then
    echo "нет таблицы schema_migrations — сначала накати 021_schema_migrations.sql" >&2
    exit 1
fi
if [ "$("${PSQL[@]}" -tAc "SELECT EXISTS(SELECT 1 FROM schema_migrations WHERE version='$VERSION')")" = "t" ]; then
    echo "уже применена: $VERSION"
    exit 0
fi

# Индексы, которые этот файл строит через CONCURRENTLY.
PLAN=$("${PYTHON:-python3}" "$SCRIPTS/migration_scan.py" --concurrent "$FILE" | tr -d '\r')
OWN_INDEXES=$(sed 1d <<< "$PLAN")

invalid_indexes() {
    "${PSQL[@]}" -tAc "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE NOT i.indisvalid ORDER BY 1" | tr -d '\r'
}

# Прерванный CREATE INDEX CONCURRENTLY оставляет INVALID-индекс, а повтор с IF NOT EXISTS его молча
# пропускает. Свой недостроенный убираем и строим заново: запросы им не пользуются. Чужой — остановка
# ДО наката: его судьбу эта миграция решать не может, а выполниться наполовину учтённой не должна.
INVALID=$(invalid_indexes)
FOREIGN=""
for index in $INVALID; do
    grep -qxF -- "$index" <<< "$OWN_INDEXES" || FOREIGN="$FOREIGN $index"
done
if [ -n "$FOREIGN" ]; then
    echo "в базе невалидные индексы от другой работы:$FOREIGN — $VERSION не запускаю." >&2
    echo "Если их сейчас никто не строит, удали (DROP INDEX CONCURRENTLY …) и повтори." >&2
    exit 1
fi
for index in $INVALID; do
    echo "убираю недостроенный индекс $index от прерванного наката"
    "${PSQL[@]}" -v ON_ERROR_STOP=1 -c "SET lock_timeout = '5min'" -c "DROP INDEX CONCURRENTLY IF EXISTS \"$index\"" > /dev/null
done

# За ожидающим обычным DDL встаёт в очередь вся работа с таблицей, поэтому ждём недолго.
# CONCURRENTLY чтения и записи не держит, а ждать ему приходится каждую открытую транзакцию.
# Файл может задать своё значение. statement_timeout снят: сроки из db/engine.py сюда не доходят,
# но срок мог быть задан роли или базе, а построение индекса идёт минутами.
if [ "$(head -n 1 <<< "$PLAN")" = only ]; then
    LOCK_TIMEOUT="${MIGRATION_INDEX_LOCK_TIMEOUT:-5min}"
else
    LOCK_TIMEOUT="${MIGRATION_LOCK_TIMEOUT:-5s}"
fi

# Ответы psql наружу не идут вовсе: DETAIL, RAISE и SELECT печатают строки таблиц, а журнал CI открыт.
LOG=$(private_log "migration-$VERSION") || { echo "не создать закрытый журнал, накат не начинаю" >&2; exit 1; }
echo "накатываю $VERSION…"
if ! { echo "SET lock_timeout = '$LOCK_TIMEOUT'; SET statement_timeout = 0; SET idle_in_transaction_session_timeout = 0;"
       cat "$FILE"; } | "${PSQL[@]}" -v ON_ERROR_STOP=1 -v VERBOSITY=verbose > "$LOG" 2>&1; then
    # Пятизначный код SQLSTATE; у NOTICE и WARNING он начинается с 00 и 01.
    CODE=$(sed -nE 's/^[^ ]+:  ([0-9A-Z]{5}): .*/\1/p' "$LOG" | grep -vE '^0[01]' | tail -n 1 || true)
    echo "ошибка наката $VERSION, код ${CODE:-неизвестен} — в учёт не записываю. Подробно на сервере: $LOG" >&2
    [ "$CODE" != 55P03 ] || echo "Не дождалась замка (lock timeout): таблица занята, повтори позже." >&2
    exit 1
fi

for index in $(invalid_indexes); do
    if grep -qxF -- "$index" <<< "$OWN_INDEXES"; then
        echo "индекс $index остался невалидным — $VERSION в учёт НЕ записываю, повтори накат." >&2
        exit 1
    fi
done

"${PSQL[@]}" -tAc "INSERT INTO schema_migrations (version, note) VALUES ('$VERSION','applied via apply_migration.sh') ON CONFLICT DO NOTHING" >/dev/null
echo "готово: $VERSION"
