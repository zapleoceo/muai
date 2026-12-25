#!/usr/bin/env bash
# Метки в файлах миграций. Подключается check_migrations.sh, apply_pending_migrations.sh и release_train.sh.
#   -- deferred-until: ГГГГ-ММ-ДД    накат отложен до этой даты включительно (UTC)
#   -- destructive-ok: причина       удаление намеренное, выкладке можно накатить самой

# Истина, если отсрочка есть и ещё не прошла.
deferred_until() {
    local until today
    until=$(sed -nE 's/^-- deferred-until: ([0-9]{4}-[0-9]{2}-[0-9]{2}).*/\1/p' "$1" | head -n 1)
    [ -n "$until" ] || return 1
    today="${TODAY:-$(date -u +%F)}"
    [[ ! "$today" > "$until" ]]
}

destructive_allowed() {
    grep -qE '^-- destructive-ok: *[^[:space:]]' "$1"
}

# Печатает разрушающие команды файла по одной на строку; пусто, если их нет.
# Комментарий срезается только там, где до него нет кавычки: лишняя остановка дешевле
# пропущенного удаления. Текст внутри строк и функций тоже считается: EXECUTE 'DROP TABLE …'.
destructive_statements() {
    local flat
    flat=$(sed "s/^\([^']*\)--.*\$/\1/" "$1" | tr '\r\n\t' '   ' | tr -s ' ')
    {
        grep -oiE '\b(DROP (TABLE|COLUMN|SCHEMA|DATABASE|MATERIALIZED VIEW|OWNED)|TRUNCATE|DELETE FROM)\b[^;]{0,60}' <<< "$flat" || true
        # Слово COLUMN в ALTER TABLE … DROP необязательно.
        { grep -oiE '\bALTER TABLE [^;]*' <<< "$flat" || true; } \
            | { grep -oiE '\bDROP [a-z_"]+( [a-z_"]+)*' || true; } \
            | { grep -viE '^DROP (COLUMN|TABLE|CONSTRAINT|NOT NULL|DEFAULT|EXPRESSION|IDENTITY)\b' || true; }
    }
}
