#!/usr/bin/env bash
# Замена Офиса, хаба и Пульта без перерыва. Подключается deploy.sh, сам ничего не запускает.
#
# `compose up` сначала гасит все изменившиеся контейнеры, потом поднимает их разом: 20–40 секунд
# nginx отвечал 502. Поэтому эти службы меняются до него и по одной (память сервера): рядом
# поднимается запасная копия новой версии, запросы идут на неё, основная пересоздаётся, запросы
# возвращаются. nginx не участвует: его перезагрузка оставляла бы старые процессы с потоками до часа.
#
# Служба и её порт на 127.0.0.1. Порт запасной копии на 100 больше.
FRONT_SERVICES="${FRONT_SERVICES:-mcp:8007 mcp-hub:8008 dashboard:8003}"
FRONT_READY_S="${FRONT_READY_S:-90}"
FRONT_MIN_FREE_MB="${FRONT_MIN_FREE_MB:-600}"
FRONT_STOPPING=()   # процессы, которые гасят запасные копии


# front_redirect -I|-D <порт>: новые соединения nginx идут на запасную копию, открытые не рвутся.
front_redirect() {
    iptables -w 5 -t nat "$1" OUTPUT -d 127.0.0.1/32 -p tcp --dport "$2" -j REDIRECT --to-ports $(($2 + 100))
}


# Истина, если `compose up` пересоздаст работающий контейнер: другой образ или настройки.
front_changed() {
    local service="$1" image config running latest wanted
    running=$(docker inspect -f '{{.Image}}{{"\t"}}{{index .Config.Labels "com.docker.compose.config-hash"}}' \
        "vera3-$service" 2>/dev/null) || return 1
    IFS=$'\t' read -r image config <<< "$running"
    latest=$(docker image inspect -f '{{.Id}}' "vera3-$service:latest" 2>/dev/null) || return 1
    wanted=$(docker compose config --hash "$service") || return 1
    [ "$image" != "$latest" ] || [ "$config" != "${wanted##* }" ]
}


# Спрашиваем изнутри контейнера: порт на хосте в это время может вести на другую копию.
front_ready() {
    local deadline=$((SECONDS + FRONT_READY_S))
    until docker exec "$1" curl -fsS -m 3 -o /dev/null http://localhost:8000/healthz 2>/dev/null; do
        if ((SECONDS >= deadline)); then
            return 1
        fi
        sleep 1
    done
}


# Возвращает запросы основной копии и убирает запасную. Она доделывает начатые запросы в фоне.
front_release() {
    local spare="vera3-$1-spare"
    while front_redirect -D "$2" 2>/dev/null; do :; done
    { docker stop -t 40 "$spare"; docker rm -f "$spare"; } >/dev/null 2>&1 &
    FRONT_STOPPING+=($!)
}


# Дожидается, пока запасные копии доделают начатые запросы.
front_settle() {
    ((${#FRONT_STOPPING[@]} == 0)) || wait "${FRONT_STOPPING[@]}" || true
    FRONT_STOPPING=()
}


roll_service() {
    local service="$1" port="$2" spare="vera3-$1-spare" log
    # Доставку событий и фоновые циклы ведёт основная копия.
    if ! docker compose run -d --no-deps --use-aliases --name "$spare" \
        --publish "127.0.0.1:$((port + 100)):8000" \
        -e MCP_EVENTS_DELIVERY=0 -e PULT_LOOPS=service "$service" >/dev/null || ! front_ready "$spare"; then
        echo "ПЛОХО $service: новая версия не ответила на /healthz, основная копия не тронута"
        if log=$(private_log "front-$service"); then
            docker logs --tail 200 "$spare" > "$log" 2>&1 || true
            echo "      лог на сервере: $log"
        fi
        front_release "$service" "$port"
        return 1
    fi
    if ! front_redirect -I "$port"; then
        echo "ВНИМАНИЕ $service: запросы не переключить на запасную копию, обычная замена с перерывом"
        front_release "$service" "$port"
        return 0
    fi
    # При сбое ниже запросы остаются на запасной копии, пока возврат не поднимет основную.
    compose_replace "$service" || return 1
    if ! front_ready "vera3-$service"; then
        echo "ПЛОХО $service: после замены не отвечает на /healthz"
        return 1
    fi
    front_release "$service" "$port"
    echo "$service: заменён без перерыва"
}


roll_front() {
    local pair service free plan="${1-*}"
    release_front || return 1
    for pair in $FRONT_SERVICES; do
        service="${pair%:*}"
        if [[ "$plan" != '*' ]] && ! grep -Fxq -- "$service" <<< "$plan"; then
            continue
        fi
        front_changed "$service" || continue
        free=$(awk '/^MemAvailable:/ {print int($2 / 1024)}' /proc/meminfo) || free=0
        if ((${free:-0} < FRONT_MIN_FREE_MB)); then
            echo "ВНИМАНИЕ $service: свободно ${free:-0} МБ памяти, замена с перерывом"
            continue
        fi
        roll_service "$service" "${pair#*:}" || return 1
    done
}


# Убирает запасные копии, оставшиеся от сбоя или прерванной выкладки. Основная сначала должна ответить.
release_front() {
    local pair service
    for pair in $FRONT_SERVICES; do
        service="${pair%:*}"
        if [ -z "$(docker inspect -f '{{.Id}}' "vera3-$service-spare" 2>/dev/null)" ]; then
            while front_redirect -D "${pair#*:}" 2>/dev/null; do :; done
            continue
        fi
        front_ready "vera3-$service" || echo "ВНИМАНИЕ $service: основная копия не отвечает на /healthz"
        front_release "$service" "${pair#*:}"
    done
    front_settle
}


# Повторяем только гонку удаления с внешним restart; прочие ошибки не скрываем.
compose_replace() {
    local service="$1" log rc
    log=$(private_log "replace-$service") || return 1
    if docker compose up -d --no-deps --no-build "$service" >"$log" 2>&1; then
        cat "$log"
        return 0
    else
        rc=$?
    fi
    cat "$log"
    if ! grep -Eq 'cannot remove container.*container is running' "$log"; then
        return "$rc"
    fi
    docker stop "vera3-$service" || echo "ВНИМАНИЕ: остановка $service не подтверждена"
    docker rm -f "vera3-$service" || return $?
    sleep 3
    docker compose up -d --no-deps --no-build "$service"
}
