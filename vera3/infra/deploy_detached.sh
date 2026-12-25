#!/usr/bin/env bash
# Работа, которая переживает обрыв связи. Подключается deploy.sh, сам ничего не запускает.
#
# Клиент (SSH из CI) может пропасть посреди подмены контейнеров. Пока вывод шёл прямо в его канал,
# первая же запись после обрыва убивала выкладку вместе с автовозвратом. Поэтому работа пишет в файл
# на сервере, а клиенту файл показывает отдельный tail: умрёт он — работа дойдёт до конца.
#
# Срок у работы всё же есть: зависший docker иначе держал бы замок выкладки вечно. Он заметно больше
# 25 минут job в CI, чтобы не обрывать медленную, но живую выкладку.
DEPLOY_DEADLINE_S="${DEPLOY_DEADLINE_S:-2400}"
DEPLOY_KILL_GRACE_S="${DEPLOY_KILL_GRACE_S:-10}"

# Сторож отдельным процессом: срок действует, даже если пропал и сам запускающий скрипт.
# Замок (дескриптор 9) он не держит. Кончилась работа — в пределах секунды кончается и он.
watch_deadline() {
    local worker="$1" deadline=$((SECONDS + DEPLOY_DEADLINE_S))
    exec 9>&-
    while kill -0 "$worker" 2>/dev/null; do
        if ((SECONDS >= deadline)); then
            echo "ПЛОХО: работа не уложилась в ${DEPLOY_DEADLINE_S}с, останавливаю её и отпускаю замок"
            kill -TERM -- "-$worker" 2>/dev/null || true
            sleep "$DEPLOY_KILL_GRACE_S"
            kill -KILL -- "-$worker" 2>/dev/null || true
            return 0
        fi
        sleep 1
    done
}

# run_detached <имя журнала> <функция>: возвращает код функции, 23 — работу прервали.
run_detached() {
    local log worker rc=0
    log=$(private_log "$1") || { echo "ПЛОХО: не создать журнал выкладки"; return 17; }
    trap '' HUP PIPE   # наследуется docker, rsync и psql
    echo "журнал на сервере: $log" || true
    set -m   # своя группа процессов: по сроку снимается вся работа вместе с docker
    ("$2") > "$log" 2>&1 < /dev/null &
    worker=$!
    set +m
    watch_deadline "$worker" >> "$log" 2>&1 < /dev/null &
    tail -n +1 -s 0.3 -f --pid="$worker" "$log" 2>/dev/null || true
    wait "$worker" || rc=$?
    if [ "$rc" -eq 143 ] || [ "$rc" -eq 137 ]; then
        echo "РАБОТА ПРЕРВАНА посередине. Проверить стек: deploy.sh --verify-only, вернуть прошлую версию: rollback_release.sh" || true
        return 23
    fi
    return "$rc"
}
