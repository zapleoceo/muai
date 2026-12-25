#!/usr/bin/env bash
# Метки в файлах миграций. Подключается check_migrations.sh, apply_pending_migrations.sh и release_train.sh.
#   -- deferred-until: ГГГГ-ММ-ДД    накат отложен до этой даты включительно (UTC)
#   -- destructive-ok: причина       удаление данных намеренное
#   -- breaks-previous-ok: причина   прошлая версия кода переживёт переименование, смену типа, NOT NULL

# Истина, если отсрочка есть и ещё не прошла.
deferred_until() {
    local until today
    until=$(sed -nE 's/^-- deferred-until: ([0-9]{4}-[0-9]{2}-[0-9]{2}).*/\1/p' "$1" | head -n 1)
    [ -n "$until" ] || return 1
    today="${TODAY:-$(date -u +%F)}"
    [[ ! "$today" > "$until" ]]
}

# Команды, которым нужна метка автора, а её нет: «метка: команда» по одной на строку.
# Ненулевой код — файл не разобран, накатывать нельзя.
unmarked_statements() {
    local lines
    lines=$("${PYTHON:-python3}" "$(dirname "${BASH_SOURCE[0]}")/migration_scan.py" "$1") || return $?
    tr -d '\r' <<< "$lines"
}
