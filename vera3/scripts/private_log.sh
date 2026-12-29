#!/usr/bin/env bash
# Закрытый журнал на сервере. Вывод выкладки попадает в открытый журнал GitHub Actions, поэтому
# всё, где могут оказаться данные (ответы psql, логи служб), пишется сюда, а наружу — только путь.

DEPLOY_LOG_KEEP_DAYS="${DEPLOY_LOG_KEEP_DAYS:-30}"

# Удаляет журналы старше срока. Только файлы с именем, которое даёт private_log: чужое не трогаем.
prune_private_logs() {
    find "${DEPLOY_LOG_DIR:-/var/log/vera3-deploy}" -maxdepth 1 -type f -regextype posix-extended \
        -regex '.*/(deploy|rollback|gateway|front-[a-z-]+|pre-migration-backup|migration-[0-9A-Za-z_]+)-[0-9]{8}-[0-9]{6}-[0-9]+\.log' \
        -mtime +"$DEPLOY_LOG_KEEP_DAYS" -delete
}

# Создаёт пустой файл, доступный одному владельцу, и печатает его путь.
private_log() {
    local dir="${DEPLOY_LOG_DIR:-/var/log/vera3-deploy}" file
    (umask 077 && mkdir -p "$dir") || return 1
    chmod 700 "$dir" || return 1
    file="$dir/$1-$(date -u +%Y%m%d-%H%M%S)-$$.log"
    (umask 077 && : > "$file") && chmod 600 "$file" || return 1
    echo "$file"
}
