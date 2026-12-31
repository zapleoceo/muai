#!/usr/bin/env bash
# Деплой Vera 3: снимок образов → место на диске → rsync → скачивание образов → МИГРАЦИИ → up → ПРОВЕРКА. Живёт в репозитории, потому что
# это код, а не настройка сервера: его надо ревьюить и уметь исправить пушем.
#
# На сервере `/usr/local/bin/vera3-deploy` — тонкая обёртка, прибитая к ключу
# CI через authorized_keys `command=`: она обновляет чекаут и зовёт ЭТОТ файл из
# свежего чекаута. Обёртка меняется раз в год, логика — этим репозиторием.
#
# Режимы:
#   deploy.sh                 полный деплой, токен реестра образов первой строкой stdin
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
#   2. образ контейнера СОВПАДАЕТ с текущим id своего тега. Если скачан
#      новый образ, а контейнер остался на старом, тег уже указывает на новый —
#      сравнение это и ловит;
#   3. если у сервиса объявлен healthcheck — он не unhealthy;
#   4. шлюз отвечает на /healthz (как и раньше).
#   5. в базе накатаны все миграции этого коммита.
# Любое расхождение — ненулевой выход и печать виновных, а не «всё хорошо».
#
# ## Что происходит при сбое
#
# До подмены контейнеров (скачивание образов, миграции) старая версия продолжает работать, а дерево и
# теги образов возвращаются к ней. После подмены на прошлые образы возвращается весь стек.
# Миграции назад не катятся. Коды: 12 — не принято, работает прошлая версия (или снимка не
# было, см. текст); 21 — возврат не удался, нужен человек; 22 — остановлено до подмены;
# 24 — тоже до подмены, но правка ни при чём: мало места, не скопировались файлы,
# не скачались образы, не снята копия базы;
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
IMAGE="${IMAGE:-ghcr.io/zapleoceo/muai}"
REGISTRY_TOKEN=""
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


image_plan() {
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
# Образы собрал CI (ci_publish_images.py). Метка latest переезжает, только когда скачаны все.
pull_images() {
    local plan="$1" head pairs service image
    [ -n "$plan" ] || return 0
    cd "$TARGET_DIR/infra" || return $?
    echo "--- скачивание образов ---"
    head=$(git -C "$CHECKOUT_DIR" rev-parse HEAD) || return $?
    pairs=$(docker compose config --format json | python3 "$SCRIPTS_DIR/ci_release_images.py" "$plan") || return $?
    [ -n "$pairs" ] || return 0
    download_images "$head" "$(cut -d' ' -f2 <<< "$pairs" | sort -u)" || return $?
    while read -r service image; do
        docker tag "$IMAGE:$image-$head" "vera3-$service:latest" </dev/null || return $?
    done <<< "$pairs"
    while read -r image; do
        docker rmi "$IMAGE:$image-$head" >/dev/null </dev/null || true
    done < <(cut -d' ' -f2 <<< "$pairs" | sort -u)
}


# Токен задания живёт до его конца, вход в реестр лежит в своей папке и убирается вместе с ней.
download_images() (
    DOCKER_CONFIG=$(mktemp -d) || exit $?
    export DOCKER_CONFIG
    trap 'rm -rf -- "$DOCKER_CONFIG"' EXIT
    if [ -n "$REGISTRY_TOKEN" ]; then
        docker login "${IMAGE%%/*}" --username github --password-stdin <<< "$REGISTRY_TOKEN" >/dev/null 2>&1 || {
            echo "ПЛОХО: вход в реестр образов не прошёл"
            exit 1
        }
    fi
    # Ограничиваем нагрузку на диск. До удаления DOCKER_CONFIG ждём всю группу даже при ошибке.
    local -a images pids
    local i image pid failed=0
    mapfile -t images <<< "$2"
    for ((i=0; i<${#images[@]}; i+=3)); do
        pids=()
        for image in "${images[@]:i:3}"; do
            pull_release_image "$1" "$image" &
            pids+=("$!")
        done
        for pid in "${pids[@]}"; do
            wait "$pid" || failed=1
        done
        (( failed == 0 )) || exit 1
    done
)

pull_release_image() {
    local attempt
    for attempt in 1 2 3 4 5; do
        docker pull --quiet "$IMAGE:$2-$1" </dev/null && return 0
        if (( attempt < 5 )); then sleep "${PULL_RETRY_S:-3}"; fi
    done
    echo "ПЛОХО: образ $2 не скачался за 5 попыток"
    return 1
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
    if ! plan=$(image_plan); then
        echo "Не удалось определить список образов. Скачиваем все."
        plan='*'
    fi
    snapshot_release "$healthy"
    enough_space || stop_before_swap "мало места на диске" "$healthy" 24
    echo "--- rsync vera3 → $TARGET_DIR ---"
    git -C "$CHECKOUT_DIR" log --oneline -1
    sync_tree "$CHECKOUT_DIR/vera3" || stop_before_swap "дерево не скопировалось" "$healthy" 24
    pull_images "$plan" || stop_before_swap "образы не скачались" "$healthy" 24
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
    read -r -t 10 REGISTRY_TOKEN || true   # до отрыва: у оторванной работы stdin пуст
    run_detached deploy deploy_and_clean
}

# Источник для тестов и rollback_release.sh: main только при прямом вызове.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main
fi
