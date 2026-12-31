#!/usr/bin/env bash
# Деплой Vera 3: снимок образов → место на диске → rsync → build → МИГРАЦИИ → up → ПРОВЕРКА. Живёт в репозитории, потому что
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
#   5. в базе накатаны все миграции этого коммита.
# Любое расхождение — ненулевой выход и печать виновных, а не «всё хорошо».
#
# ## Что происходит при сбое
#
# До подмены контейнеров (сборка, миграции) старая версия продолжает работать, а дерево и
# теги образов возвращаются к ней. После подмены на прошлые образы возвращается весь стек.
# Миграции назад не катятся. Коды: 12 — не принято, работает прошлая версия (или снимка не
# было, см. текст); 21 — возврат не удался, нужен человек; 22 — остановлено до подмены;
# 24 — тоже до подмены, но правка ни при чём: мало места, не скопировались файлы, не снята копия базы;
# 23 — работа прервана: вышел общий срок (deploy_detached.sh) или её убили.
set -euo pipefail

INFRA_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS_DIR="$INFRA_DIR/../scripts"
# shellcheck source=../scripts/private_log.sh
source "$SCRIPTS_DIR/private_log.sh"
# shellcheck source=deploy_lock.sh
source "$INFRA_DIR/deploy_lock.sh"
# shellcheck source=deploy_detached.sh
source "$INFRA_DIR/deploy_detached.sh"
# shellcheck source=deploy_verify.sh
source "$INFRA_DIR/deploy_verify.sh"
# shellcheck source=deploy_cleanup.sh
source "$INFRA_DIR/deploy_cleanup.sh"
# shellcheck source=deploy_rollback.sh
source "$INFRA_DIR/deploy_rollback.sh"
# shellcheck source=deploy_rolling.sh
source "$INFRA_DIR/deploy_rolling.sh"

CHECKOUT_DIR="${CHECKOUT_DIR:-/var/www/muai-checkout}"
TARGET_DIR="${TARGET_DIR:-/var/www/vera3}"
VERIFY_ONLY=0
[ "${1:-}" = "--verify-only" ] && VERIFY_ONLY=1

# Контейнер мог только что стартовать — даём ему успокоиться перед проверкой.
SETTLE_S="${SETTLE_S:-5}"
GATEWAY_TRIES="${GATEWAY_TRIES:-30}"

# Копирует дерево vera3 из каталога-источника на рабочее место.
sync_tree() {
    rsync -az --delete \
        --exclude='.env' \
        --exclude='infra/.env' \
        --exclude='*.session' \
        --exclude='__pycache__' \
        --exclude='*.pyc' \
        --exclude='.pytest_cache' \
        "$1/" "$TARGET_DIR/"
}


build_plan() {
    if [ -z "${VERA3_BUILD_BASE:-}" ]; then
        printf '%s\n' '*'
        return
    fi
    local head
    head=$(git -C "$CHECKOUT_DIR" rev-parse HEAD) || return $?
    python3 "$CHECKOUT_DIR/vera3/scripts/ci_docker_services.py" \
        "$VERA3_BUILD_BASE" "$head" --format compose
}


# Функции ниже зовутся из условий, где set -e не действует: сбой возвращаем явно.
build_images() {
    local plan="$1" enabled service
    local -a images=()
    cd "$TARGET_DIR/infra" || return $?
    echo "--- compose build ---"
    if [[ "$plan" == '*' ]]; then
        COMPOSE_BAKE=false docker compose build --quiet || return $?
    elif [[ -n "$plan" ]]; then
        enabled=$(docker compose config --services) || return $?
        while IFS= read -r service; do
            if grep -Fxq -- "$service" <<< "$enabled"; then
                images+=("$service")
            fi
        done <<< "$plan"
        if (("${#images[@]}")); then
            COMPOSE_BAKE=false docker compose build --quiet "${images[@]}" || return $?
        fi
    fi
}


apply_migrations() {
    echo "--- миграции ---"
    MIGRATIONS_DIR="$TARGET_DIR/infra/migrations" bash "$SCRIPTS_DIR/apply_pending_migrations.sh"
}


start_stack() {
    cd "$TARGET_DIR/infra" || return $?
    local plan="$1" service
    local -a targets=()
    while IFS= read -r service; do
        [ -z "$service" ] || targets+=("$service")
    done <<< "$plan"
    if ((${#targets[@]} == 0)); then
        echo "Образы и настройки не изменились: контейнеры не трогаем"
        return 0
    fi
    echo "--- изменённые службы: ${targets[*]} ---"
    roll_front "$plan" || return $?
    for service in "${targets[@]}"; do
        compose_replace "$service" || return $?
    done
    front_settle
    sleep "$SETTLE_S"
}


stop_before_swap() {
    echo "ВЫКЛАДКА ОСТАНОВЛЕНА: $1. Контейнеры не тронуты, работает прошлая версия."
    restore_release_files "$2" || echo "ВНИМАНИЕ: дерево и теги образов остались от новой версии"
    exit "${3:-22}"
}


deploy_release() {
    local plan healthy rc
    healthy=$(healthy_release)
    if ! plan=$(build_plan); then
        echo "Не удалось определить список образов. Собираем всё."
        plan='*'
    fi
    snapshot_release "$healthy"
    enough_space || stop_before_swap "мало места на диске" "$healthy" 24
    echo "--- rsync vera3 → $TARGET_DIR ---"
    git -C "$CHECKOUT_DIR" log --oneline -1
    sync_tree "$CHECKOUT_DIR/vera3" || stop_before_swap "дерево не скопировалось" "$healthy" 24
    build_images "$plan" || stop_before_swap "образы не собрались" "$healthy"
    apply_migrations || {
        rc=$?
        [ "$rc" -ne 4 ] || stop_before_swap "база не готова к миграциям" "$healthy" 24
        stop_before_swap "миграции не накатаны" "$healthy"
    }

    plan=$(cd "$TARGET_DIR/infra" && python3 "$SCRIPTS_DIR/ci_deploy_services.py") || \
        stop_before_swap "список изменённых служб не получен" "$healthy"
    if start_stack "$plan" && verify_stack; then
        remember_previous_release "$healthy"
        return 0
    fi
    echo "ДЕПЛОЙ НЕ ПРИНЯТ: см. строки ПЛОХО выше"
    if ! has_snapshot "$healthy"; then
        echo "Снимка прошлой версии нет, вернуться не на что: стек остался на новой"
        exit 12
    fi
    echo "--- возврат на $healthy ---"
    if restore_release "$healthy"; then
        echo "Возвращена прошлая версия $healthy. Накатанные миграции остались в базе."
        exit 12
    fi
    echo "ПЛОХО: возврат на $healthy не удался, нужен человек (docs/deploy-ops.md, «Откат»)"
    exit 21
}


deploy_and_clean() {
    prune_private_logs || echo "ВНИМАНИЕ: старые журналы выкладки не убраны"
    deploy_release
    echo "деплой в порядке: все сервисы живы и на свежих образах"
    # Уборка best-effort: её сбой не переворачивает вердикт успешного деплоя.
    collect_garbage || true
}


main() {
    take_lock
    if [ "$VERIFY_ONLY" -eq 1 ]; then
        if ! verify_stack; then
            echo "СТЕК НЕ В ПОРЯДКЕ: см. строки ПЛОХО выше"
            exit 12
        fi
        echo "все сервисы живы и на свежих образах"
        return 0
    fi
    run_detached deploy deploy_and_clean
}

# Источник для тестов и rollback_release.sh: main только при прямом вызове.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main
fi
