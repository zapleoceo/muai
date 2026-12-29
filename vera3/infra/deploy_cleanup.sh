#!/usr/bin/env bash
# Место на диске: проверка до сборки и уборка после. Подключается deploy.sh.
# Прямой вызов (крон каждые 30 минут) чистит только кэш сборки и только при нехватке места.

# Уборка за собой. Каждый деплой пересобирает 13 образов, и прежние
# остаются висячими: замер 2026-08-27 — 4.76 ГБ невостребованных образов
# (82% всех) плюс 3.74 ГБ кэша сборки при 8.5 ГБ свободного на диске.
# Дневной крон с фильтром until=72h тут не помогал по построению: наш же
# мусор моложе фильтра, а к 72 часам его накапливается ещё столько же.
# Поэтому собирает тот, кто насорил, и сразу.
#
# `image prune -f` без `-a` трогает ТОЛЬКО висячие (без тега) образы —
# чужие проекты на этой машине (aibroker, stepan2) держат свои под тегами
# и не задеваются. Кэш BuildKit общий. Меньше 15 ГБ — удаляем неиспользуемый кэш старше двух
# часов, всё ещё меньше нужного для сборки — старше двадцати минут: при выкладке раз в десять
# минут почти весь кэш моложе двух часов (29.12.2026: 3 КБ против 4,1 ГБ). 4 ГБ кэша остаются.
# Замок Веры уже взят. При наличии Брокера используем тот же порядок замков,
# что и ночная уборка на хосте.
collect_garbage() {
    local before after
    before=$(df -B1 --output=avail / | tail -1)
    docker image prune -f >/dev/null 2>&1 || true
    prune_cache 24h docker builder prune -f --filter until=24h
    relieve_cache
    after=$(df -B1 --output=avail / | tail -1)
    awk -v b="$before" -v a="$after" 'BEGIN {
        printf "уборка: освобождено %.2f ГБ, свободно %.2f ГБ\n",
               (a - b) / 1073741824, a / 1073741824 }'
}


relieve_cache() {
    local broker_lock="${BROKER_LOCK:-/var/www/aibroker/.git/aibroker-deploy.lock}" age limit free
    local -a lock=()
    if [ -d "${broker_lock%/*}" ]; then
        lock=(flock -E 75 -w "${BROKER_LOCK_WAIT_S:-0}" "$broker_lock")
    fi
    for age in 2h 20m; do
        limit=15
        [ "$age" = 2h ] || limit="${MIN_FREE_GB:-9}"
        free=$(free_gb) || return 0
        ((free < limit)) || return 0
        prune_cache "$age" "${lock[@]}" docker builder prune --all --filter "until=$age" --keep-storage 4GB --force
    done
}


# prune_cache <срок> <команда>: одна строка итога в журнал, при сбое — с причиной.
prune_cache() {
    local age="$1" out rc=0
    shift
    out=$("$@" 2>&1) || rc=$?
    case "$rc" in
        0) echo "кэш сборки старше $age: $(tail -n 1 <<< "$out")" ;;
        75) echo "кэш сборки старше $age: не чищен, замок держит выкладка Брокера" ;;
        *) echo "кэш сборки старше $age: не чищен, код $rc: $(tail -n 3 <<< "$out" | tr '\n' ' ')" ;;
    esac
}


# Полная сборка кладёт рядом со старыми образами новые и кэш: замер 27.08.2026 — 4.8 и 3.7 ГБ.
# Диск, кончившийся посреди сборки, останавливает и Postgres. Мало — сначала убираем за собой.
enough_space() {
    local need="${MIN_FREE_GB:-9}" free
    free=$(free_gb) || return 0
    if (( free < need )); then
        echo "свободно $free ГБ, для сборки нужно $need: сначала уборка"
        # Выкладка Брокера держит замок несколько минут. Без ожидания уборка не началась бы вовсе.
        BROKER_LOCK_WAIT_S="${BROKER_LOCK_WAIT_S:-180}" collect_garbage || true
        free=$(free_gb) || return 0
    fi
    if (( free < need )); then
        echo "ПЛОХО: свободно $free ГБ, для сборки нужно $need. Освободите место и запустите выкладку ещё раз."
        return 1
    fi
}

free_gb() {
    local bytes
    bytes=$(df -B1 --output=avail / | tail -n 1) || true
    if ! [[ "$bytes" =~ ^[[:space:]]*[0-9]+[[:space:]]*$ ]]; then
        echo "ВНИМАНИЕ: свободное место не измерено, продолжаю без проверки" >&2
        return 1
    fi
    echo $(( bytes / 1024 / 1024 / 1024 ))
}


if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    set -euo pipefail
    # shellcheck source=deploy_lock.sh
    source "$(dirname "$0")/deploy_lock.sh"
    exec 9>"$LOCK_FILE"
    if ! flock -n 9; then
        echo "$(date -u +%FT%TZ) кэш не чищен: идёт выкладка Веры"
        exit 0
    fi
    date -u +%FT%TZ
    relieve_cache
fi
