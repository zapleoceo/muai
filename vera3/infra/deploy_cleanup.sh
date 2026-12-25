#!/usr/bin/env bash
# Место на диске: проверка до сборки и уборка после. Подключается deploy.sh, сам ничего не запускает.

# Уборка за собой. Каждый деплой пересобирает 13 образов, и прежние
# остаются висячими: замер 2026-08-27 — 4.76 ГБ невостребованных образов
# (82% всех) плюс 3.74 ГБ кэша сборки при 8.5 ГБ свободного на диске.
# Дневной крон с фильтром until=72h тут не помогал по построению: наш же
# мусор моложе фильтра, а к 72 часам его накапливается ещё столько же.
# Поэтому собирает тот, кто насорил, и сразу.
#
# `image prune -f` без `-a` трогает ТОЛЬКО висячие (без тега) образы —
# чужие проекты на этой машине (aibroker, stepan2) держат свои под тегами
# и не задеваются. Кэш BuildKit общий. При нехватке места удаляем также
# неиспользуемый кэш старше двух часов, сохраняя запас для следующих сборок.
# Замок Веры уже взят. При наличии Брокера используем тот же порядок замков,
# что и ночная уборка на хосте.
collect_garbage() {
    local before after
    before=$(df -B1 --output=avail / | tail -1)
    docker image prune -f >/dev/null 2>&1 || true
    docker builder prune -f --filter until=24h >/dev/null 2>&1 || true
    after=$(df -B1 --output=avail / | tail -1)
    if [[ "$after" =~ ^[[:space:]]*[0-9]+[[:space:]]*$ ]] && (( after < 15 * 1024 * 1024 * 1024 )); then
        local broker_lock=/var/www/aibroker/.git/aibroker-deploy.lock
        local -a prune=(docker builder prune --all --filter until=2h --keep-storage 4GB --force)
        if [ -d "${broker_lock%/*}" ]; then
            prune=(flock -n "$broker_lock" "${prune[@]}")
        fi
        "${prune[@]}" >/dev/null 2>&1 || echo "Уборка кэша под нагрузкой пропущена, следующий проход повторит"
        after=$(df -B1 --output=avail / | tail -1)
    fi
    awk -v b="$before" -v a="$after" 'BEGIN {
        printf "уборка: освобождено %.2f ГБ, свободно %.2f ГБ\n",
               (a - b) / 1073741824, a / 1073741824 }'
}


# Полная сборка кладёт рядом со старыми образами новые и кэш: замер 27.08.2026 — 4.8 и 3.7 ГБ.
# Диск, кончившийся посреди сборки, останавливает и Postgres. Мало — сначала убираем за собой.
enough_space() {
    local need="${MIN_FREE_GB:-9}" free
    free=$(free_gb) || return 0
    if (( free < need )); then
        echo "свободно $free ГБ, для сборки нужно $need: сначала уборка"
        collect_garbage || true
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
