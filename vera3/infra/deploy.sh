#!/usr/bin/env bash
# Деплой Vera 3: rsync → build → up → ПРОВЕРКА. Живёт в репозитории, потому что
# это код, а не настройка сервера: его надо ревьюить и уметь исправить пушем.
#
# На сервере `/usr/local/bin/vera3-deploy` — тонкая обёртка, прибитая к ключу
# CI через authorized_keys `command=`: она обновляет чекаут и зовёт ЭТОТ файл из
# свежего чекаута. Обёртка меняется раз в год, логика — этим репозиторием.
#
# Режимы:
#   deploy.sh                 полный деплой
#   deploy.sh --verify-only   только проверка, ничего не трогает
#
# ## Что проверяется и почему именно это
#
# До 2026-08-27 проверка была одна: отвечает ли `/healthz` у шлюза. Остальные
# шестнадцать контейнеров — media-worker, пять реплик триажа, пять ингесторов,
# дашборд, поиск, бот, прунер — могли лежать или крутиться на ПРОШЛОМ образе, а
# деплой всё равно возвращал ноль. Молчаливый деплой хуже упавшего: код на
# диске новый, в контейнере старый, и расхождение видно только если залезть
# внутрь контейнера руками.
#
# Поэтому после `up -d` проверяется каждый сервис:
#   1. контейнеры есть и в состоянии running (реплики — все);
#   2. образ контейнера СОВПАДАЕТ с текущим id своего тега. Если сборка сделала
#      новый образ, а контейнер остался на старом, тег уже указывает на новый —
#      сравнение это и ловит;
#   3. если у сервиса объявлен healthcheck — он не unhealthy;
#   4. шлюз отвечает на /healthz (как и раньше).
# Любое расхождение — ненулевой выход и печать виновных, а не «всё хорошо».
set -euo pipefail

CHECKOUT_DIR="${CHECKOUT_DIR:-/var/www/muai-checkout}"
TARGET_DIR="${TARGET_DIR:-/var/www/vera3}"
VERIFY_ONLY=0
[ "${1:-}" = "--verify-only" ] && VERIFY_ONLY=1

# Контейнер мог только что стартовать — даём ему успокоиться перед проверкой.
SETTLE_S="${SETTLE_S:-5}"
GATEWAY_TRIES="${GATEWAY_TRIES:-30}"

# Замок: два деплоя одновременно ломают стек. Поймано вживую 2026-08-27 —
# ручной прогон столкнулся с прогоном CI, `docker compose up` упал на
# конфликте имени контейнера (vera3-brain-triage-2), и стек остался с
# двадцатью контейнерами в Created и неотвечающим шлюзом. У CI есть своя
# concurrency-группа, но она не знает ни про ручные запуски, ни про второй
# раннер. Замок знает про всех, потому что он на файле.
#
# Полный деплой при занятом замке выходит сразу: ждать нечего, следующий
# push всё равно задеплоит свежее. Проверка ждёт до LOCK_WAIT_S: посреди
# чужого деплоя она увидела бы полустакан и закричала бы ложной тревогой.
LOCK_FILE="${LOCK_FILE:-/var/lock/vera3-deploy.lock}"
LOCK_WAIT_S="${LOCK_WAIT_S:-180}"

# Обёртка на сервере берёт замок РАНЬШЕ нас: она мутирует общий чекаут
# (git fetch + reset --hard) до запуска этого скрипта, и rsync читает
# именно из него — то есть источник надо защищать снаружи, а не здесь.
# Найдено ревью. Если замок уже держит родитель, повторно брать его нельзя:
# flock привязан к описанию открытого файла, второй `exec 9>` создаёт
# НОВОЕ описание, и мы бы заблокировались на замке собственного родителя.
take_lock() {
    if [ "${VERA3_DEPLOY_LOCK_HELD:-}" = "1" ]; then
        return 0
    fi
    # Код 17, а НЕ 15: «замок занят» безопасно пропустить, а «замок не
    # открывается» — сломанная инфраструктура. Смешивать их нельзя, иначе
    # CI, научённый глотать 15, молча перестанет деплоить вообще.
    exec 9>"$LOCK_FILE" || { echo "ПЛОХО: не открыть замок $LOCK_FILE"; exit 17; }
    if [ "$VERIFY_ONLY" -eq 1 ]; then
        if ! flock -w "$LOCK_WAIT_S" 9; then
            echo "ПЛОХО: деплой идёт дольше ${LOCK_WAIT_S}с — проверять нечего"
            exit 16
        fi
        return 0
    fi
    if ! flock -n 9; then
        echo "другой деплой уже идёт (замок $LOCK_FILE) — выхожу, не ломая его"
        exit 15
    fi
}


sync_tree() {
    echo "--- rsync vera3 → $TARGET_DIR ---"
    cd "$CHECKOUT_DIR"
    git log --oneline -1
    rsync -az --delete \
        --exclude='.env' \
        --exclude='infra/.env' \
        --exclude='*.session' \
        --exclude='__pycache__' \
        --exclude='*.pyc' \
        --exclude='.pytest_cache' \
        vera3/ "$TARGET_DIR/"
}


