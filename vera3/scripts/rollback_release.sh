#!/usr/bin/env bash
# rollback_release.sh — вернуть прод на предыдущую здоровую версию. Без аргументов:
#   ssh hetzner-root bash /var/www/muai-checkout/vera3/scripts/rollback_release.sh
#
# Обычно цель — refs/vera3/previous. Если последняя выкладка сорвалась (флаг vera3-deploy-dirty),
# цель — refs/vera3/deployed: последняя здоровая и есть та, на которую надо вернуться.
# Ничего не собирает: берёт сохранённые образы. Миграции назад не катит.
#
# Коммит из master не исчезает: следующая выкладка вернёт и отменённый код. Исправьте или
# отмените его в master до неё.
#
# Коды: 0 — откачено; 12 — проверка после отката не прошла; 15 — идёт выкладка; 19 — не на что.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../infra/deploy.sh
source "$HERE/../infra/deploy.sh"

rollback() {
    local deployed target dirty
    take_lock
    deployed=$(healthy_release)
    dirty="$(git_checkout rev-parse --absolute-git-dir)/vera3-deploy-dirty"
    if [ -e "$dirty" ]; then
        target="$deployed"
    else
        target=$(release_commit "$PREVIOUS_REF" || true)
    fi
    if ! has_snapshot "$target"; then
        echo "Откатываться не на что: нет сохранённых образов версии '${target:-неизвестна}'"
        exit 19
    fi
    echo "--- откат на $target (последняя здоровая: $deployed) ---"
    # Сначала флаг и ссылка: после обрыва повторный запуск снова пойдёт на ту же версию.
    : > "$dirty"
    git_checkout update-ref "$DEPLOYED_REF" "$target" "$deployed"
    if ! restore_release "$target"; then
        echo "ОТКАТ НЕ ПРИНЯТ: см. строки ПЛОХО выше"
        exit 12
    fi
    if [ "$target" = "$(release_commit "$PREVIOUS_REF" || true)" ]; then
        git_checkout update-ref -d "$PREVIOUS_REF"
    fi
    rm -f -- "$dirty"
    echo "откачено: $target. Миграции остались в базе, отменённый код — в master."
}

rollback
