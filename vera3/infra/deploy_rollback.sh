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
    release_front || return $?
    sleep "$SETTLE_S"
    verify_stack restored
}


# Все откатные теги одним запросом. Сбой запроса — не то же, что отсутствие тега: после сбоя
# уборка не снимает ничего.
rollback_inventory() {
    docker images --filter 'reference=vera3-*:rollback-*' --format '{{.Repository}}:{{.Tag}}' </dev/null
}


# Полна ли версия $1 по уже полученному списку тегов $2.
listed_snapshot() {
    local file image
    file=$(snapshot_file "$1")
    [ -s "$file" ] || return 1
    while read -r image; do
        grep -qxF -- "$image:rollback-$1" <<< "$2" || return 1
    done < "$file"
}


# Версии с полным снимком по списку тегов $1, новейшая по времени замены первой (mtime манифеста).
saved_releases() {
    local dir names release
    dir=$(dirname "$(snapshot_file x)")
    [ -d "$dir" ] || return 0
    names=$(ls -t "$dir") || return 1
    for release in $names; do
        [[ "$release" =~ ^[0-9a-f]{40}$ ]] || continue
        if listed_snapshot "$release" "$1"; then
            echo "$release"
        fi
    done
}


# Снимает теги одной старой версии: только из её манифеста и только сервисов из compose ($3).
# Метка .drop ставится до удаления: после сбоя следующий проход доделывает уже неполную версию.
drop_release() {
    local release="$1" tags="$2" services="$3" file image left=""
    file=$(snapshot_file "$release")
    : > "$file.drop" || return 0
    while read -r image; do
        grep -qxF -- "$image:rollback-$release" <<< "$tags" || continue
        if ! grep -qxF -- "${image#vera3-}" <<< "$services"; then
            left=1
        elif ! docker rmi "$image:rollback-$release" >/dev/null 2>&1 </dev/null; then
            echo "ВНИМАНИЕ: тег $image:rollback-$release не снят, список образов этой версии сохранён"
            left=1
        fi
    done < "$file"
    if [ -z "$left" ]; then
        rm -f -- "$file" "$file.drop"
    fi
}


# После успеха прошлая здоровая версия — цель следующего отката. Текущая и previous не снимаются
# никогда; всего с previous остаётся IMAGE_ROLLBACK_KEEP версий.
# Сбой здесь не повод проваливать принятую выкладку: лишний тег только занимает место. Если список
# тегов, версий или сервисов не получен или защищённая версия неполна, не снимается ничего.
remember_previous_release() {
    local healthy="$1" current previous tags saved services keep file release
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
    if ! tags=$(rollback_inventory) || ! saved=$(saved_releases "$tags") ||
        ! services=$(cd "$TARGET_DIR/infra" && docker compose config --services </dev/null); then
        echo "ВНИМАНИЕ: список откатных копий не получен, старые копии не сняты"
        return 0
    fi
    if ! listed_snapshot "$previous" "$tags" ||
        { [ -s "$(snapshot_file "$current")" ] && ! listed_snapshot "$current" "$tags"; }; then
        echo "ВНИМАНИЕ: копия текущей или прошлой версии неполна, старые копии не сняты"
        return 0
    fi
    keep=$({ echo "$previous"; grep -vxF -e "$previous" -e "$current" <<< "$saved" || true; } |
        head -n "$IMAGE_ROLLBACK_KEEP")
    for file in "$(dirname "$(snapshot_file x)")"/*; do
        release=${file##*/}
        [[ "$release" =~ ^[0-9a-f]{40}$ ]] || continue
        [ "$release" != "$current" ] && [ "$release" != "$previous" ] || continue
        ! grep -qxF -- "$release" <<< "$keep" || continue
        if listed_snapshot "$release" "$tags" || [ -e "$file.drop" ]; then
            drop_release "$release" "$tags" "$services"
        fi
    done
}
