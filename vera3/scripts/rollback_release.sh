#!/usr/bin/env bash
# rollback_release.sh [--previous | --list | <коммит>] — вернуть прод на здоровую версию:
#   ssh hetzner-root bash /var/www/muai-checkout/vera3/scripts/rollback_release.sh
#
# Обычно цель — refs/vera3/previous, версия до работающей. Если последняя выкладка сорвалась (флаг
# vera3-deploy-dirty), цель — refs/vera3/deployed. Автовозврат мог её уже поднять: тогда скрипт
# ничего не меняет и отвечает кодом 20. Уйти ещё на версию раньше в этом случае — --previous.
# Хранится несколько версий (infra/prune/retention.sh): --list показывает их, <коммит> из списка
# возвращает любую.
# Ничего не собирает: берёт сохранённые образы. Миграции назад не катит. Обрыв связи не мешает.
#
# Коммит из master не исчезает: следующая выкладка вернёт и отменённый код. Исправьте или
# отмените его в master до неё.
#
# Коды: 0 — откачено; 2 — неизвестный аргумент; 12 — проверка после отката не прошла;
# 15 — идёт выкладка; 19 — не на что; 20 — нужная версия уже работает, ничего не изменилось;
# 23 — прерван по общему сроку, повторите.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WANT="${1:-}"
set --
# shellcheck source=../infra/deploy.sh
source "$HERE/../infra/deploy.sh"

rollback() {
    local deployed previous target dirty
    deployed=$(healthy_release)
    previous=$(release_commit "$PREVIOUS_REF" || true)
    dirty="$(git_checkout rev-parse --absolute-git-dir)/vera3-deploy-dirty"
    target="$previous"
    if [ -e "$dirty" ] && [ -z "$WANT" ]; then
        target="$deployed"
    fi
    if [ -n "$WANT" ] && [ "$WANT" != --previous ]; then
        target=$(release_commit "$WANT" || true)
    fi
    if ! has_snapshot "$target"; then
        echo "Откатываться не на что: нет сохранённых образов версии '${target:-неизвестна}'"
        echo "Сохранены: $(saved_releases "$(rollback_inventory)" | tr '\n' ' ')"
        exit 19
    fi
    if [ "$target" = "$deployed" ] && runs_release "$target" && verify_stack restored; then
        echo "НИЧЕГО НЕ ИЗМЕНЕНО: здоровая версия $target уже работает, сорванную выкладку вернуло автоматически."
        echo "Нужна версия ещё раньше (${previous:-не сохранена}): rollback_release.sh --previous"
        exit 20
    fi
    echo "--- откат на $target (последняя здоровая: $deployed) ---"
    # Метка latest сейчас уедет на прошлую версию: без снимка вернуть нынешнюю могла бы только выкладка.
    # После сорванной выкладки контейнеры могут быть от неё, а снимок здоровой версии уже есть.
    if [ ! -e "$dirty" ]; then
        VERA3_BUILD_BASE="$deployed" snapshot_release "$deployed" ||
            echo "ВНИМАНИЕ: снимок версии $deployed не сделан, вернуть её этой командой не выйдет"
    fi
    # Сначала флаг и ссылка: после обрыва повторный запуск снова пойдёт на ту же версию.
    : > "$dirty"
    git_checkout update-ref "$DEPLOYED_REF" "$target" "$deployed"
    if ! restore_release "$target"; then
        echo "ОТКАТ НЕ ПРИНЯТ: см. строки ПЛОХО выше"
        exit 12
    fi
    # Явно выбранная версия может быть старше previous: та ссылка тогда указывала бы вперёд.
    if [ -n "$previous" ] && { [ "$target" = "$previous" ] || [ "$target" != "$deployed" ]; }; then
        git_checkout update-ref -d "$PREVIOUS_REF"
    fi
    rm -f -- "$dirty"
    echo "откачено: $target. Миграции остались в базе, отменённый код — в master."
}

if [ "$WANT" = --list ]; then
    tags=$(rollback_inventory)
    saved_releases "$tags"
    exit 0
fi
if [ -n "$WANT" ] && [ "$WANT" != --previous ] && ! [[ "$WANT" =~ ^[0-9a-f]{7,40}$ ]]; then
    echo "usage: rollback_release.sh [--previous | --list | <коммит>]" >&2
    exit 2
fi
take_lock
run_detached rollback rollback
