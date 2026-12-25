#!/usr/bin/env bash
# Закрытый журнал на сервере. Вывод выкладки попадает в открытый журнал GitHub Actions, поэтому
# всё, где могут оказаться данные (ответы psql, логи служб), пишется сюда, а наружу — только путь.

# Создаёт пустой файл, доступный одному владельцу, и печатает его путь.
private_log() {
    local dir="${DEPLOY_LOG_DIR:-/var/log/vera3-deploy}" file
    (umask 077 && mkdir -p "$dir") || return 1
    chmod 700 "$dir" || return 1
    file="$dir/$1-$(date -u +%Y%m%d-%H%M%S)-$$.log"
    (umask 077 && : > "$file") && chmod 600 "$file" || return 1
    echo "$file"
}
