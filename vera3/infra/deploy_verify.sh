#!/usr/bin/env bash
# Проверки работающего стека. Подключается deploy.sh, сам ничего не запускает.

# Возвращает 0, если все контейнеры сервисов живы и на свежих образах.
verify_containers() {
    cd "$TARGET_DIR/infra"
    local problems=0 seen=0
    local service name state ref actual target health

    while IFS=$'\t' read -r service name state image; do
        [ -z "$name" ] && continue
        # Разовый контейнер `docker compose run` (бэкфилл, скрипт обслуживания) — не
        # сервис: живёт на образе, с которым его запустили, и пересоздавать его
        # деплой не обязан. 04.10.2026 идущий бэкфилл связей забраковал выкладку
        # кодом 12, хотя все сервисы уже были на свежих образах.
        if [ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.oneoff"}}' "$name" 2>/dev/null || true)" = "True" ]; then
            echo "пропуск $name: разовый контейнер compose run, не сервис"
            continue
        fi
        seen=$((seen + 1))

        if [ "$state" != "running" ]; then
            echo "ПЛОХО $name ($service): состояние '$state', а не running"
            problems=$((problems + 1))
            continue
        fi

        # Ссылку берём из САМОГО контейнера (.Config.Image), а не из вывода
        # `compose ps`: тот показывает ссылку, только пока она разрешается в
        # этот образ, а как только тег уехал на новую сборку — печатает sha
        # контейнера. Сравнение sha с самим собой всегда совпадает, и проверка
        # молча пропускала ровно тот случай, ради которого написана (поймано
        # тестом: тег двигали на другой образ, а проверка отвечала «0 проблем»).
        ref="$(docker inspect -f '{{.Config.Image}}' "$name" 2>/dev/null || true)"
        actual="$(docker inspect -f '{{.Image}}' "$name" 2>/dev/null || true)"
        target="$(docker image inspect -f '{{.Id}}' "$ref" 2>/dev/null || true)"
        if [ -z "$ref" ]; then
            echo "ПЛОХО $name ($service): не удалось прочитать ссылку на образ"
            problems=$((problems + 1))
        elif [ -z "$target" ]; then
            echo "ПЛОХО $name ($service): образа '$ref' больше нет — контейнер на осиротевшем слое"
            problems=$((problems + 1))
        elif [ "$actual" != "$target" ]; then
            echo "ПЛОХО $name ($service): образ контейнера ${actual:7:19} ≠ текущий '$ref' = ${target:7:19}"
            echo "      сборка дала новый образ, а контейнер не пересоздан: код в нём ПРОШЛЫЙ"
            problems=$((problems + 1))
        fi

        health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{end}}' \
                  "$name" 2>/dev/null || true)"
        if [ "$health" = "unhealthy" ]; then
            echo "ПЛОХО $name ($service): healthcheck говорит unhealthy"
            problems=$((problems + 1))
        fi
    done < <(docker compose ps -a --format '{{.Service}}\t{{.Name}}\t{{.State}}\t{{.Image}}')

    if [ "$seen" -eq 0 ]; then
        echo "ПЛОХО: compose не показал ни одного контейнера"
        return 1
    fi
    echo "проверено контейнеров: $seen, проблем: $problems"
    [ "$problems" -eq 0 ]
}


# Сервис, объявленный в compose, но без контейнера вовсе, `ps -a` не покажет —
# ловим отдельно, сравнивая список сервисов с тем, что реально существует.
verify_nothing_missing() {
    cd "$TARGET_DIR/infra"
    local missing=0 svc
    for svc in $(docker compose config --services); do
        if [ -z "$(docker compose ps -aq "$svc" 2>/dev/null)" ]; then
            echo "ПЛОХО сервис $svc: контейнера нет вообще"
            missing=$((missing + 1))
        fi
    done
    [ "$missing" -eq 0 ]
}


verify_gateway() {
    local i
    for i in $(seq 1 "$GATEWAY_TRIES"); do
        if docker exec vera3-gateway python -c \
            "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://localhost:8000/healthz',timeout=5).status==200 else 1)" \
            2>/dev/null; then
            echo "шлюз ответил через $((i * 2))с"
            return 0
        fi
        sleep 2
    done
    echo "ПЛОХО: шлюз не ответил на /healthz"
    # Лог службы может содержать данные, а этот вывод уходит в открытый журнал CI.
    if i=$(private_log gateway); then
        docker logs vera3-gateway --tail 200 > "$i" 2>&1 || true
        echo "      лог шлюза на сервере: $i"
    fi
    return 1
}


# Ненакатанная миграция проваливает выкладку: новый код уже ждёт эту схему.
# Неизвестная репозиторию версия в учёте — нет: после отката база новее кода, так и задумано.
# Возвращённая версия (restored) уже работала без отложенной миграции, и откат ничего не накатывает:
# истёкшая за это время отсрочка — предупреждение, а не провал отката.
verify_migrations() {
    local rc=0 restored=0
    [ "${1:-}" != restored ] || restored=1
    RESTORED_RELEASE=$restored MIGRATIONS_DIR="$TARGET_DIR/infra/migrations" bash "$SCRIPTS_DIR/check_migrations.sh" || rc=$?
    case "$rc" in
        0) return 0 ;;
        3) echo "ВНИМАНИЕ: в учёте миграций есть версии, которых нет в этом коммите (см. выше)" ;;
        *) echo "ПЛОХО: схема базы отстаёт от кода или учёт не читается (см. выше)"; return 1 ;;
    esac
}


# verify_stack [restored]: restored — проверяем версию, на которую вернулись.
verify_stack() {
    local failed=0
    echo "--- проверка ---"
    verify_nothing_missing || failed=1
    verify_containers || failed=1
    verify_gateway || failed=1
    verify_migrations "${1:-}" || failed=1
    [ "$failed" -eq 0 ]
}