build_plan() {
    local state_path="$1" deploy_head="$2" base plan
    if [ -r "$state_path" ] && IFS= read -r base < "$state_path" \
            && [[ "$base" =~ ^[a-f0-9]{40}$ ]] \
            && git -C "$CHECKOUT_DIR" merge-base --is-ancestor "$base" "$deploy_head" \
            && plan=$(cd "$CHECKOUT_DIR" \
                && python3 vera3/scripts/ci_build_plan.py "$base" "$deploy_head" --format compose); then
        printf '%s' "$plan"
    else
        printf '*'
    fi
}


build_and_up() {
    local plan="$1" active service
    local -a services=()
    cd "$TARGET_DIR/infra"
    if [ "$plan" = '*' ]; then
        echo "--- compose build: все сервисы ---"
        docker compose build --quiet
    else
        if [ -n "$plan" ]; then
            active=$(docker compose config --services)
            while IFS= read -r service; do
                if grep -Fxq -- "$service" <<< "$active"; then
                    services+=("$service")
                fi
            done <<< "$plan"
        fi
        if [ "${#services[@]}" -gt 0 ]; then
            echo "--- compose build: ${services[*]} ---"
            docker compose build --quiet "${services[@]}"
        else
            echo "--- compose build: изменений образов нет ---"
        fi
    fi
    echo "--- compose up ---"
    docker compose up -d --remove-orphans
}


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
    docker logs vera3-gateway --tail 30
    return 1
}


# Уборка за собой. Каждый деплой пересобирает 13 образов, и прежние
# остаются висячими: замер 2026-08-27 — 4.76 ГБ невостребованных образов
# (82% всех) плюс 3.74 ГБ кэша сборки при 8.5 ГБ свободного на диске.
# Дневной крон с фильтром until=72h тут не помогал по построению: наш же
# мусор моложе фильтра, а к 72 часам его накапливается ещё столько же.
# Поэтому собирает тот, кто насорил, и сразу.
#
# `image prune -f` без `-a` трогает ТОЛЬКО висячие (без тега) образы —
# чужие проекты на этой машине (aibroker, stepan2) держат свои под тегами
# и не задеваются. А вот `builder prune` чистит кэш BuildKit ХОСТА, общий
# на все проекты: фильтр until=24h тут единственная защита. Это в рамках
# уже принятой на машине практики — дневной крон делает host-wide
# `system prune -af --filter until=72h`, то есть то же самое, но реже.
collect_garbage() {
    local before after
    before=$(df -B1 --output=avail / | tail -1)
    docker image prune -f >/dev/null 2>&1 || true
    docker builder prune -f --filter until=24h >/dev/null 2>&1 || true
    after=$(df -B1 --output=avail / | tail -1)
    awk -v b="$before" -v a="$after" 'BEGIN {
        printf "уборка: освобождено %.2f ГБ, свободно %.2f ГБ\n",
               (a - b) / 1073741824, a / 1073741824 }'
}


main() {
    take_lock
    local release_state deploy_head plan
    if [ "$VERIFY_ONLY" -eq 0 ]; then
        release_state=$(git -C "$CHECKOUT_DIR" rev-parse --path-format=absolute --git-path vera3-verified-build)
        deploy_head=$(git -C "$CHECKOUT_DIR" rev-parse HEAD)
        plan=$(build_plan "$release_state" "$deploy_head")
        # Если rsync, сборка или проверка оборвётся, следующий запуск не
        # опирается на метку от уже частично заменённого набора образов.
        rm -f -- "$release_state"
        sync_tree
        build_and_up "$plan"
        sleep "$SETTLE_S"
    fi

    echo "--- проверка ---"
    local failed=0
    verify_nothing_missing || failed=1
    verify_containers || failed=1
    verify_gateway || failed=1

    if [ "$failed" -ne 0 ]; then
        echo "ДЕПЛОЙ НЕ ПРИНЯТ: см. строки ПЛОХО выше"
        exit 12
    fi
    echo "деплой в порядке: все сервисы живы и на свежих образах"
    # Миграции деплой НЕ катит (почему — docs/deploy-ops.md), но молчать о
    # ненакатанных не должен: строка в логе CI рядом с выкладкой кода, который
    # их, возможно, ждёт. На вердикт не влияет.
    bash "$TARGET_DIR/scripts/check_migrations.sh"         || echo "ВНИМАНИЕ: миграции расходятся с учётом — см. строки выше, накат через scripts/apply_migration.sh"
    # Уборка только после настоящего деплоя: --verify-only обещает ничего
    # не трогать. Через if, а НЕ через `[ ... ] && collect_garbage`: такая
    # строка последней в main отдаёт наружу код упавшего теста, и в режиме
    # --verify-only скрипт возвращал 1 при полностью зелёной проверке —
    # поймано замером кода выхода до коммита.
    #
    # `|| true` — уборка best-effort: её сбой не имеет права переворачивать
    # вердикт успешного деплоя в FAILURE.
    if [ "$VERIFY_ONLY" -eq 0 ]; then
        printf '%s\n' "$deploy_head" > "$release_state"
        collect_garbage || true
    fi
}

# Источник для тестов (`source deploy.sh` без запуска): main только при прямом вызове.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main
fi
