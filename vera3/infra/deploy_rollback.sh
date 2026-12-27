#!/usr/bin/env bash
# Возврат на прошлую версию. Подключается deploy.sh, сам ничего не запускает.
#
# Перед выкладкой образы работающей версии получают тег rollback-<коммит>, а их список
# ложится в .git/vera3-images/<коммит>. Список пишется последним: он есть — помечены все.
# Без тега прошлый образ после сборки висячий, и его унесёт `docker image prune`.
#
# Ссылки в чекауте: refs/vera3/deployed — работающая здоровая версия (ставит
# deploy_entrypoint.sh), refs/vera3/previous — здоровая до неё (ставится здесь).
DEPLOYED_REF=refs/vera3/deployed
PREVIOUS_REF=refs/vera3/previous
# shellcheck source=prune/retention.sh
source "$(dirname "${BASH_SOURCE[0]}")/prune/retention.sh"


git_checkout() { git -C "$CHECKOUT_DIR" "$@"; }

release_commit() { git_checkout rev-parse --verify --quiet "$1^{commit}"; }

# Пусто, если выкладку запустили без обёртки и ссылки ещё нет.
healthy_release() { release_commit "$DEPLOYED_REF" || true; }

snapshot_file() { echo "$(git_checkout rev-parse --absolute-git-dir)/vera3-images/$1"; }


# Истина, если на месте и список, и каждый образ из него.
has_snapshot() {
    local file image
    [ -n "$1" ] || return 1
    file=$(snapshot_file "$1")
    [ -s "$file" ] || return 1
    while read -r image; do
        docker image inspect "$image:rollback-$1" >/dev/null 2>&1 </dev/null || return 1
    done < "$file"
}


# Помечает образы работающих контейнеров. Берём их из контейнеров, а не из тега latest:
# тег мог уехать на сборку, которую так и не запустили.
snapshot_release() {
    local release="$1" file rows service image ref id images=""
    if has_snapshot "$release"; then
        return 0
    fi
    # Обёртка передаёт базу сборки, только если стек точно на здоровой версии. Иначе контейнеры
    # могли остаться от сорванной выкладки, и такой снимок вернул бы сломанное.
    if [ -z "$release" ] || [ "${VERA3_BUILD_BASE:-}" != "$release" ]; then
        echo "ВНИМАНИЕ: работающая версия не подтверждена, снимка для возврата не будет"
        return 0
    fi
    rows=$(running_images)
    while IFS=$'\t' read -r service id ref; do
        # Чужие образы (postgres, docker:cli) не наша сборка, их тег не меняется.
        image="vera3-$service"
        [ "${ref%:latest}" = "$image" ] || continue
        grep -Fxq -- "$image" <<< "$images" && continue   # вторая реплика
        docker tag "$id" "$image:rollback-$release"
        images+="$image"$'\n'
    done <<< "$rows"
    if [ -z "$images" ]; then
        echo "ВНИМАНИЕ: нет работающих контейнеров, снимка для возврата не будет"
        return 0
    fi
    file=$(snapshot_file "$release")
    mkdir -p "${file%/*}"
    printf '%s' "$images" > "$file.tmp"
    mv "$file.tmp" "$file"
    echo "снимок версии $release: образов $(grep -c . "$file")"
}


# Сервис, id образа и ссылка каждого работающего контейнера, кроме разовых compose run.
running_images() {
    local ids id
    ids=$(docker ps -q --filter label=com.docker.compose.project=vera3 \
        --filter label=com.docker.compose.oneoff=False) || return $?
    for id in $ids; do
        docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}{{"\t"}}{{.Image}}{{"\t"}}{{.Config.Image}}' "$id" || return $?
    done
}


# Истина, если все контейнеры уже на образах этой версии.
runs_release() {
    local rows service id ref image expected
    rows=$(running_images) || return 1
    while read -r image; do
        expected=$(docker image inspect -f '{{.Id}}' "$image:rollback-$1" </dev/null) || return 1
        while IFS=$'\t' read -r service id ref; do
            if [ "vera3-$service" = "$image" ] && [ "$id" != "$expected" ]; then
                return 1
            fi
        done <<< "$rows"
        grep -q "^${image#vera3-}"$'\t' <<< "$rows" || return 1
    done < "$(snapshot_file "$1")"
}


# Возвращает дерево и теги образов версии. Контейнеры не трогает.
restore_release_files() {
    local release="$1" file image tree rc=0
    if ! has_snapshot "$release"; then
        echo "ПЛОХО: нет сохранённых образов версии '${release:-неизвестна}'"
        return 1
    fi
    tree=$(mktemp -d) || return $?
    { git_checkout -c tar.umask=0022 archive "$release" vera3 | tar -x -C "$tree"; } && sync_tree "$tree/vera3" || rc=$?
    rm -rf -- "${tree:?}"
    if [ "$rc" -ne 0 ]; then
        echo "ПЛОХО: дерево версии $release не восстановлено"
        return 1
    fi
    file=$(snapshot_file "$release")
    while read -r image; do
        docker tag "$image:rollback-$release" "$image:latest" </dev/null || return $?
    done < "$file"
}


restore_release() {
    restore_release_files "$1" || return $?
    cd "$TARGET_DIR/infra" || return $?
    docker compose up -d --no-build --remove-orphans || return $?
    sleep "$SETTLE_S"
    verify_stack restored
}


# Версии с полным снимком, новейшая по времени замены первой. Время — mtime списка образов.
saved_releases() {
    local dir release
    dir=$(dirname "$(snapshot_file x)")
    for release in $(ls -t "$dir" 2>/dev/null | grep -E '^[0-9a-f]{40}$' || true); do
        if has_snapshot "$release"; then
            echo "$release"
        fi
    done
}


# После успеха прошлая здоровая версия — цель следующего отката. Остаются она и версии перед ней,
# всего IMAGE_ROLLBACK_KEEP, теги остальных снимаются.
# Сбой здесь не повод проваливать принятую выкладку: лишний тег только занимает место.
remember_previous_release() {
    local healthy="$1" current previous keep release tagged
    current=$(release_commit HEAD)
    if [ -n "$healthy" ] && [ "$healthy" != "$current" ]; then
        if ! git_checkout update-ref "$PREVIOUS_REF" "$healthy"; then
            echo "ВНИМАНИЕ: $PREVIOUS_REF не обновлена, команда отката вернёт более старую версию"
            return 0
        fi
        touch -c "$(snapshot_file "$healthy")" || true
    fi
    previous=$(release_commit "$PREVIOUS_REF") || return 0
    # С пустым или неверным числом список оставляемых вышел бы пустым и сняли бы всё.
    if ! [[ "$IMAGE_ROLLBACK_KEEP" =~ ^[1-9][0-9]*$ ]]; then
        echo "ВНИМАНИЕ: IMAGE_ROLLBACK_KEEP='$IMAGE_ROLLBACK_KEEP' не число от 1, старые копии не сняты"
        return 0
    fi
    keep=$({ if has_snapshot "$previous"; then echo "$previous"; fi; saved_releases | grep -vxF -e "$previous" -e "$current"; } |
        head -n "$IMAGE_ROLLBACK_KEEP" || true)
    for tagged in $(docker images --filter 'reference=vera3-*:rollback-*' --format '{{.Repository}}:{{.Tag}}' || true); do
        release=${tagged##*:rollback-}
        if ! grep -qxF -- "$release" <<< "$keep"; then
            docker rmi "$tagged" >/dev/null 2>&1 || true
            rm -f -- "$(snapshot_file "$release")"
        fi
    done
}
