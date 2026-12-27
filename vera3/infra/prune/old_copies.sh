#!/bin/sh
# Снимает старые откатные и версионные теги репозиториев из IMAGE_PRUNE_REPOS (academy,
# aibroker): на репозиторий остаются IMAGE_ROLLBACK_KEEP последних копий.
# Хэш без единой буквы не считается: так выглядят и теги-даты.
# Копия: образ с тегом previous, rollback-*, cli-* или хэшем коммита, который не latest и на
# котором нет ни одного контейнера. Прочие теги (pg16, v2.3.7, local) не трогаются.
# Репозиторий без latest не трогается: неизвестно, какой образ в нём текущий. vera3-* ведёт
# deploy_rollback.sh: там порядок версий, а не дата сборки. Без `rmi -f`.
# Только POSIX sh и busybox: скрипт работает в docker:cli.
set -u
. "$(dirname "$0")/retention.sh"
case "$IMAGE_ROLLBACK_KEEP" in
    ''|0*|*[!0-9]*) echo "IMAGE_ROLLBACK_KEEP не число от 1: $IMAGE_ROLLBACK_KEEP" >&2; exit 2 ;;
esac

# Не узнали, что занято контейнерами, или список образов: ничего не удаляем.
ids=$(docker ps -aq --no-trunc) || exit 1
used=""
if [ -n "$ids" ]; then
    # shellcheck disable=SC2086
    used=$(docker inspect -f 'used|{{.Image}}' $ids) || exit 1
fi
images=$(docker images --no-trunc --format '{{.CreatedAt}}|{{.Repository}}|{{.Tag}}|{{.ID}}') || exit 1

{ echo "$used"; echo "$images" | sort -r; } | awk -F'|' -v keep="$IMAGE_ROLLBACK_KEEP" -v repos="$IMAGE_PRUNE_REPOS" '
    BEGIN { m = split(repos, names, " "); for (i = 1; i <= m; i++) allowed[names[i]] = 1 }
    $1 == "used" { used[$2] = 1; next }
    NF == 4 {
        n++; repo[n] = $2; tag[n] = $3; id[n] = $4
        if ($3 == "latest") { current[$2, $4] = 1; has_latest[$2] = 1 }
    }
    function version(t) {
        return t == "previous" || t ~ /^(rollback|cli)-/ ||
               (length(t) >= 7 && length(t) <= 40 && t ~ /^[0-9a-f]+$/ && t ~ /[a-f]/)
    }
    function copy(i) {
        return (repo[i] in allowed) && (repo[i] in has_latest) && version(tag[i]) && !(id[i] in used) && !((repo[i], id[i]) in current)
    }
    function hold(i) {
        if ((repo[i], id[i]) in kept || count[repo[i]] >= keep) return
        kept[repo[i], id[i]] = 1
        count[repo[i]]++
    }
    END {
        for (i = 1; i <= n; i++) if (copy(i) && tag[i] == "previous") hold(i)
        for (i = 1; i <= n; i++) if (copy(i)) hold(i)
        for (i = 1; i <= n; i++) if (copy(i) && !((repo[i], id[i]) in kept)) print repo[i] ":" tag[i] "|" id[i]
    }
' | while IFS='|' read -r ref id; do
    # Выкладка того проекта могла переназначить тег, пока мы считали: тогда не трогаем.
    now=$(docker image inspect -f '{{.Id}}' "$ref" 2>/dev/null) || continue
    [ "$now" = "$id" ] || continue
    docker rmi "$ref" >/dev/null 2>&1 && echo "снята старая копия $ref"
done
exit 0
